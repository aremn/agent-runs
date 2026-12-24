"""A run queue in PostgreSQL.

A worker owns a run while its lease is valid. If the worker dies, the lease expires and
another worker claims the run with a higher attempt number. Every write checks that number
under a row lock, so a worker that was only slow cannot overwrite the new owner's result.
"""

from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runs.db import Database, Event, Message, Run, RunStatus


class LeaseLost(Exception):
    """The run was cancelled or claimed by another worker."""


@dataclass(frozen=True)
class Claim:
    run_id: UUID
    session_id: UUID
    attempt: int
    input: str


class RunQueue:
    def __init__(self, db: Database, *, lease_seconds: float, max_attempts: int) -> None:
        self._db = db
        self._lease = timedelta(seconds=lease_seconds)
        self._max_attempts = max_attempts

    async def claim(self) -> Claim | None:
        """Take the oldest run that is waiting or whose worker disappeared."""
        while True:
            async with self._db.begin() as tx:
                run = await tx.scalar(
                    select(Run)
                    .where(
                        or_(
                            Run.status == RunStatus.QUEUED,
                            and_(Run.status == RunStatus.RUNNING, Run.lease_until < func.now()),
                        )
                    )
                    .order_by(Run.created_at)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
                if run is None:
                    return None
                if run.attempt >= self._max_attempts:
                    _finish(tx, run, RunStatus.FAILED, error="Worker stopped on every attempt")
                    continue
                run.status = RunStatus.RUNNING
                run.attempt += 1
                run.lease_until = func.now() + self._lease
                tx.add(Event(run_id=run.id, type="started", data={"attempt": run.attempt}))
                return Claim(run.id, run.session_id, run.attempt, run.input)

    async def renew(self, claim: Claim) -> None:
        async with self._db.begin() as tx:
            run = await _owned(tx, claim)
            run.lease_until = func.now() + self._lease

    async def record(self, claim: Claim, type: str, data: dict[str, Any]) -> None:
        async with self._db.begin() as tx:
            await _owned(tx, claim)
            tx.add(Event(run_id=claim.run_id, type=type, data=data))

    async def succeed(self, claim: Claim, output: str, messages: list[dict[str, Any]]) -> None:
        """Save the answer and the conversation together, or neither."""
        async with self._db.begin() as tx:
            run = await _owned(tx, claim)
            tx.add_all(Message(session_id=claim.session_id, body=body) for body in messages)
            _finish(tx, run, RunStatus.SUCCEEDED, output=output)

    async def fail(self, claim: Claim, error: str) -> None:
        async with self._db.begin() as tx:
            _finish(tx, await _owned(tx, claim), RunStatus.FAILED, error=error)


async def cancel(tx: AsyncSession, run_id: UUID) -> Run:
    run = await tx.get_one(Run, run_id, with_for_update=True, populate_existing=True)
    if RunStatus(run.status).is_active:
        _finish(tx, run, RunStatus.CANCELLED)
    return run


async def _owned(tx: AsyncSession, claim: Claim) -> Run:
    run = await tx.get_one(Run, claim.run_id, with_for_update=True)
    if run.status != RunStatus.RUNNING or run.attempt != claim.attempt:
        raise LeaseLost(claim.run_id)
    return run


def _finish(
    tx: AsyncSession,
    run: Run,
    status: RunStatus,
    *,
    output: str | None = None,
    error: str | None = None,
) -> None:
    run.status, run.output, run.error, run.lease_until = status, output, error, None
    data = {key: value for key, value in (("output", output), ("error", error)) if value}
    tx.add(Event(run_id=run.id, type=status.value, data=data))
