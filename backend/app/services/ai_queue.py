import asyncio
import logging
import threading
from datetime import timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.models.entities import AIJob, Ball, Commentary, InningsSummary, utcnow
from app.services.ai_features import create_commentary, create_innings_summary
from app.services.balls import serialize_ball

logger = logging.getLogger(__name__)
AI_WORKER_COUNT = 2
BACKFILL_BATCH_SIZE = 10
BACKFILL_INTERVAL_SECONDS = 0.5
MAX_JOB_ATTEMPTS = 5
JOB_LEASE_SECONDS = 30
LIVE_JOB_MAX_AGE_SECONDS = 10
_claim_lock = threading.Lock()


def new_worker_id() -> str:
    return uuid4().hex


def backfill_commentary_jobs(
    factory: sessionmaker[Session], limit: int = BACKFILL_BATCH_SIZE
) -> int:
    with factory() as db:
        missing = db.scalars(
            select(Ball)
            .outerjoin(
                Commentary,
                and_(
                    Commentary.match_id == Ball.match_id,
                    Commentary.cycle == Ball.cycle,
                    Commentary.innings == Ball.innings,
                    Commentary.seq == Ball.seq,
                ),
            )
            .outerjoin(
                AIJob,
                and_(
                    AIJob.kind == "commentary",
                    AIJob.match_id == Ball.match_id,
                    AIJob.cycle == Ball.cycle,
                    AIJob.innings == Ball.innings,
                    AIJob.seq == Ball.seq,
                ),
            )
            .where(
                or_(Commentary.id.is_(None), Commentary.text == ""),
                AIJob.id.is_(None),
            )
            .order_by(Ball.match_id, Ball.cycle, Ball.innings, Ball.seq)
            .limit(limit)
        ).all()
        jobs = [
            AIJob(
                kind="commentary",
                match_id=ball.match_id,
                cycle=ball.cycle,
                innings=ball.innings,
                seq=ball.seq,
                priority=10,
            )
            for ball in missing
        ]
        remaining = max(0, limit - len(jobs))
        if remaining:
            summaries = db.scalars(
                select(InningsSummary)
                .outerjoin(
                    AIJob,
                    and_(
                        AIJob.kind == "summary",
                        AIJob.match_id == InningsSummary.match_id,
                        AIJob.cycle == InningsSummary.cycle,
                        AIJob.innings == InningsSummary.innings,
                        AIJob.seq == 0,
                    ),
                )
                .where(
                    InningsSummary.highlights == "[]",
                    AIJob.id.is_(None),
                )
                .order_by(
                    InningsSummary.match_id,
                    InningsSummary.cycle,
                    InningsSummary.innings,
                )
                .limit(remaining)
            ).all()
            jobs.extend(
                AIJob(
                    kind="summary",
                    match_id=summary.match_id,
                    cycle=summary.cycle,
                    innings=summary.innings,
                    seq=0,
                    priority=10,
                )
                for summary in summaries
            )
        if not jobs:
            return 0
        db.add_all(jobs)
        db.commit()
        return len(jobs)


def recover_ai_jobs(factory: sessionmaker[Session]) -> int:
    now = utcnow()
    cutoff = now - timedelta(seconds=JOB_LEASE_SECONDS)
    live_cutoff = now - timedelta(seconds=LIVE_JOB_MAX_AGE_SECONDS)
    with factory() as db:
        recovered_jobs = db.scalars(
            update(AIJob)
            .where(
                or_(
                    AIJob.status == "failed",
                    and_(
                        AIJob.status == "running",
                        AIJob.claimed_at < cutoff,
                    ),
                )
            )
            .values(
                status="pending",
                attempts=0,
                available_at=now,
                claimed_by=None,
                claimed_at=None,
                last_error=None,
            )
            .returning(AIJob.id)
        ).all()
        db.execute(
            update(AIJob)
            .where(
                AIJob.status == "pending",
                AIJob.priority == 0,
                AIJob.created_at < live_cutoff,
            )
            .values(priority=10)
        )
        db.commit()
        return len(recovered_jobs)


def _claim_next_job(
    factory: sessionmaker[Session], worker_id: str
) -> dict[str, Any] | None:
    now = utcnow()
    expired_lease = now - timedelta(seconds=JOB_LEASE_SECONDS)
    with _claim_lock, factory() as db:
        job = db.scalar(
            select(AIJob)
            .where(
                or_(
                    and_(
                        AIJob.status == "pending",
                        AIJob.available_at <= now,
                    ),
                    and_(
                        AIJob.status == "running",
                        AIJob.claimed_at <= expired_lease,
                    ),
                )
            )
            .order_by(AIJob.priority, AIJob.created_at, AIJob.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return None
        job.status = "running"
        job.attempts += 1
        job.claimed_by = worker_id
        job.claimed_at = utcnow()
        snapshot = {
            "id": job.id,
            "kind": job.kind,
            "priority": job.priority,
            "matchId": job.match_id,
            "cycle": job.cycle,
            "innings": job.innings,
            "seq": job.seq,
            "attempts": job.attempts,
        }
        db.commit()
        return snapshot


def _read_ball_for_job(
    factory: sessionmaker[Session], job: dict[str, Any]
) -> dict[str, Any] | None:
    with factory() as db:
        ball = db.scalar(
            select(Ball).where(
                Ball.match_id == job["matchId"],
                Ball.cycle == job["cycle"],
                Ball.innings == job["innings"],
                Ball.seq == job["seq"],
            )
        )
        return serialize_ball(ball) if ball is not None else None


def _finish_job(
    factory: sessionmaker[Session],
    job_id: int,
    worker_id: str,
    error: str | None = None,
    attempts: int = 0,
) -> None:
    with factory() as db:
        job = db.get(AIJob, job_id)
        if job is None or job.status != "running" or job.claimed_by != worker_id:
            return
        job.claimed_by = None
        job.claimed_at = None
        job.last_error = error[:500] if error else None
        if error is None:
            job.status = "completed"
        elif attempts >= MAX_JOB_ATTEMPTS:
            job.status = "failed"
        else:
            job.status = "pending"
            job.available_at = utcnow() + timedelta(
                seconds=min(30, 2 ** max(0, attempts - 1))
            )
        db.commit()


def release_worker_jobs(factory: sessionmaker[Session], worker_id: str) -> None:
    with factory() as db:
        db.execute(
            update(AIJob)
            .where(
                AIJob.status == "running",
                AIJob.claimed_by == worker_id,
            )
            .values(
                status="pending",
                available_at=utcnow(),
                claimed_by=None,
                claimed_at=None,
            )
        )
        db.commit()


async def ai_worker(
    factory: sessionmaker[Session], worker_id: str
) -> None:
    while True:
        job = await asyncio.to_thread(_claim_next_job, factory, worker_id)
        if job is None:
            await asyncio.sleep(0.15)
            continue
        try:
            if job["kind"] == "commentary":
                ball = await asyncio.to_thread(_read_ball_for_job, factory, job)
                if ball is not None:
                    await create_commentary(
                        factory,
                        ball,
                        allow_gemini=job["priority"] == 0,
                        background=True,
                    )
            elif job["kind"] == "summary":
                await create_innings_summary(
                    factory,
                    job["matchId"],
                    job["cycle"],
                    job["innings"],
                    allow_gemini=job["priority"] == 0,
                    background=True,
                )
            else:
                raise ValueError(f"Unknown AI job kind: {job['kind']}")
            await asyncio.to_thread(
                _finish_job, factory, job["id"], worker_id
            )
        except Exception as error:
            logger.exception(
                "AI job %s failed on attempt %s",
                job["id"],
                job["attempts"],
            )
            try:
                await asyncio.to_thread(
                    _finish_job,
                    factory,
                    job["id"],
                    worker_id,
                    str(error),
                    job["attempts"],
                )
            except Exception:
                logger.exception("Could not reschedule AI job %s", job["id"])


async def commentary_backfill_worker(
    factory: sessionmaker[Session],
) -> None:
    while True:
        try:
            created = await asyncio.to_thread(
                backfill_commentary_jobs, factory, BACKFILL_BATCH_SIZE
            )
        except Exception:
            logger.exception("Could not backfill historical commentary jobs")
        else:
            if created < BACKFILL_BATCH_SIZE:
                return
        await asyncio.sleep(BACKFILL_INTERVAL_SECONDS)
