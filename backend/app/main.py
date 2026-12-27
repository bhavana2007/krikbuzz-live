import asyncio
import heapq
import json
import logging
import os
import re
import threading
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import count
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import func, select, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session, sessionmaker

from app.api.auth import router as auth_router
from app.api.engagement import router as engagement_router
from app.api.matches import router as match_router
from app.core.config import settings
from app.core.db import (
    SessionLocal,
    engine,
    get_db,
    initialize_database,
)
from app.models.entities import Ball, Match, RealtimeEvent
from app.services.ai import close_clients
from app.services.balls import (
    deliver,
    next_delivery_delay_seconds,
    record_next_delivery_schedule,
    serialize_ball,
)
from app.services.ai_queue import (
    AI_WORKER_COUNT,
    ai_worker,
    commentary_backfill_worker,
    new_worker_id,
    recover_ai_jobs,
    release_worker_jobs,
)
from app.services.moderation import (
    ChatModerator,
    ModerationModelLoadError,
    load_local_moderator,
)

logger = logging.getLogger(__name__)
SIMULATOR_LOCK_ID = 4_702_961_853
POLL_BATCH_SIZE = 100


class PriorityEventQueue(
    asyncio.PriorityQueue[tuple[int, int, int, dict[str, Any]]]
):
    _queue: list[tuple[int, int, int, dict[str, Any]]]

    def __init__(self, maxsize: int = 0) -> None:
        super().__init__(maxsize=maxsize)
        self._order = count()

    def put_nowait(self, event: dict[str, Any]) -> None:
        is_ball = event["type"] == "ball"
        is_ai_side_event = event["type"] in ("commentary", "innings_summary")
        priority = 0 if is_ball else 2 if is_ai_side_event else 1
        order = int(event.get("seq", event.get("eventId", 0)))
        if self.full() and is_ball:
            side_indexes = [
                index
                for index, queued in enumerate(self._queue)
                if queued[0] > 1
            ]
            if side_indexes:
                newest_side = max(
                    side_indexes, key=lambda index: self._queue[index][1]
                )
                # Preserve live balls when a slow client has queued AI updates.
                self._queue.pop(newest_side)
                heapq.heapify(self._queue)
                self.task_done()
        super().put_nowait((priority, order, next(self._order), event))

    async def get(self) -> dict[str, Any]:
        item = await super().get()
        if isinstance(item, dict):
            return item
        return item[3]

    def get_nowait(self) -> dict[str, Any]:
        return super().get_nowait()[3]


@dataclass(eq=False)
class WebSocketClient:
    websocket: WebSocket
    last_seq: int
    last_event_id: int = 0
    queue: PriorityEventQueue = field(default_factory=PriorityEventQueue)


class Hub:
    def __init__(self, queue_size: int) -> None:
        self.clients: dict[str, set[WebSocketClient]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._queue_size = max(1, queue_size)

    def lock_for(self, match_id: str) -> asyncio.Lock:
        return self._locks.setdefault(match_id, asyncio.Lock())

    def active_match_ids(self) -> list[str]:
        return [match_id for match_id, clients in self.clients.items() if clients]

    def register(self, match_id: str, client: WebSocketClient) -> None:
        client.queue = PriorityEventQueue(maxsize=self._queue_size)
        self.clients.setdefault(match_id, set()).add(client)

    def unregister(self, match_id: str, client: WebSocketClient) -> None:
        subscribers = self.clients.get(match_id)
        if subscribers is not None:
            subscribers.discard(client)
            if not subscribers:
                self.clients.pop(match_id, None)

    def broadcast_locked(self, match_id: str, payload: dict[str, Any]) -> None:
        disconnected: list[WebSocketClient] = []
        for client in tuple(self.clients.get(match_id, set())):
            if payload["type"] == "ball":
                if payload["seq"] <= client.last_seq:
                    continue
            elif (
                payload.get("eventId") is not None
                and payload["eventId"] <= client.last_event_id
            ):
                continue
            try:
                if settings.enable_perf_trace and payload["type"] == "ball":
                    payload.setdefault("_perf", {})["enqueuedAt"] = (
                        datetime.now(timezone.utc).isoformat()
                    )
                client.queue.put_nowait(payload)
                if payload["type"] == "ball":
                    client.last_seq = payload["seq"]
                elif payload.get("eventId") is not None:
                    client.last_event_id = payload["eventId"]
            except asyncio.QueueFull:
                disconnected.append(client)
                asyncio.create_task(self._close_slow_client(match_id, client))
        for client in disconnected:
            self.unregister(match_id, client)

    async def broadcast(self, match_id: str, payload: dict[str, Any]) -> None:
        async with self.lock_for(match_id):
            self.broadcast_locked(match_id, payload)

    async def _close_slow_client(
        self, match_id: str, client: WebSocketClient
    ) -> None:
        self.unregister(match_id, client)
        with suppress(Exception):
            await client.websocket.close(
                code=1013,
                reason="Client is too slow; reconnect with its last sequence",
            )


def _create_demo(session_factory: sessionmaker[Session], max_overs: int) -> None:
    with session_factory() as db:
        match = db.get(Match, "demo")
        if match is None:
            db.add(
                Match(
                    id="demo",
                    team_a="Mumbai",
                    team_b="Chennai",
                    max_overs=max_overs,
                )
            )
        else:
            match.max_overs = max(match.max_overs, max_overs)
        db.commit()


def _read_replay(
    session_factory: sessionmaker[Session], match_id: str, since: int
) -> tuple[int | None, list[dict[str, Any]]]:
    with session_factory() as db:
        match = db.get(Match, match_id)
        if match is None:
            return None, []
        balls = db.scalars(
            select(Ball)
            .where(Ball.match_id == match_id, Ball.seq > since)
            .order_by(Ball.seq)
        ).all()
        return match.last_seq, [serialize_ball(ball) for ball in balls]


def _read_events_after(
    session_factory: sessionmaker[Session], match_id: str, since: int
) -> list[dict[str, Any]]:
    with session_factory() as db:
        balls = db.scalars(
            select(Ball)
            .where(Ball.match_id == match_id, Ball.seq > since)
            .order_by(Ball.seq)
            .limit(POLL_BATCH_SIZE)
        ).all()
        return [serialize_ball(ball) for ball in balls]


def _read_realtime_events_after(
    session_factory: sessionmaker[Session], match_id: str, after_id: int
) -> list[dict[str, Any]]:
    with session_factory() as db:
        rows = db.scalars(
            select(RealtimeEvent)
            .where(
                RealtimeEvent.match_id == match_id,
                RealtimeEvent.id > after_id,
            )
            .order_by(RealtimeEvent.id)
            .limit(POLL_BATCH_SIZE)
        ).all()
        events = []
        for row in rows:
            payload = json.loads(row.payload)
            payload["eventId"] = row.id
            events.append(payload)
        return events


def _latest_realtime_event_id(
    session_factory: sessionmaker[Session], match_id: str
) -> int:
    with session_factory() as db:
        return int(
            db.scalar(
                select(func.max(RealtimeEvent.id)).where(
                    RealtimeEvent.match_id == match_id
                )
            )
            or 0
        )


def _initial_event_cursors(
    session_factory: sessionmaker[Session],
) -> tuple[dict[str, int], dict[str, int]]:
    with session_factory() as db:
        ball_cursors = {
            match_id: last_seq
            for match_id, last_seq in db.execute(
                select(Match.id, Match.last_seq)
            )
        }
    return ball_cursors, {match_id: 0 for match_id in ball_cursors}


def _all_match_ids(session_factory: sessionmaker[Session]) -> list[str]:
    with session_factory() as db:
        return list(db.scalars(select(Match.id)).all())


def _try_simulator_lock(db_engine: Engine) -> Connection | None:
    connection = db_engine.connect()
    try:
        acquired = connection.execute(
            text("SELECT pg_try_advisory_lock(:lock_id)"),
            {"lock_id": SIMULATOR_LOCK_ID},
        ).scalar_one()
        connection.commit()
    except Exception:
        connection.close()
        raise
    if acquired:
        logger.info("Acquired PostgreSQL demo simulator leadership")
        return connection
    connection.close()
    return None


def _sqlite_lock_file_path(db_engine: Engine) -> Path | None:
    database = db_engine.url.database
    if (
        db_engine.dialect.name != "sqlite"
        or not database
        or database == ":memory:"
        or database.startswith("file:")
    ):
        return None
    return Path(f"{Path(database).expanduser().resolve()}.simulator.lock")


def _try_file_lock(path: Path):
    handle = path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def _release_file_lock(handle) -> None:
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _simulator_worker(
    session_factory: sessionmaker[Session],
    db_engine: Engine,
    interval: float,
    stop_event: threading.Event,
) -> None:
    sqlite_mode = db_engine.dialect.name == "sqlite"
    interval = min(3.0, max(0.05, interval))
    lock_connection: Connection | None = None
    sqlite_lock_handle = None
    sqlite_lock_path = _sqlite_lock_file_path(db_engine)
    if sqlite_lock_path is not None:
        try:
            sqlite_lock_handle = _try_file_lock(sqlite_lock_path)
        except OSError:
            logger.exception("Could not acquire SQLite simulator leadership")
            return
        if sqlite_lock_handle is None:
            logger.info("Another process owns the SQLite demo simulator")
            return
    next_delivery = time.monotonic()
    try:
        while not stop_event.is_set():
            if not sqlite_mode and lock_connection is None:
                try:
                    lock_connection = _try_simulator_lock(db_engine)
                except Exception:
                    logger.exception("Could not check simulator leadership")
                    stop_event.wait(1)
                    continue
                if lock_connection is None:
                    stop_event.wait(1)
                    continue

            if lock_connection is not None:
                try:
                    lock_connection.execute(text("SELECT 1"))
                    lock_connection.commit()
                except Exception:
                    logger.exception("Simulator leadership connection was lost")
                    lock_connection.close()
                    lock_connection = None
                    continue

            delay = interval
            try:
                if lock_connection is not None:
                    with session_factory(bind=lock_connection) as db:
                        ball = deliver(db, "demo")
                        match_row = db.get(Match, "demo")
                        delay = next_delivery_delay_seconds(
                            ball,
                            max_overs=match_row.max_overs if match_row else settings.demo_max_overs,
                            legal_balls=match_row.legal_balls if match_row else 0,
                            wickets=match_row.wickets if match_row else 0,
                            challenge_interval=interval,
                        )
                        record_next_delivery_schedule(db, "demo", delay)
                else:
                    with session_factory() as db:
                        ball = deliver(db, "demo")
                        match_row = db.get(Match, "demo")
                        delay = next_delivery_delay_seconds(
                            ball,
                            max_overs=match_row.max_overs if match_row else settings.demo_max_overs,
                            legal_balls=match_row.legal_balls if match_row else 0,
                            wickets=match_row.wickets if match_row else 0,
                            challenge_interval=interval,
                        )
                        record_next_delivery_schedule(db, "demo", delay)
            except Exception:
                logger.exception("Demo simulator delivery failed")

            if settings.simulation_mode.strip().lower() == "realistic":
                next_delivery = time.monotonic() + delay
            else:
                next_delivery += delay
            stop_event.wait(max(0, next_delivery - time.monotonic()))
    finally:
        if lock_connection is not None:
            try:
                lock_connection.execute(
                    text("SELECT pg_advisory_unlock(:lock_id)"),
                    {"lock_id": SIMULATOR_LOCK_ID},
                )
            except Exception:
                logger.exception("Could not release simulator leadership lock")
            finally:
                lock_connection.close()
        if sqlite_lock_handle is not None:
            _release_file_lock(sqlite_lock_handle)


async def _event_poller(
    hub: Hub,
    session_factory: sessionmaker[Session],
    interval: float,
    ball_cursors: dict[str, int],
    side_cursors: dict[str, int],
) -> None:
    interval = min(0.5, max(0.01, interval))
    match_ids: list[str] = []
    refresh_matches_at = 0.0
    while True:
        if time.monotonic() >= refresh_matches_at:
            try:
                match_ids = await asyncio.to_thread(_all_match_ids, session_factory)
                refresh_matches_at = time.monotonic() + 1.0
            except Exception:
                logger.exception("Could not list matches for event polling")
                await asyncio.sleep(interval)
                continue
        for match_id in match_ids:
            try:
                cursor = ball_cursors.get(match_id, 0)
                events = await asyncio.to_thread(
                    _read_events_after, session_factory, match_id, cursor
                )
                if settings.enable_perf_trace:
                    polled_at = datetime.now(timezone.utc).isoformat()
                    for event in events:
                        event["_perf"] = {"polledAt": polled_at}
                side_events = []
                if hub.clients.get(match_id):
                    side_events = await asyncio.to_thread(
                        _read_realtime_events_after,
                        session_factory,
                        match_id,
                        side_cursors.get(match_id, 0),
                    )
                async with hub.lock_for(match_id):
                    clients = tuple(hub.clients.get(match_id, set()))
                    for event in events:
                        if clients:
                            hub.broadcast_locked(match_id, event)
                        cursor = event["seq"]
                    ball_cursors[match_id] = cursor
                    if clients:
                        for event in side_events:
                            if event["eventId"] <= side_cursors.get(match_id, 0):
                                continue
                            hub.broadcast_locked(match_id, event)
                            side_cursors[match_id] = event["eventId"]
            except Exception:
                logger.exception("Stored event polling failed for %s", match_id)
        await asyncio.sleep(interval)


def create_app(
    session_factory: sessionmaker[Session] = SessionLocal,
    db_engine: Engine = engine,
    simulator_enabled: bool = settings.enable_simulator,
    simulator_interval: float = settings.demo_interval_seconds,
    poll_interval: float = settings.event_poll_interval_seconds,
    websocket_queue_size: int = settings.websocket_queue_size,
    max_overs: int = settings.demo_max_overs,
    moderation_model_factory: Callable[[], ChatModerator] | None = None,
) -> FastAPI:
    hub = Hub(websocket_queue_size)
    stop_event = threading.Event()
    create_moderator = moderation_model_factory or (
        lambda: load_local_moderator(settings.moderation_model_cache_dir)
    )

    async def _load_moderator(application: FastAPI) -> None:
        try:
            moderator = await asyncio.to_thread(create_moderator)
        except ModerationModelLoadError as error:
            logger.error(
                "Local chat moderation is unavailable; chat remains fail-closed: %s",
                error,
            )
            return
        application.state.chat_moderator = moderator

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        stop_event.clear()
        await asyncio.to_thread(initialize_database, db_engine)
        await asyncio.to_thread(_create_demo, session_factory, max_overs)
        await asyncio.to_thread(recover_ai_jobs, session_factory)
        ball_cursors, side_cursors = await asyncio.to_thread(
            _initial_event_cursors, session_factory
        )
        application.state.hub = hub
        application.state.side_cursors = side_cursors
        application.state.chat_moderator = None
        moderation_task = asyncio.create_task(
            _load_moderator(application),
            name="local-chat-moderation-load",
        )
        worker_ids = [new_worker_id() for _ in range(AI_WORKER_COUNT)]
        worker_tasks = [
            asyncio.create_task(ai_worker(session_factory, worker_id))
            for worker_id in worker_ids
        ]
        backfill_task = asyncio.create_task(
            commentary_backfill_worker(session_factory)
        )
        poller_task = asyncio.create_task(
            _event_poller(
                hub,
                session_factory,
                poll_interval,
                ball_cursors,
                side_cursors,
            )
        )
        simulator_task = (
            asyncio.create_task(
                asyncio.to_thread(
                    _simulator_worker,
                    session_factory,
                    db_engine,
                    simulator_interval,
                    stop_event,
                )
            )
            if simulator_enabled
            else None
        )
        await moderation_task
        try:
            yield
        finally:
            stop_event.set()
            poller_task.cancel()
            backfill_task.cancel()
            for task in worker_tasks:
                task.cancel()
            with suppress(asyncio.CancelledError):
                await poller_task
            with suppress(asyncio.CancelledError):
                await backfill_task
            await asyncio.gather(*worker_tasks, return_exceptions=True)
            if simulator_task is not None:
                await simulator_task
            await moderation_task
            moderator = application.state.chat_moderator
            if moderator is not None:
                await asyncio.to_thread(moderator.close)
            for worker_id in worker_ids:
                await asyncio.to_thread(
                    release_worker_jobs, session_factory, worker_id
                )
            await close_clients()

    application = FastAPI(title="Krikbuzz Live API", lifespan=lifespan)
    application.state.hub = hub
    application.state.session_factory = session_factory

    def override_get_db() -> Iterator[Session]:
        yield from _db_dependency(session_factory)

    application.dependency_overrides[get_db] = override_get_db
    application.add_middleware(
        CORSMiddleware,
        allow_origins=[origin.strip() for origin in settings.cors_origins.split(",")],
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Answer-Source"],
    )
    application.include_router(auth_router)
    application.include_router(match_router)
    application.include_router(engagement_router)

    @application.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.websocket("/ws")
    async def ws_match(websocket: WebSocket) -> None:
        match_id = websocket.query_params.get("matchId", "demo")
        raw_since = websocket.query_params.get("since", "0")
        if not re.fullmatch(r"[0-9]{1,18}", raw_since):
            await websocket.close(code=1008, reason="since must be a non-negative integer")
            return
        since = int(raw_since)

        await websocket.accept()
        lock = hub.lock_for(match_id)
        client = WebSocketClient(websocket=websocket, last_seq=since)
        sender_task: asyncio.Task[None] | None = None
        registered = False
        try:
            async with lock:
                match_last_seq, replay = await asyncio.to_thread(
                    _read_replay, session_factory, match_id, since
                )
                if match_last_seq is None:
                    await websocket.close(code=4404, reason="Match not found")
                    return
                if since > match_last_seq:
                    await websocket.close(
                        code=1008,
                        reason="since exceeds the latest sequence",
                    )
                    return
                for event in replay:
                    await websocket.send_json(event)
                    client.last_seq = event["seq"]
                if not hub.clients.get(match_id):
                    application.state.side_cursors[match_id] = (
                        await asyncio.to_thread(
                            _latest_realtime_event_id, session_factory, match_id
                        )
                    )
                hub.register(match_id, client)
                registered = True
            sender_task = asyncio.create_task(_send_events(hub, match_id, client))
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        except Exception:
            logger.exception("WebSocket subscription failed for %s", match_id)
            with suppress(Exception):
                await websocket.close(code=1011)
        finally:
            if registered:
                async with lock:
                    hub.unregister(match_id, client)
            if sender_task is not None:
                sender_task.cancel()
                with suppress(asyncio.CancelledError):
                    await sender_task

    return application


def _db_dependency(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    with session_factory() as db:
        yield db


async def _send_events(hub: Hub, match_id: str, client: WebSocketClient) -> None:
    try:
        while True:
            event = await client.queue.get()
            try:
                outgoing = event
                if settings.enable_perf_trace and event["type"] == "ball":
                    outgoing = dict(event)
                    outgoing["_perf"] = {
                        **event.get("_perf", {}),
                        "serverSendAt": datetime.now(timezone.utc).isoformat(),
                    }
                await client.websocket.send_json(outgoing)
            finally:
                client.queue.task_done()
    except WebSocketDisconnect:
        hub.unregister(match_id, client)
    except Exception:
        logger.exception("Removing disconnected WebSocket client for %s", match_id)
        hub.unregister(match_id, client)
        with suppress(Exception):
            await client.websocket.close(code=1011)


app = create_app()
