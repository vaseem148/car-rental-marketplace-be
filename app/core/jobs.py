"""Background jobs on a Postgres table: no Redis, no extra infrastructure.

- Workers claim jobs with `SELECT ... FOR UPDATE SKIP LOCKED`, so several workers (or several
  API instances) poll one table without ever processing a job twice.
- Jobs are enqueued inside the caller's transaction (a transactional outbox): a hold-expiry job
  exists if and only if the booking that needs it was committed.
- Failures are retried with exponential backoff and parked as `dead` after `max_attempts`.
- A scheduler enqueues periodic jobs with time-bucketed dedupe keys, so two instances never
  schedule the same run twice, and re-queues jobs whose worker died mid-run.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Identity,
    Index,
    SmallInteger,
    String,
    Text,
    and_,
    delete,
    func,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import Settings
from app.core.db import Base, Database
from app.core.metrics import JOBS_PROCESSED
from app.core.timeutil import utcnow

log = structlog.get_logger(__name__)

LEASE = timedelta(minutes=10)
MAX_BACKOFF_SECONDS = 3600


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint("status IN ('queued', 'running', 'succeeded', 'dead')", name="status"),
        Index("ix_jobs_status_run_at", "status", "run_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    kind: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    status: Mapped[str] = mapped_column(String(10), server_default="queued")
    run_at: Mapped[datetime] = mapped_column(server_default=func.now())
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default="0")
    max_attempts: Mapped[int] = mapped_column(SmallInteger, server_default="5")
    last_error: Mapped[str | None] = mapped_column(Text)
    locked_at: Mapped[datetime | None]
    locked_by: Mapped[str | None] = mapped_column(String(80))
    dedupe_key: Mapped[str | None] = mapped_column(String(120), unique=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    finished_at: Mapped[datetime | None]


@dataclass(frozen=True)
class JobContext:
    session: AsyncSession
    settings: Settings
    now: datetime


JobHandler = Callable[[JobContext, dict[str, Any]], Awaitable[None]]


@dataclass(frozen=True)
class PeriodicTask:
    kind: str
    every_seconds: int


_HANDLERS: dict[str, JobHandler] = {}
_PERIODIC: dict[str, PeriodicTask] = {}


def job_handler(
    kind: str, *, every_seconds: int | None = None
) -> Callable[[JobHandler], JobHandler]:
    """Registers a handler; with `every_seconds` the scheduler also runs it periodically."""

    def register(handler: JobHandler) -> JobHandler:
        _HANDLERS[kind] = handler
        if every_seconds:
            _PERIODIC[kind] = PeriodicTask(kind, every_seconds)
        return handler

    return register


def registered_kinds() -> list[str]:
    return sorted(_HANDLERS)


async def enqueue(
    session: AsyncSession,
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    run_at: datetime | None = None,
    dedupe_key: str | None = None,
    max_attempts: int = 5,
) -> None:
    """Adds a job in the caller's transaction. Duplicate `dedupe_key`s are ignored."""
    stmt = insert(Job).values(
        kind=kind,
        payload=payload or {},
        run_at=run_at or utcnow(),
        dedupe_key=dedupe_key,
        max_attempts=max_attempts,
    )
    if dedupe_key:
        stmt = stmt.on_conflict_do_nothing(index_elements=[Job.dedupe_key])
    await session.execute(stmt)


async def claim_next(db: Database, worker_id: str, now: datetime | None = None) -> Job | None:
    async with db.sessionmaker() as session, session.begin():
        job = await session.scalar(
            select(Job)
            .where(Job.status == "queued", Job.run_at <= (now or utcnow()))
            .order_by(Job.run_at, Job.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return None
        job.status = "running"
        job.attempts += 1
        job.locked_at = utcnow()
        job.locked_by = worker_id
    return job


def backoff_seconds(attempt: int) -> int:
    """5 s, 10 s, 20 s, 40 s ... capped at an hour."""
    return min(MAX_BACKOFF_SECONDS, 5 * (1 << min(max(0, attempt - 1), 20)))


async def execute(db: Database, settings: Settings, job: Job, now: datetime | None = None) -> bool:
    handler = _HANDLERS.get(job.kind)
    try:
        if handler is None:
            raise LookupError(f"no handler registered for {job.kind!r}")
        async with db.sessionmaker() as session:
            await handler(JobContext(session, settings, now or utcnow()), dict(job.payload))
            await session.commit()
    except Exception as exc:
        dead = job.attempts >= job.max_attempts
        retry_at = utcnow() + timedelta(seconds=backoff_seconds(job.attempts))
        async with db.sessionmaker() as session:
            await session.execute(
                update(Job)
                .where(Job.id == job.id)
                .values(
                    status="dead" if dead else "queued",
                    last_error=f"{type(exc).__name__}: {exc}"[:2000],
                    locked_at=None,
                    locked_by=None,
                    run_at=job.run_at if dead else retry_at,
                    finished_at=utcnow() if dead else None,
                )
            )
            await session.commit()
        JOBS_PROCESSED.labels(job.kind, "dead" if dead else "retry").inc()
        log.warning(
            "job_failed",
            job_id=job.id,
            kind=job.kind,
            attempt=job.attempts,
            dead=dead,
            error=str(exc)[:200],
        )
        return False

    async with db.sessionmaker() as session:
        await session.execute(
            update(Job)
            .where(Job.id == job.id)
            .values(status="succeeded", finished_at=utcnow(), locked_at=None, last_error=None)
        )
        await session.commit()
    JOBS_PROCESSED.labels(job.kind, "succeeded").inc()
    return True


async def run_pending_jobs(
    db: Database, settings: Settings, *, now: datetime | None = None, limit: int = 1000
) -> int:
    """Processes every due job in the calling task (tests, seeding, scripts)."""
    processed = 0
    while processed < limit:
        job = await claim_next(db, "inline", now)
        if job is None:
            break
        await execute(db, settings, job, now)
        processed += 1
    return processed


async def schedule_periodic(db: Database, now: datetime | None = None) -> None:
    """Enqueues due periodic jobs and re-queues jobs whose lease expired."""
    current = now or utcnow()
    async with db.sessionmaker() as session:
        for task in _PERIODIC.values():
            bucket = int(current.timestamp()) // task.every_seconds
            await enqueue(
                session,
                task.kind,
                run_at=current,
                dedupe_key=f"periodic:{task.kind}:{bucket}",
                max_attempts=3,
            )
        await session.execute(
            update(Job)
            .where(Job.status == "running", Job.locked_at < current - LEASE)
            .values(status="queued", locked_at=None, locked_by=None, last_error="lease expired")
        )
        await session.commit()


@job_handler("purge_jobs", every_seconds=3600)
async def purge_jobs(ctx: JobContext, _: dict[str, Any]) -> None:
    await ctx.session.execute(
        delete(Job).where(
            or_(
                and_(Job.status == "succeeded", Job.finished_at < ctx.now - timedelta(days=7)),
                and_(Job.status == "dead", Job.finished_at < ctx.now - timedelta(days=30)),
            )
        )
    )


class JobRunner:
    """Worker tasks plus the scheduler, started and stopped by the app lifespan."""

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self.worker_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        self._stopping = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    def start(self) -> None:
        for index in range(self.settings.job_workers):
            self._tasks.append(asyncio.create_task(self._worker(f"{self.worker_id}/{index}")))
        self._tasks.append(asyncio.create_task(self._scheduler()))
        log.info("job_runner_started", workers=self.settings.job_workers, kinds=registered_kinds())

    async def stop(self) -> None:
        self._stopping.set()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def _sleep(self, seconds: float) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stopping.wait(), timeout=seconds)

    async def _worker(self, worker_id: str) -> None:
        while not self._stopping.is_set():
            try:
                job = await claim_next(self.db, worker_id)
                if job is None:
                    await self._sleep(self.settings.job_poll_seconds)
                    continue
                await execute(self.db, self.settings, job)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("job_worker_error", worker=worker_id)
                await self._sleep(5)

    async def _scheduler(self) -> None:
        while not self._stopping.is_set():
            try:
                await schedule_periodic(self.db)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("job_scheduler_error")
            await self._sleep(self.settings.scheduler_interval_seconds)
