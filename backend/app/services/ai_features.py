import asyncio
import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.models.entities import Ball, Commentary, InningsSummary, Match, RealtimeEvent
from app.services.ai import (
    GeminiUnavailable,
    generate_text,
    generate_text_with_source,
    reserve_background_generation,
)

_DEFAULT_GENERATE_TEXT = generate_text

logger = logging.getLogger(__name__)


def _commentary_is_complete(
    factory: sessionmaker[Session], ball: dict[str, Any]
) -> bool:
    with factory() as db:
        existing = db.scalar(
            select(Commentary.text).where(
                Commentary.match_id == ball["matchId"],
                Commentary.cycle == ball["cycle"],
                Commentary.innings == ball["innings"],
                Commentary.seq == ball["seq"],
            )
        )
        return bool(existing)


def _commentary_options(ball: dict[str, Any]) -> list[str]:
    batter = ball.get("batterName") or "The batter"
    if ball["wicket"]:
        return [f"Wicket: {batter} is out.", f"{batter} is dismissed."]
    if ball.get("extrasType") == "wide":
        return ["Wide: one extra run."]
    if ball.get("extrasType") == "no-ball":
        return ["No-ball: one extra run."]
    runs = int(ball["batterRuns"])
    if runs == 0:
        return [f"Dot ball from {batter}.", f"No runs from {batter}."]
    if runs == 4:
        return [f"Four for {batter}.", f"{batter} scores four."]
    if runs == 6:
        return [f"Six for {batter}.", f"{batter} scores six."]
    unit = "run" if runs == 1 else "runs"
    return [f"{batter} scores {runs} {unit}.", f"{runs} {unit} from {batter}."]


def _is_significant_delivery(ball: dict[str, Any]) -> bool:
    """Return True for wickets and boundaries prioritized for generative commentary."""
    return bool(ball.get("wicket")) or int(ball.get("batterRuns", 0)) in (4, 6)


async def create_commentary(
    factory: sessionmaker[Session],
    ball: dict[str, Any],
    *,
    allow_gemini: bool = True,
    background: bool = False,
) -> None:
    if await asyncio.to_thread(_commentary_is_complete, factory, ball):
        return
    options = _commentary_options(ball)
    prompt = (
        "Choose exactly one line from the allowed commentary options. Output the "
        "line verbatim and nothing else. Do not add any facts.\nALLOWED:\n"
        + "\n".join(options)
        + "\nVERIFIED DELIVERY:\n"
        + json.dumps(
            {
                "runs": ball["runs"],
                "batterRuns": ball["batterRuns"],
                "extras": ball["extras"],
                "wicket": ball["wicket"],
                "legal": ball["legal"],
                "batter": ball.get("batterName"),
            },
            separators=(",", ":"),
        )
    )
    source = "fallback"
    commentary = options[0]
    if (
        allow_gemini
        and _is_significant_delivery(ball)
        and (not background or reserve_background_generation())
    ):
        try:
            if generate_text is not _DEFAULT_GENERATE_TEXT:
                candidate = await generate_text(prompt)
                candidate_source = "gemini"
            else:
                candidate, candidate_source = await generate_text_with_source(
                    prompt,
                    background=background,
                    session_factory=factory,
                )
            if candidate in options:
                commentary = candidate
                source = candidate_source
        except GeminiUnavailable:
            pass
        except Exception:
            logger.exception("AI commentary failed; using verified fallback")
    await asyncio.to_thread(
        _complete_commentary, factory, ball, commentary, source
    )


def _complete_commentary(
    factory: sessionmaker[Session],
    ball: dict[str, Any],
    commentary: str,
    source: str,
) -> None:
    with factory() as db:
        match = db.scalar(
            select(Match).where(Match.id == ball["matchId"]).with_for_update()
        )
        if match is None:
            return
        row = db.scalar(
            select(Commentary).where(
                Commentary.match_id == ball["matchId"],
                Commentary.cycle == ball["cycle"],
                Commentary.innings == ball["innings"],
                Commentary.seq == ball["seq"],
            )
        )
        if row is not None and row.text:
            return
        if row is None:
            row = Commentary(
                match_id=ball["matchId"],
                cycle=ball["cycle"],
                innings=ball["innings"],
                seq=ball["seq"],
                text=commentary,
                source=source,
            )
            db.add(row)
        else:
            row.text = commentary
            row.source = source
        db.add(
            RealtimeEvent(
                match_id=ball["matchId"],
                payload=json.dumps(
                    {
                        "type": "commentary",
                        "matchId": ball["matchId"],
                        "cycle": ball["cycle"],
                        "innings": ball["innings"],
                        "seq": ball["seq"],
                        "text": commentary,
                        "source": source,
                    },
                    separators=(",", ":"),
                ),
            )
        )
        try:
            db.commit()
        except IntegrityError:
            db.rollback()


def _innings_facts(
    factory: sessionmaker[Session], match_id: str, cycle: int, innings: int
) -> dict[str, Any] | None:
    with factory() as db:
        match = db.get(Match, match_id)
        if match is None:
            return None
        balls = db.scalars(
            select(Ball)
            .where(
                Ball.match_id == match_id,
                Ball.cycle == cycle,
                Ball.innings == innings,
            )
            .order_by(Ball.seq)
        ).all()
        runs = sum(ball.runs for ball in balls)
        wickets = sum(int(ball.wicket) for ball in balls)
        legal_balls = sum(int(ball.legal) for ball in balls)
        if legal_balls < match.max_overs * 6 and wickets < 10:
            return None
        batter_scores: dict[str, int] = {}
        for ball in balls:
            if ball.batter_name:
                batter_scores[ball.batter_name] = (
                    batter_scores.get(ball.batter_name, 0) + ball.batter_runs
                )
        top_scorer = (
            sorted(batter_scores.items(), key=lambda item: (-item[1], item[0]))[0]
            if batter_scores
            else None
        )
        return {
            "runs": runs,
            "wickets": wickets,
            "legalBalls": legal_balls,
            "overs": f"{legal_balls // 6}.{legal_balls % 6}",
            "fours": sum(ball.batter_runs == 4 for ball in balls),
            "sixes": sum(ball.batter_runs == 6 for ball in balls),
            "extras": sum(ball.extras for ball in balls),
            "topScorer": top_scorer,
        }


async def create_innings_summary(
    factory: sessionmaker[Session],
    match_id: str,
    cycle: int,
    innings: int,
    *,
    allow_gemini: bool = True,
    background: bool = False,
) -> None:
    facts = await asyncio.to_thread(_innings_facts, factory, match_id, cycle, innings)
    if facts is None:
        return
    top_scorer = facts["topScorer"]
    third = (
        f"Top scorer: {top_scorer[0]} with {top_scorer[1]} runs."
        if top_scorer
        else f"The innings included {facts['extras']} extra run(s)."
    )
    options = [
        f"Innings total: {facts['runs']}/{facts['wickets']} in {facts['overs']} overs.",
        f"Boundaries: {facts['fours']} fours and {facts['sixes']} sixes.",
        third,
    ]
    prompt = (
        "Return exactly these three verified highlights in the same order, one "
        "per line. Do not add or alter facts.\n"
        + "\n".join(options)
        + "\nFACTS:\n"
        + json.dumps(facts, separators=(",", ":"))
    )
    highlights = options
    if allow_gemini and (
        not background or reserve_background_generation()
    ):
        try:
            if generate_text is not _DEFAULT_GENERATE_TEXT:
                generated = await generate_text(prompt)
            else:
                generated, _ = await generate_text_with_source(
                    prompt,
                    background=False,
                    session_factory=factory,
                )
            if generated.splitlines() == options:
                highlights = generated.splitlines()
        except GeminiUnavailable:
            pass
        except Exception:
            logger.exception("Gemini innings summary failed; using verified fallback")
    await asyncio.to_thread(
        _complete_summary, factory, match_id, cycle, innings, highlights
    )


def _complete_summary(
    factory: sessionmaker[Session],
    match_id: str,
    cycle: int,
    innings: int,
    highlights: list[str],
) -> None:
    with factory() as db:
        match = db.scalar(select(Match).where(Match.id == match_id).with_for_update())
        if match is None:
            return
        row = db.scalar(
            select(InningsSummary).where(
                InningsSummary.match_id == match_id,
                InningsSummary.cycle == cycle,
                InningsSummary.innings == innings,
            )
        )
        if row is not None and row.highlights != "[]":
            return
        serialized = json.dumps(highlights, separators=(",", ":"))
        if row is None:
            row = InningsSummary(
                match_id=match_id,
                cycle=cycle,
                innings=innings,
                highlights=serialized,
            )
            db.add(row)
        else:
            row.highlights = serialized
        db.add(
            RealtimeEvent(
                match_id=match_id,
                payload=json.dumps(
                    {
                        "type": "innings_summary",
                        "matchId": match_id,
                        "cycle": cycle,
                        "innings": innings,
                        "highlights": highlights,
                    },
                    separators=(",", ":"),
                ),
            )
        )
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
