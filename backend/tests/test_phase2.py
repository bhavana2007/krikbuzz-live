import asyncio
import time
from contextlib import asynccontextmanager
from typing import cast

import pytest
from fastapi import WebSocket, WebSocketDisconnect
from httpx import AsyncClient
from sqlalchemy import URL, create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from starlette.datastructures import QueryParams
from starlette.routing import WebSocketRoute

from app.core.db import initialize_database
from app.main import Hub, WebSocketClient, create_app
from app.models.entities import Ball, Match
from app.services.balls import deliver, scoreboard


class MemoryWebSocket:
    def __init__(self, query: str) -> None:
        self.query_params = QueryParams(query)
        self.registered = asyncio.Event()
        self.disconnected = asyncio.Event()
        self.messages: asyncio.Queue[dict] = asyncio.Queue()
        self.close_code: int | None = None
        self.close_reason: str | None = None

    async def accept(self) -> None:
        return None

    async def send_json(self, payload: dict) -> None:
        await self.messages.put(payload)

    async def receive_text(self) -> str:
        self.registered.set()
        await self.disconnected.wait()
        raise WebSocketDisconnect(code=1000)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.close_code = code
        self.close_reason = reason
        self.disconnected.set()

    async def receive_json(self, timeout: float = 2) -> dict:
        return await asyncio.wait_for(self.messages.get(), timeout)


@asynccontextmanager
async def open_websocket(app, query: str):
    endpoint = next(
        route.endpoint for route in app.routes if isinstance(route, WebSocketRoute)
    )
    websocket = MemoryWebSocket(query)
    task = asyncio.create_task(endpoint(websocket))
    await asyncio.wait_for(websocket.registered.wait(), timeout=2)
    try:
        yield websocket
    finally:
        websocket.disconnected.set()
        await asyncio.wait_for(task, timeout=2)


def save_delivery(
    factory: sessionmaker[Session], match_id: str = "demo", outcome: int | str = 0
) -> dict:
    with factory() as db:
        return deliver(db, match_id, outcome)


def _simulator_state(factory: sessionmaker[Session]) -> tuple[int, int]:
    with factory() as db:
        match = db.get(Match, "demo")
        if match is None:
            return 0, 0
        count = db.query(Ball).filter_by(match_id="demo").count()
        return match.last_seq, count


async def _wait_for_simulator_deliveries(
    factory: sessionmaker[Session], minimum_seq: int, timeout: float = 2.0
) -> tuple[int, int]:
    deadline = time.monotonic() + timeout
    while True:
        state = await asyncio.to_thread(_simulator_state, factory)
        if state[0] >= minimum_seq and state[1] >= minimum_seq:
            return state
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return state
        await asyncio.sleep(min(0.01, remaining))


async def save_delivery_async(
    factory: sessionmaker[Session], match_id: str = "demo", outcome: int | str = 0
) -> dict:
    return await asyncio.to_thread(save_delivery, factory, match_id, outcome)


async def receive_balls(websocket, count: int) -> list[dict]:
    events = []
    while len(events) < count:
        event = await websocket.receive_json()
        if event["type"] == "ball":
            events.append(event)
    return events


@pytest.mark.asyncio
async def test_health_and_match_availability(client: AsyncClient):
    assert (await client.get("/api/health")).json() == {"status": "ok"}
    matches = (await client.get("/api/matches")).json()
    assert {match["id"] for match in matches} == {"demo", "other"}
    response = await client.get("/api/matches/demo/balls?since=0")
    assert response.json() == {"balls": []}


def test_ball_persistence_and_strictly_increasing_sequences(session_factory):
    events = [
        save_delivery(session_factory, outcome=outcome) for outcome in (0, 1, 4)
    ]
    assert [event["seq"] for event in events] == [1, 2, 3]
    with session_factory() as db:
        stored = db.query(Ball).filter_by(match_id="demo").order_by(Ball.seq).all()
        assert [ball.seq for ball in stored] == [1, 2, 3]
        assert [ball.runs for ball in stored] == [0, 1, 4]
        assert [ball.batter_runs for ball in stored] == [0, 1, 4]


def test_extras_wickets_and_scoreboard_use_legal_deliveries(session_factory):
    save_delivery(session_factory, outcome=4)
    wide = save_delivery(session_factory, outcome="wide")
    no_ball = save_delivery(session_factory, outcome="no-ball")
    wicket = save_delivery(session_factory, outcome="wicket")
    assert wide["isLegal"] is False
    assert no_ball["isLegal"] is False
    assert wide["runs"] == no_ball["runs"] == 1
    assert wide["extras"] == no_ball["extras"] == 1
    assert wicket["isWicket"] is True

    with session_factory() as db:
        match = db.get(Match, "demo")
        assert match is not None
        score = scoreboard(db, match)
    assert score["runs"] == 6
    assert score["wickets"] == 1
    assert score["legalBalls"] == 2
    assert score["overs"] == "0.2"
    assert score["extras"] == 2
    assert score["runRate"] == 18.0
    assert score["lastDelivery"]["seq"] == 4


def test_six_legal_deliveries_complete_over_and_extras_do_not_advance(session_factory):
    save_delivery(session_factory, outcome="wide")
    save_delivery(session_factory, outcome="no-ball")
    legal = [save_delivery(session_factory, outcome=1) for _ in range(6)]
    assert [(event["over"], event["ball"]) for event in legal] == [
        (1, 1),
        (1, 2),
        (1, 3),
        (1, 4),
        (1, 5),
        (1, 6),
    ]
    next_ball = save_delivery(session_factory, outcome=0)
    assert (next_ball["over"], next_ball["ball"]) == (2, 1)
    with session_factory() as db:
        match = db.get(Match, "demo")
        assert match is not None
        score = scoreboard(db, match)
    assert score["legalBalls"] == 7
    assert score["overs"] == "1.1"


def test_innings_transition_and_match_restart_preserve_sequence(database):
    _, factory = database
    with factory() as db:
        match = db.get(Match, "demo")
        assert match is not None
        match.max_overs = 1
        db.commit()
    first_innings = [save_delivery(factory, outcome=0) for _ in range(6)]
    assert first_innings[-1]["scoreboard"]["status"] == "innings_break"
    second_innings_first = save_delivery(factory, outcome=4)
    assert second_innings_first["innings"] == 2
    assert second_innings_first["scoreboard"]["runs"] == 4
    for _ in range(5):
        final = save_delivery(factory, outcome=0)
    assert final["scoreboard"]["status"] == "completed"
    restarted = save_delivery(factory, outcome=1)
    assert restarted["seq"] == 13
    assert restarted["cycle"] == 2
    assert restarted["innings"] == 1
    assert restarted["scoreboard"]["runs"] == 1


@pytest.mark.asyncio
async def test_scoreboard_endpoint_and_legacy_ball_route(client, session_factory):
    save_delivery(session_factory, outcome=6)
    response = await client.get("/api/matches/demo/scoreboard")
    assert response.status_code == 200
    assert response.json()["matchId"] == "demo"
    assert response.json()["runs"] == 6
    response = await client.get("/api/matches/demo/balls?since=0")
    assert response.json()["balls"][0]["seq"] == 1


@pytest.mark.asyncio
async def test_two_websocket_clients_receive_each_persisted_ball_in_order(
    started_app, session_factory
):
    async with open_websocket(started_app, "matchId=demo&since=0") as first:
        async with open_websocket(started_app, "matchId=demo&since=0") as second:
            for outcome in (0, 4, "wide"):
                await save_delivery_async(session_factory, outcome=outcome)
            received = await asyncio.gather(
                *(receive_balls(socket, 3) for socket in (first, second))
            )
    for events in received:
        assert [event["seq"] for event in events] == [1, 2, 3]
        assert all(event["type"] == "ball" for event in events)
        assert all(type(event["seq"]) is int for event in events)


@pytest.mark.asyncio
async def test_reconnect_replays_then_transitions_to_live_without_duplicates(
    started_app, session_factory
):
    for outcome in (0, 1, 2):
        save_delivery(session_factory, outcome=outcome)
    async with open_websocket(started_app, "matchId=demo&since=1") as websocket:
        replay = [await websocket.receive_json() for _ in range(2)]
        live = await save_delivery_async(session_factory, outcome=4)
        received_live = (await receive_balls(websocket, 1))[0]
    assert [event["seq"] for event in replay] == [2, 3]
    assert received_live["seq"] == live["seq"] == 4


@pytest.mark.asyncio
async def test_replay_live_handoff_catches_ball_committed_after_replay_query(
    started_app, session_factory, monkeypatch
):
    from app import main as main_module

    original_read = main_module._read_replay
    inserted: list[dict] = []

    def read_then_commit(factory, match_id, since):
        replay_result = original_read(factory, match_id, since)
        if not inserted:
            inserted.append(save_delivery(session_factory, match_id, outcome=4))
        return replay_result

    monkeypatch.setattr(main_module, "_read_replay", read_then_commit)
    async with open_websocket(started_app, "matchId=demo&since=0") as websocket:
        received = await websocket.receive_json()
        assert received["seq"] == inserted[0]["seq"]
        await asyncio.sleep(0.05)
        assert not any(
            subscriber.queue.qsize()
            for subscriber in started_app.state.hub.clients.get("demo", set())
        )


@pytest.mark.asyncio
async def test_match_subscriptions_are_isolated(started_app, session_factory):
    async with open_websocket(started_app, "matchId=demo&since=0") as websocket:
        await save_delivery_async(session_factory, match_id="other", outcome=6)
        expected = await save_delivery_async(
            session_factory, match_id="demo", outcome=1
        )
        event = await websocket.receive_json()
    assert event["matchId"] == "demo"
    assert event["seq"] == expected["seq"]


@pytest.mark.asyncio
async def test_malformed_websocket_cursor_is_closed_cleanly(started_app):
    endpoint = next(
        route.endpoint
        for route in started_app.routes
        if isinstance(route, WebSocketRoute)
    )
    websocket = MemoryWebSocket("matchId=demo&since=not-a-number")
    await endpoint(websocket)
    assert websocket.close_code == 1008
    assert not websocket.registered.is_set()


@pytest.mark.asyncio
async def test_simulator_restart_keeps_sequence_and_persists_deliveries(
    database, local_moderation_factory
):
    test_engine, factory = database
    application = create_app(
        session_factory=factory,
        db_engine=test_engine,
        simulator_enabled=True,
        simulator_interval=0.02,
        poll_interval=0.01,
        moderation_model_factory=local_moderation_factory,
    )
    async with application.router.lifespan_context(application):
        first_last_seq, first_count = await _wait_for_simulator_deliveries(
            factory, minimum_seq=2
        )
    assert first_last_seq >= 2
    assert first_count == first_last_seq

    async with application.router.lifespan_context(application):
        second_last_seq, _ = await _wait_for_simulator_deliveries(
            factory, minimum_seq=first_last_seq + 1
        )
    assert second_last_seq > first_last_seq


@pytest.mark.asyncio
async def test_simulator_runs_on_cadence_without_websocket_clients(
    database, monkeypatch, local_moderation_factory
):
    import app.main as main_module

    test_engine, factory = database
    original_deliver = main_module.deliver
    delivery_starts = []

    def slower_delivery(*args, **kwargs):
        delivery_starts.append(time.monotonic())
        time.sleep(0.08)
        return original_deliver(*args, **kwargs)

    monkeypatch.setattr(main_module, "deliver", slower_delivery)
    application = create_app(
        session_factory=factory,
        db_engine=test_engine,
        simulator_enabled=True,
        simulator_interval=0.25,
        poll_interval=0.01,
        moderation_model_factory=local_moderation_factory,
    )
    async with application.router.lifespan_context(application):
        await asyncio.sleep(0.72)

    assert len(delivery_starts) >= 3
    gaps = [
        later - earlier
        for earlier, later in zip(delivery_starts, delivery_starts[1:])
    ]
    assert max(gaps) <= 0.31


def test_sqlite_simulator_lock_allows_only_one_owner(database):
    from app.main import (
        _release_file_lock,
        _sqlite_lock_file_path,
        _try_file_lock,
    )

    test_engine, _ = database
    lock_path = _sqlite_lock_file_path(test_engine)
    assert lock_path is not None
    first = _try_file_lock(lock_path)
    assert first is not None
    try:
        assert _try_file_lock(lock_path) is None
    finally:
        _release_file_lock(first)

    second = _try_file_lock(lock_path)
    assert second is not None
    _release_file_lock(second)


@pytest.mark.asyncio
async def test_hub_deduplicates_and_queues_in_sequence_order():
    hub = Hub(queue_size=3)
    client = WebSocketClient(websocket=cast(WebSocket, object()), last_seq=5)
    async with hub.lock_for("demo"):
        hub.register("demo", client)
    for seq in (6, 6, 7):
        await hub.broadcast("demo", {"seq": seq, "type": "ball"})
    assert (await client.queue.get())["seq"] == 6
    assert (await client.queue.get())["seq"] == 7


def test_hub_prioritizes_ordered_balls_over_ai_side_events():
    hub = Hub(queue_size=4)
    client = WebSocketClient(websocket=cast(WebSocket, object()), last_seq=5)
    hub.register("demo", client)
    events = (
        {"type": "commentary", "eventId": 1},
        {"type": "chat", "eventId": 2},
        {"type": "ball", "seq": 6},
        {"type": "innings_summary", "eventId": 3},
        {"type": "ball", "seq": 7},
    )
    for event in events:
        hub.broadcast_locked("demo", event)

    queued = [client.queue.get_nowait() for _ in range(4)]
    for _ in queued:
        client.queue.task_done()
    assert [(event["type"], event.get("seq")) for event in queued[:2]] == [
        ("ball", 6),
        ("ball", 7),
    ]
    assert [event["type"] for event in queued[2:]] == ["chat", "commentary"]
    assert all(event.get("eventId") != 3 for event in queued)


def test_legacy_schema_upgrade_preserves_sequences_and_adds_score_fields(tmp_path):
    path = tmp_path / "legacy.sqlite"
    legacy_engine = create_engine(
        URL.create("sqlite", database=str(path)),
        connect_args={"check_same_thread": False},
    )
    with legacy_engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE matches (id VARCHAR(64) PRIMARY KEY, "
                "team_a VARCHAR(80) NOT NULL, team_b VARCHAR(80) NOT NULL, "
                "innings INTEGER NOT NULL, total_runs INTEGER NOT NULL, "
                "wickets INTEGER NOT NULL, legal_balls INTEGER NOT NULL, "
                "last_seq INTEGER NOT NULL, is_live BOOLEAN NOT NULL)"
            )
        )
        connection.execute(
            text(
                "CREATE TABLE balls (id INTEGER PRIMARY KEY, "
                "match_id VARCHAR(64) NOT NULL, seq INTEGER NOT NULL, "
                "innings INTEGER NOT NULL, over INTEGER NOT NULL, "
                "runs INTEGER NOT NULL, wicket BOOLEAN NOT NULL, "
                "legal BOOLEAN NOT NULL, extras_type VARCHAR(20), "
                "created_at DATETIME NOT NULL, UNIQUE(match_id, seq))"
            )
        )
        connection.execute(
            text(
                "INSERT INTO matches VALUES "
                "('demo', 'A', 'B', 1, 1, 0, 0, 0, 1)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO balls VALUES "
                "(:id, 'demo', :seq, 1, :over, :runs, 0, :legal, :extras, "
                "'2026-01-01 00:00:00')"
            ),
            [
                {
                    "id": seq,
                    "seq": seq,
                    "over": 0 if seq <= 6 else 1,
                    "runs": 1 if seq == 7 else 0,
                    "legal": seq <= 6,
                    "extras": "wide" if seq == 7 else None,
                }
                for seq in range(1, 8)
            ],
        )

    initialize_database(legacy_engine)
    with legacy_engine.connect() as connection:
        match = connection.execute(
            text("SELECT last_seq, cycle, max_overs FROM matches WHERE id='demo'")
        ).one()
        ball = connection.execute(
            text(
                "SELECT seq, over, ball, runs, batter_runs, extras, cycle "
                "FROM balls WHERE match_id='demo' AND seq=7"
            )
        ).one()
    assert tuple(match) == (7, 1, 20)
    assert tuple(ball) == (7, 2, 1, 1, 0, 1, 1)
    legacy_engine.dispose()


def test_schema_upgrade_adds_commentary_source_without_replacing_rows(tmp_path):
    legacy_engine = create_engine(
        URL.create("sqlite", database=str(tmp_path / "legacy-commentary.sqlite")),
        connect_args={"check_same_thread": False},
    )
    with legacy_engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE matches ("
                "id VARCHAR(64) PRIMARY KEY, team_a VARCHAR(80) NOT NULL, "
                "team_b VARCHAR(80) NOT NULL, innings INTEGER NOT NULL, "
                "total_runs INTEGER NOT NULL, wickets INTEGER NOT NULL, "
                "legal_balls INTEGER NOT NULL, last_seq INTEGER NOT NULL, "
                "is_live BOOLEAN NOT NULL)"
            )
        )
        connection.execute(
            text(
                "CREATE TABLE commentary ("
                "id INTEGER PRIMARY KEY, match_id VARCHAR(64) NOT NULL, "
                "cycle INTEGER NOT NULL, innings INTEGER NOT NULL, "
                "seq INTEGER NOT NULL, text VARCHAR(240) NOT NULL, "
                "created_at DATETIME NOT NULL)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO matches VALUES "
                "('demo', 'A', 'B', 1, 0, 0, 0, 1, 1)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO commentary VALUES "
                "(1, 'demo', 1, 1, 1, 'Existing verified line', "
                "'2026-01-01 00:00:00')"
            )
        )

    initialize_database(legacy_engine)
    with legacy_engine.connect() as connection:
        row = connection.execute(
            text("SELECT text, source FROM commentary WHERE id=1")
        ).one()
    assert tuple(row) == ("Existing verified line", "unknown")
    legacy_engine.dispose()
