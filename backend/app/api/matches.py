from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.security import admin_only
from app.models.entities import Ball, Match, User
from app.services.balls import deliver, scoreboard, serialize_ball

router = APIRouter(prefix="/api/matches", tags=["matches"])


class ScoreboardResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    match_id: str = Field(alias="matchId")
    team_a: str = Field(alias="teamA")
    team_b: str = Field(alias="teamB")
    innings: int
    runs: int
    wickets: int
    overs: str
    legal_balls: int = Field(alias="legalBalls")
    run_rate: float = Field(alias="runRate")
    extras: int
    striker: str | None
    non_striker: str | None = Field(alias="nonStriker")
    last_delivery: dict[str, Any] | None = Field(alias="lastDelivery")
    status: str
    phase: str = "live"
    current_over: int = Field(default=1, alias="currentOver")
    prediction_target: dict[str, Any] | None = Field(default=None, alias="predictionTarget")
    next_delivery_at: str | None = Field(default=None, alias="nextDeliveryAt")
    simulation_mode: str = Field(default="challenge", alias="simulationMode")
    last_seq: int = Field(alias="lastSeq")


@router.get("")
def matches(db: Session = Depends(get_db)):
    return [
        {
            "id": match.id,
            "teamA": match.team_a,
            "teamB": match.team_b,
            "innings": match.innings,
            "isLive": match.is_live,
            "scoreboard": scoreboard(db, match),
        }
        for match in db.scalars(select(Match).order_by(Match.id)).all()
    ]


@router.get("/{match_id}/balls")
def balls(
    match_id: str,
    since: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    if not db.get(Match, match_id):
        raise HTTPException(404, "Match not found")
    items = db.scalars(
        select(Ball)
        .where(Ball.match_id == match_id, Ball.seq > since)
        .order_by(Ball.seq)
    ).all()
    return {"balls": [serialize_ball(ball) for ball in items]}


@router.get("/{match_id}/scoreboard", response_model=ScoreboardResponse)
def get_scoreboard(match_id: str, db: Session = Depends(get_db)):
    match = db.get(Match, match_id)
    if match is None:
        raise HTTPException(404, "Match not found")
    return scoreboard(db, match)


@router.post("/{match_id}/simulate")
def simulate(
    match_id: str,
    _: User = Depends(admin_only),
    db: Session = Depends(get_db),
):
    if not db.get(Match, match_id):
        raise HTTPException(404, "Match not found")
    return deliver(db, match_id)
