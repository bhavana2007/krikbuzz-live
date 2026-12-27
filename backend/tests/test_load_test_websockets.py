from argparse import Namespace
from datetime import datetime, timezone

from scripts.load_test_websockets import (
    _event_times,
    build_report,
    is_live_sequence,
    persisted_at,
)


def test_benchmark_ignores_replay_before_live_watermark_and_uses_utc():
    assert not is_live_sequence(100, 100)
    assert is_live_sequence(101, 100)
    received_at = datetime(2026, 12, 26, 12, 0, 0, 250000, tzinfo=timezone.utc)
    assert (
        received_at
        - persisted_at({"createdAt": "2026-12-26T12:00:00.000000"})
    ).total_seconds() * 1000 == 250


def test_benchmark_stage_timings_and_acceptance_require_all_deliveries():
    event = {
        "createdAt": "2026-12-26T12:00:00+00:00",
        "_perf": {
            "polledAt": "2026-12-26T12:00:00.100000+00:00",
            "enqueuedAt": "2026-12-26T12:00:00.110000+00:00",
            "serverSendAt": "2026-12-26T12:00:00.130000+00:00",
        },
    }
    received_at = datetime(
        2026, 12, 26, 12, 0, 0, 180000, tzinfo=timezone.utc
    )
    assert _event_times(event, received_at) == {
        "persistedToPoller": 100,
        "pollerToEnqueue": 10,
        "enqueueToSend": 20,
        "sendToReceive": 50,
    }

    args = Namespace(clients=1, balls=2)
    complete = build_report(
        args,
        start_seq=10,
        connected_count=1,
        client_errors=[],
        received_by_client=[
            [(11, 250.0, {}), (12, 499.0, {})],
        ],
    )
    assert complete["withinOneSecond"] is True
    assert complete["latencyMs"]["max"] == 499
    assert complete["unexpectedDeliveries"] == 0

    incomplete = build_report(
        args,
        start_seq=10,
        connected_count=1,
        client_errors=[],
        received_by_client=[[(11, 1000.0, {})]],
    )
    assert incomplete["withinOneSecond"] is False
    assert incomplete["missingDeliveries"] == 1
