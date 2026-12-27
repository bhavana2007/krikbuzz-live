import logging
import json
import random
import threading
import time
from typing import TypeAlias

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.entities import AIJob, Ball, Match, Prediction, RealtimeEvent, User

DeliveryOutcome: TypeAlias = int | str
logger = logging.getLogger(__name__)

OUTCOMES: tuple[DeliveryOutcome, ...] = (
    0,
    1,
    2,
    3,
    4,
    6,
    "wide",
    "no-ball",
    "wicket",
)
OUTCOME_WEIGHTS = (28, 25, 16, 3, 13, 6, 4, 3, 2)
_delivery_lock = threading.RLock()


def serialize_ball(ball: Ball) -> dict:
    return {
        "type": "ball",
        "matchId": ball.match_id,
        "seq": ball.seq,
        "cycle": ball.cycle,
        "innings": ball.innings,
        "over": ball.over,
        "ball": ball.ball,
        "runs": ball.runs,
        "batterRuns": ball.batter_runs,
        "extras": ball.extras,
        "wicket": ball.wicket,
        "isWicket": ball.wicket,
        "legal": ball.legal,
        "isLegal": ball.legal,
        "extrasType": ball.extras_type,
        "batterName": ball.batter_name,
        "createdAt": ball.created_at.isoformat(),
    }


def _innings_complete(match: Match) -> bool:
    return match.legal_balls >= match.max_overs * 6 or match.wickets >= 10


def _reset_innings(match: Match, innings: int) -> None:
    match.innings = innings
    match.total_runs = 0
    match.wickets = 0
    match.legal_balls = 0
    match.is_live = True
    match.striker_name = None
    match.non_striker_name = None
    match.next_batter_number = 3


def _ensure_openers(match: Match) -> None:
    if match.striker_name and match.non_striker_name:
        return
    team = match.team_a if match.innings == 1 else match.team_b
    match.striker_name = f"{team} batter 1"
    match.non_striker_name = f"{team} batter 2"
    match.next_batter_number = max(match.next_batter_number, 3)


def _leaderboard_rows(db: Session, match_id: str, cycle: int) -> list[dict]:
    predictions = db.scalars(
        select(Prediction).where(
            Prediction.match_id == match_id,
            Prediction.cycle == cycle,
        )
    ).all()
    user_ids = {prediction.user_id for prediction in predictions}
    users = {
        user.id: user.name
        for user in db.scalars(select(User).where(User.id.in_(user_ids))).all()
    } if user_ids else {}
    totals: dict[int, int] = {}
    for prediction in predictions:
        totals[prediction.user_id] = (
            totals.get(prediction.user_id, 0) + int(prediction.points or 0)
        )
    return [
        {"userId": user_id, "name": users.get(user_id, "Fan"), "points": points}
        for user_id, points in sorted(
            totals.items(), key=lambda item: (-item[1], users.get(item[0], ""))
        )
    ]


def _settle_predictions(
    db: Session, match: Match, cycle: int, innings: int, over: int
) -> None:
    pending = db.scalars(
        select(Prediction)
        .where(
            Prediction.match_id == match.id,
            Prediction.cycle == cycle,
            Prediction.innings == innings,
            Prediction.over == over,
            Prediction.points.is_(None),
        )
        .with_for_update()
    ).all()
    if not pending:
        return
    actual_runs = sum(
        db.scalars(
            select(Ball.runs).where(
                Ball.match_id == match.id,
                Ball.cycle == cycle,
                Ball.innings == innings,
                Ball.over == over,
            )
        ).all()
    )
    actual_bucket = "0-5" if actual_runs <= 5 else "6-10" if actual_runs <= 10 else "11+"
    bucket_order = {"0-5": 0, "6-10": 1, "11+": 2}
    for prediction in pending:
        distance = abs(bucket_order[prediction.bucket] - bucket_order[actual_bucket])
        prediction.points = 10 if distance == 0 else 3 if distance == 1 else 0
    db.flush()
    db.add(
        RealtimeEvent(
            match_id=match.id,
            payload=json.dumps(
                {
                    "type": "leaderboard",
                    "matchId": match.id,
                    "cycle": cycle,
                    "innings": innings,
                    "over": over,
                    "leaderboard": _leaderboard_rows(db, match.id, cycle),
                },
                separators=(",", ":"),
            ),
        )
    )


def _enqueue_ai_job(
    db: Session,
    kind: str,
    match: Match,
    cycle: int,
    innings: int,
    seq: int,
    priority: int = 0,
) -> None:
    db.add(
        AIJob(
            kind=kind,
            match_id=match.id,
            cycle=cycle,
            innings=innings,
            seq=seq,
            priority=priority,
        )
    )


def _prepare_next_innings(match: Match) -> None:
    if not match.is_live:
        match.cycle += 1
        _reset_innings(match, 1)
    elif match.innings == 1 and _innings_complete(match):
        _reset_innings(match, 2)


def scoreboard(db: Session, match: Match) -> dict:
    deliveries = db.scalars(
        select(Ball)
        .where(
            Ball.match_id == match.id,
            Ball.cycle == match.cycle,
            Ball.innings == match.innings,
        )
        .order_by(Ball.seq)
    ).all()
    runs = sum(ball.runs for ball in deliveries)
    wickets = sum(int(ball.wicket) for ball in deliveries)
    legal_balls = sum(int(ball.legal) for ball in deliveries)
    extras = sum(ball.extras for ball in deliveries)
    completed = legal_balls >= match.max_overs * 6 or wickets >= 10

    if not match.is_live:
        status = "completed"
    elif match.innings == 1 and completed:
        status = "innings_break"
    else:
        status = "live"

    return {
        "matchId": match.id,
        "teamA": match.team_a,
        "teamB": match.team_b,
        "innings": match.innings,
        "runs": runs,
        "wickets": wickets,
        "overs": f"{legal_balls // 6}.{legal_balls % 6}",
        "legalBalls": legal_balls,
        "runRate": round(runs * 6 / legal_balls, 2) if legal_balls else 0,
        "extras": extras,
        "striker": match.striker_name,
        "nonStriker": match.non_striker_name,
        "lastDelivery": serialize_ball(deliveries[-1]) if deliveries else None,
        "status": status,
        "lastSeq": match.last_seq,
    }


def _outcome_values(outcome: DeliveryOutcome) -> tuple[int, int, int, bool, bool, str | None]:
    if outcome == "wide":
        return 1, 0, 1, False, False, "wide"
    if outcome == "no-ball":
        return 1, 0, 1, False, False, "no-ball"
    if outcome == "wicket":
        return 0, 0, 0, True, True, None
    if isinstance(outcome, int) and outcome in (0, 1, 2, 3, 4, 6):
        return outcome, outcome, 0, True, False, None
    raise ValueError(f"Unsupported delivery outcome: {outcome!r}")


def _deliver(
    db: Session,
    match_id: str,
    outcome: DeliveryOutcome | None = None,
) -> dict:
    """Persist one delivery and return the event only after the transaction commits."""
    transaction_started = time.perf_counter_ns()
    match = db.scalar(
        select(Match).where(Match.id == match_id).with_for_update()
    )
    if match is None:
        raise ValueError("Match not found")

    _prepare_next_innings(match)
    _ensure_openers(match)
    selected_outcome = (
        outcome
        if outcome is not None
        else random.choices(OUTCOMES, weights=OUTCOME_WEIGHTS, k=1)[0]
    )
    runs, batter_runs, extras, legal, wicket, extras_type = _outcome_values(
        selected_outcome
    )
    legal_before = match.legal_balls
    ball = Ball(
        match_id=match.id,
        seq=match.last_seq + 1,
        cycle=match.cycle,
        innings=match.innings,
        over=legal_before // 6 + 1,
        ball=legal_before % 6 + 1,
        runs=runs,
        batter_runs=batter_runs,
        extras=extras,
        wicket=wicket,
        legal=legal,
        extras_type=extras_type,
        batter_name=match.striker_name,
    )
    db.add(ball)
    match.last_seq += 1
    match.total_runs += runs
    match.wickets += int(wicket)
    match.legal_balls += int(legal)
    if wicket:
        match.striker_name = f"{match.team_a if match.innings == 1 else match.team_b} batter {match.next_batter_number}"
        match.next_batter_number += 1
    elif batter_runs % 2:
        match.striker_name, match.non_striker_name = (
            match.non_striker_name,
            match.striker_name,
        )
    if legal and match.legal_balls % 6 == 0:
        match.striker_name, match.non_striker_name = (
            match.non_striker_name,
            match.striker_name,
        )

    db.flush()
    event = serialize_ball(ball)
    event["scoreboard"] = scoreboard(db, match)
    innings_complete = _innings_complete(match)
    if innings_complete or (legal and match.legal_balls % 6 == 0):
        _settle_predictions(
            db, match, ball.cycle, ball.innings, ball.over
        )
    if match.innings == 2 and innings_complete:
        match.is_live = False
        event["scoreboard"]["status"] = "completed"
    elif match.innings == 1 and innings_complete:
        event["scoreboard"]["status"] = "innings_break"

    _enqueue_ai_job(
        db, "commentary", match, ball.cycle, ball.innings, ball.seq
    )
    if innings_complete:
        _enqueue_ai_job(
            db, "summary", match, ball.cycle, ball.innings, 0
        )
    db.commit()
    if settings.enable_perf_trace:
        logger.info(
            "Delivery transaction timing",
            extra={
                "match_id": match.id,
                "seq": ball.seq,
                "transaction_ms": (time.perf_counter_ns() - transaction_started)
                / 1_000_000,
                "created_at": ball.created_at.isoformat(),
            },
        )
    logger.info(
        "Persisted delivery",
        extra={
            "match_id": match.id,
            "cycle": match.cycle,
            "innings": ball.innings,
            "seq": ball.seq,
        },
    )
    return event


def deliver(
    db: Session,
    match_id: str,
    outcome: DeliveryOutcome | None = None,
) -> dict:
    # SQLite ignores SELECT FOR UPDATE; serialize writers in its documented
    # single-process development mode. PostgreSQL row locks remain authoritative.
    with _delivery_lock:
        return _deliver(db, match_id, outcome)
