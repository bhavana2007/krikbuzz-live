import asyncio
import json

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.models.entities import Match, Prediction
from app.services.balls import (
    deliver,
    next_delivery_delay_seconds,
    record_next_delivery_schedule,
    scoreboard,
)
from tests.test_engagement import create_fan, open_websocket, save_delivery, _receive_type


@pytest.mark.asyncio
async def test_upcoming_over_prediction_during_current_over_and_over_break(
    client, session_factory
):
    _, token_a = create_fan(session_factory, "Upcoming Fan A")
    _, token_b = create_fan(session_factory, "Upcoming Fan B")
    headers_a = {"Authorization": f"Bearer {token_a}"}
    headers_b = {"Authorization": f"Bearer {token_b}"}

    # Start over 1 with one legal ball; over 2 becomes the upcoming prediction target.
    save_delivery(session_factory, outcome=1)
    sb = (await client.get("/api/matches/demo/scoreboard")).json()
    assert sb["currentOver"] == 1
    assert sb["phase"] == "live"
    assert sb["predictionTarget"] == {"innings": 1, "over": 2, "open": True}

    # Over 1 is locked, over 2 is open during over 1.
    r_locked = await client.post(
        "/api/matches/demo/predictions",
        json={"innings": 1, "over": 1, "bucket": "0-5"},
        headers=headers_a,
    )
    assert r_locked.status_code == 409

    r_open = await client.post(
        "/api/matches/demo/predictions",
        json={"innings": 1, "over": 2, "bucket": "6-10"},
        headers=headers_a,
    )
    assert r_open.status_code == 201
    assert r_open.json()["over"] == 2

    # Finish over 1 (5 more legal balls) -> enters over_break; over 2 stays open.
    for _ in range(5):
        save_delivery(session_factory, outcome=1)
    sb_break = (await client.get("/api/matches/demo/scoreboard")).json()
    assert sb_break["phase"] == "over_break"
    assert sb_break["currentOver"] == 2
    assert sb_break["predictionTarget"] == {"innings": 1, "over": 2, "open": True}

    r_break = await client.post(
        "/api/matches/demo/predictions",
        json={"innings": 1, "over": 2, "bucket": "11+"},
        headers=headers_b,
    )
    assert r_break.status_code == 201


@pytest.mark.asyncio
async def test_target_over_locks_on_first_or_illegal_delivery_and_concurrent_race(
    client, session_factory
):
    _, token_a = create_fan(session_factory, "Illegal Lock Fan")
    _, token_b = create_fan(session_factory, "Race Target Fan")
    # Bowl 6 legal balls to reach over_break before over 2.
    for _ in range(6):
        save_delivery(session_factory, outcome=0)

    # An illegal first delivery (wide) in over 2 locks over 2 immediately.
    save_delivery(session_factory, outcome="wide")
    r_after_wide = await client.post(
        "/api/matches/demo/predictions",
        json={"innings": 1, "over": 2, "bucket": "0-5"},
        headers={"Authorization": f"Bearer {token_a}"},
    )
    assert r_after_wide.status_code == 409

    # Finish over 2 so over 3 is in over_break, then race over 3 start vs prediction.
    for _ in range(6):
        save_delivery(session_factory, outcome=0)
    resp, ball = await asyncio.gather(
        client.post(
            "/api/matches/demo/predictions",
            json={"innings": 1, "over": 3, "bucket": "0-5"},
            headers={"Authorization": f"Bearer {token_b}"},
        ),
        asyncio.to_thread(save_delivery, session_factory, "demo", 1),
    )
    assert resp.status_code in (201, 409)
    assert ball["over"] == 3
    with session_factory() as db:
        rows = db.scalars(select(Prediction).where(Prediction.over == 3)).all()
    assert len(rows) == (1 if resp.status_code == 201 else 0)


@pytest.mark.asyncio
async def test_innings_transitions_final_overs_and_match_restarts(
    client, session_factory
):
    _, token = create_fan(session_factory, "Innings Transition Fan")
    headers = {"Authorization": f"Bearer {token}"}

    # Set max_overs=2 for fast innings transition testing.
    with session_factory() as db:
        match = db.get(Match, "demo")
        assert match is not None
        match.max_overs = 2
        db.commit()

    # Bowl 1 ball of over 2 (final over of innings 1) -> target is innings 2, over 1.
    for _ in range(7):
        save_delivery(session_factory, outcome=1)
    sb_final_inn1 = (await client.get("/api/matches/demo/scoreboard")).json()
    assert sb_final_inn1["innings"] == 1
    assert sb_final_inn1["currentOver"] == 2
    assert sb_final_inn1["predictionTarget"] == {"innings": 2, "over": 1, "open": True}

    # Finish innings 1 -> innings_break; innings 2 over 1 stays open.
    for _ in range(5):
        save_delivery(session_factory, outcome=1)
    sb_break = (await client.get("/api/matches/demo/scoreboard")).json()
    assert sb_break["phase"] == "innings_break"
    assert sb_break["predictionTarget"] == {"innings": 2, "over": 1, "open": True}

    r_inn2 = await client.post(
        "/api/matches/demo/predictions",
        json={"innings": 2, "over": 1, "bucket": "6-10"},
        headers=headers,
    )
    assert r_inn2.status_code == 201

    # Bowl into final over of innings 2 -> no next over in this cycle (locked).
    for _ in range(7):
        save_delivery(session_factory, outcome=1)
    sb_final_inn2 = (await client.get("/api/matches/demo/scoreboard")).json()
    assert sb_final_inn2["innings"] == 2
    assert sb_final_inn2["currentOver"] == 2
    assert sb_final_inn2["predictionTarget"] is None

    r_closed = await client.post(
        "/api/matches/demo/predictions",
        json={"innings": 2, "over": 3, "bucket": "0-5"},
        headers=headers,
    )
    assert r_closed.status_code == 409

    # Finish innings 2 and deliver next ball -> new cycle starts, innings 1 over 2 open.
    for _ in range(6):
        save_delivery(session_factory, outcome=1)
    sb_new_cycle = (await client.get("/api/matches/demo/scoreboard")).json()
    assert sb_new_cycle["innings"] == 1
    assert sb_new_cycle["lastDelivery"]["cycle"] == 2
    assert sb_new_cycle["predictionTarget"] == {"innings": 1, "over": 2, "open": True}


def test_simulation_modes_challenge_and_realistic_intervals(monkeypatch):
    monkeypatch.setattr(settings, "realistic_normal_min_seconds", 12.0)
    monkeypatch.setattr(settings, "realistic_normal_max_seconds", 18.0)
    monkeypatch.setattr(settings, "realistic_boundary_min_seconds", 15.0)
    monkeypatch.setattr(settings, "realistic_boundary_max_seconds", 20.0)
    monkeypatch.setattr(settings, "realistic_wicket_min_seconds", 20.0)
    monkeypatch.setattr(settings, "realistic_wicket_max_seconds", 30.0)
    monkeypatch.setattr(settings, "realistic_over_break_seconds", 25.0)
    monkeypatch.setattr(settings, "realistic_innings_break_seconds", 45.0)

    normal_ball = {"runs": 1, "batterRuns": 1, "wicket": False, "legal": True, "ball": 2}
    boundary_ball = {"runs": 4, "batterRuns": 4, "wicket": False, "legal": True, "ball": 3}
    wicket_ball = {"runs": 0, "batterRuns": 0, "wicket": True, "legal": True, "ball": 4}
    over_end_ball = {"runs": 1, "batterRuns": 1, "wicket": False, "legal": True, "ball": 6}

    assert (
        next_delivery_delay_seconds(
            wicket_ball, max_overs=20, legal_balls=4, wickets=1, mode="challenge", challenge_interval=3.0
        )
        == 3.0
    )

    normal_delay = next_delivery_delay_seconds(
        normal_ball, max_overs=20, legal_balls=2, wickets=0, mode="realistic"
    )
    boundary_delay = next_delivery_delay_seconds(
        boundary_ball, max_overs=20, legal_balls=3, wickets=0, mode="realistic"
    )
    wicket_delay = next_delivery_delay_seconds(
        wicket_ball, max_overs=20, legal_balls=4, wickets=1, mode="realistic"
    )
    over_break_delay = next_delivery_delay_seconds(
        over_end_ball, max_overs=20, legal_balls=6, wickets=1, mode="realistic"
    )
    innings_break_delay = next_delivery_delay_seconds(
        wicket_ball, max_overs=20, legal_balls=10, wickets=10, mode="realistic"
    )

    assert 12.0 <= normal_delay <= 18.0
    assert 15.0 <= boundary_delay <= 20.0
    assert 20.0 <= wicket_delay <= 30.0
    assert over_break_delay == 25.0
    assert innings_break_delay == 45.0


@pytest.mark.asyncio
async def test_realistic_schedule_does_not_block_websocket_delivery(
    started_app, session_factory
):
    async with open_websocket(started_app, "matchId=demo&since=0") as websocket:
        with session_factory() as db:
            ball = deliver(db, "demo", outcome=4)
            next_at = record_next_delivery_schedule(db, "demo", 20.0)
            sb = scoreboard(db, db.get(Match, "demo"))
        assert next_at is not None
        assert sb["nextDeliveryAt"] is not None
        ws_ball = await asyncio.wait_for(_receive_type(websocket, "ball"), timeout=1.0)
        assert ws_ball["seq"] == ball["seq"]
        assert ws_ball["runs"] == 4


def test_initialize_database_adds_next_delivery_at_idempotently(tmp_path):
    from sqlalchemy import URL, create_engine, inspect, text
    from sqlalchemy.orm import Session

    from app.core.db import initialize_database

    db_path = tmp_path / "legacy.sqlite"
    legacy_engine = create_engine(
        URL.create("sqlite", database=str(db_path)),
        connect_args={"check_same_thread": False},
    )
    initialize_database(legacy_engine)
    with Session(legacy_engine) as db:
        db.add(Match(id="demo", team_a="Mumbai", team_b="Chennai", max_overs=20))
        db.commit()
    with legacy_engine.begin() as conn:
        conn.execute(text("ALTER TABLE matches DROP COLUMN next_delivery_at"))

    assert "next_delivery_at" not in {
        col["name"] for col in inspect(legacy_engine).get_columns("matches")
    }

    # Run twice to verify idempotency and preservation of existing rows.
    initialize_database(legacy_engine)
    initialize_database(legacy_engine)

    assert "next_delivery_at" in {
        col["name"] for col in inspect(legacy_engine).get_columns("matches")
    }
    with legacy_engine.connect() as conn:
        row = conn.execute(
            text("SELECT id, team_a, team_b, next_delivery_at FROM matches WHERE id='demo'")
        ).mappings().one()
    assert row["team_a"] == "Mumbai"
    assert row["next_delivery_at"] is None
    legacy_engine.dispose()


@pytest.mark.asyncio
async def test_consecutive_predictions_across_three_overs_with_pending_unsettled_prediction(
    client, session_factory
):
    _, token = create_fan(session_factory, "Consecutive Fan")
    headers = {"Authorization": f"Bearer {token}"}

    # Over 1 active -> predict Over 2
    save_delivery(session_factory, outcome=1)
    r2 = await client.post(
        "/api/matches/demo/predictions",
        json={"innings": 1, "over": 2, "bucket": "6-10"},
        headers=headers,
    )
    assert r2.status_code == 201
    assert r2.json()["points"] is None

    # Finish Over 1 and start Over 2 -> Over 2 is still unsettled, Over 3 opens immediately
    for _ in range(5):
        save_delivery(session_factory, outcome=1)
    save_delivery(session_factory, outcome=1)
    sb2 = (await client.get("/api/matches/demo/scoreboard")).json()
    assert sb2["currentOver"] == 2
    assert sb2["predictionTarget"] == {"innings": 1, "over": 3, "open": True}

    r3 = await client.post(
        "/api/matches/demo/predictions",
        json={"innings": 1, "over": 3, "bucket": "6-10"},
        headers=headers,
    )
    assert r3.status_code == 201

    # Finish Over 2 and start Over 3 -> Over 4 opens immediately
    for _ in range(5):
        save_delivery(session_factory, outcome=1)
    save_delivery(session_factory, outcome=1)
    sb3 = (await client.get("/api/matches/demo/scoreboard")).json()
    assert sb3["currentOver"] == 3
    assert sb3["predictionTarget"] == {"innings": 1, "over": 4, "open": True}

    r4 = await client.post(
        "/api/matches/demo/predictions",
        json={"innings": 1, "over": 4, "bucket": "6-10"},
        headers=headers,
    )
    assert r4.status_code == 201
