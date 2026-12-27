import argparse
import asyncio
import json
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit, urlunsplit

import websockets

ClientObservation = tuple[int, float, dict[str, float]]


def fetch_latest_sequence(http_url: str, match_id: str) -> int:
    request_url = f"{http_url.rstrip('/')}/api/matches/{match_id}/scoreboard"
    with urllib.request.urlopen(request_url, timeout=10) as response:
        return int(json.loads(response.read())["lastSeq"])


def percentile(values: list[float], percentage: int) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, (len(ordered) * percentage + 99) // 100 - 1)
    return round(ordered[index], 3)


def persisted_at(payload: dict) -> datetime:
    value = datetime.fromisoformat(payload["createdAt"].replace("Z", "+00:00"))
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def is_live_sequence(sequence: int, baseline: int) -> bool:
    return sequence > baseline


def _event_times(event: dict, received_at: datetime) -> dict[str, float]:
    trace = event.get("_perf")
    if not isinstance(trace, dict):
        return {}
    timestamps = {"persisted": persisted_at(event)}
    for key in ("polledAt", "enqueuedAt", "serverSendAt"):
        raw = trace.get(key)
        if not isinstance(raw, str):
            return {}
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        timestamps[key] = (
            value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
        )
    timestamps["received"] = received_at
    stages = (
        ("persistedToPoller", "persisted", "polledAt"),
        ("pollerToEnqueue", "polledAt", "enqueuedAt"),
        ("enqueueToSend", "enqueuedAt", "serverSendAt"),
        ("sendToReceive", "serverSendAt", "received"),
    )
    return {
        name: (timestamps[end] - timestamps[start]).total_seconds() * 1000
        for name, start, end in stages
    }


def build_report(
    args: argparse.Namespace,
    start_seq: int,
    connected_count: int,
    client_errors: list[str],
    received_by_client: list[list[ClientObservation]],
    replayed_events_ignored: int = 0,
) -> dict:
    expected_sequences = set(range(start_seq + 1, start_seq + args.balls + 1))
    missing = duplicates = out_of_order = unexpected = 0
    latencies: list[float] = []
    stage_values: dict[str, list[float]] = {}
    total_received = 0

    for events in received_by_client:
        sequences = [seq for seq, _, _ in events]
        total_received += len(sequences)
        duplicates += len(sequences) - len(set(sequences))
        out_of_order += sum(
            previous >= current
            for previous, current in zip(sequences, sequences[1:])
        )
        observed_sequences = set(sequences)
        missing += len(expected_sequences - observed_sequences)
        unexpected += len(observed_sequences - expected_sequences)
        for _, latency, stages in events:
            latencies.append(latency)
            for name, value in stages.items():
                stage_values.setdefault(name, []).append(value)

    maximum = max(latencies, default=float("inf"))
    minimum = min(latencies, default=float("-inf"))
    return {
        "connectedClients": connected_count,
        "clientErrors": len(client_errors),
        "firstClientError": client_errors[0] if client_errors else None,
        "ballsTested": args.balls,
        "liveStartSeq": start_seq,
        "replayedEventsIgnored": replayed_events_ignored,
        "totalExpectedDeliveries": args.clients * args.balls,
        "totalReceivedDeliveries": total_received,
        "missingDeliveries": missing,
        "duplicateDeliveries": duplicates,
        "outOfOrderDeliveries": out_of_order,
        "unexpectedDeliveries": unexpected,
        "latencyMs": {
            "p50": percentile(latencies, 50),
            "p95": percentile(latencies, 95),
            "p99": percentile(latencies, 99),
            "max": round(maximum, 3) if latencies else None,
            "min": round(minimum, 3) if latencies else None,
        },
        "serverStagesMs": {
            name: {
                "p50": percentile(values, 50),
                "p95": percentile(values, 95),
                "max": round(max(values), 3),
            }
            for name, values in stage_values.items()
        },
        "withinOneSecond": (
            connected_count == args.clients
            and not client_errors
            and total_received == args.clients * args.balls
            and missing == 0
            and duplicates == 0
            and out_of_order == 0
            and unexpected == 0
            and minimum >= 0
            and maximum < 1000
        ),
    }


async def run_load_test(args: argparse.Namespace) -> dict:
    initial_seq = await asyncio.to_thread(
        fetch_latest_sequence, args.http_url, args.match_id
    )
    parsed = urlsplit(args.ws_url)
    query = dict(item.split("=", 1) for item in parsed.query.split("&") if item)
    query.update({"matchId": args.match_id, "since": str(initial_seq)})
    websocket_url = urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path or "/ws", urlencode(query), "")
    )

    all_connected = asyncio.Event()
    baseline_ready = asyncio.Event()
    connection_lock = asyncio.Lock()
    connected_count = 0
    client_errors: list[str] = []
    live_start_seq: int | None = None
    replayed_events_ignored = 0
    baseline_error: str | None = None

    async def select_live_baseline() -> None:
        nonlocal live_start_seq, baseline_error
        await all_connected.wait()
        await asyncio.sleep(args.connect_settle_seconds)
        try:
            live_start_seq = await asyncio.to_thread(
                fetch_latest_sequence, args.http_url, args.match_id
            )
        except Exception as error:
            baseline_error = str(error)
        baseline_ready.set()

    async def consume_client() -> list[ClientObservation]:
        nonlocal connected_count, replayed_events_ignored
        client_events: list[ClientObservation] = []
        try:
            async with websockets.connect(
                websocket_url, open_timeout=args.timeout, ping_interval=20
            ) as websocket:
                async with connection_lock:
                    connected_count += 1
                    if connected_count == args.clients:
                        all_connected.set()
                await asyncio.wait_for(all_connected.wait(), timeout=args.timeout)
                await asyncio.wait_for(baseline_ready.wait(), timeout=args.timeout)
                if baseline_error is not None:
                    raise RuntimeError(
                        f"Could not establish live benchmark baseline: {baseline_error}"
                    )
                while len(client_events) < args.balls:
                    raw_event = await asyncio.wait_for(
                        websocket.recv(), timeout=args.timeout
                    )
                    received_at = datetime.now(timezone.utc)
                    event = json.loads(raw_event)
                    if event.get("type") != "ball":
                        continue
                    sequence = int(event["seq"])
                    if not is_live_sequence(sequence, int(live_start_seq)):
                        replayed_events_ignored += 1
                        continue
                    latency_ms = (received_at - persisted_at(event)).total_seconds() * 1000
                    client_events.append(
                        (sequence, latency_ms, _event_times(event, received_at))
                    )
        except Exception as error:
            client_errors.append(str(error))
        return client_events

    baseline_task = asyncio.create_task(select_live_baseline())
    try:
        results = await asyncio.gather(
            *(consume_client() for _ in range(args.clients)),
            return_exceptions=True,
        )
    finally:
        baseline_task.cancel()
        try:
            await baseline_task
        except asyncio.CancelledError:
            pass
    received_by_client = [
        result if isinstance(result, list) else [] for result in results
    ]
    return build_report(
        args,
        int(live_start_seq if live_start_seq is not None else initial_seq),
        connected_count,
        client_errors,
        received_by_client,
        replayed_events_ignored,
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Measure delivery latency to concurrent Krikbuzz WebSocket fans."
    )
    parser.add_argument("--http-url", default="http://127.0.0.1:8000")
    parser.add_argument("--ws-url", default="ws://127.0.0.1:8000/ws")
    parser.add_argument("--match-id", default="demo")
    parser.add_argument("--clients", type=int, default=50)
    parser.add_argument("--balls", type=int, default=10)
    parser.add_argument("--timeout", type=float, default=45)
    parser.add_argument("--connect-settle-seconds", type=float, default=0.25)
    args = parser.parse_args()
    if (
        args.clients < 1
        or args.balls < 1
        or args.timeout <= 0
        or args.connect_settle_seconds < 0
    ):
        parser.error(
            "--clients, --balls, and --timeout must be positive; "
            "--connect-settle-seconds must be non-negative"
        )
    return args


if __name__ == "__main__":
    report = asyncio.run(run_load_test(parse_args()))
    print(json.dumps(report, indent=2))
    raise SystemExit(0 if report["withinOneSecond"] else 1)
