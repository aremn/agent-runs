"""Gives a share of the new runs to a new agent version, and takes it back if its answers are worse.

A run keeps the version it was created with. Rolling back only changes what the next runs get.
"""

import random
from collections import Counter
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runs.db import Rollout, RolloutStatus, Run, RunStatus, Verdict, Version
from agent_runs.evidence import ENOUGH, evidence


class RolloutError(Exception):
    """The operator asked for something that is not possible now."""


@dataclass(frozen=True)
class Progress:
    rollout: Rollout
    evidence: float
    # (is the new version, passed) -> number of runs
    verdicts: Counter[tuple[bool, bool]]


async def choose_version(tx: AsyncSession) -> tuple[str | None, int | None]:
    """The version for a new run, and the rollout that made the choice."""
    rollout = await latest(tx)
    if rollout is None:
        return None, None
    if rollout.status != RolloutStatus.RUNNING:
        return rollout.current, None
    is_new = random.random() < rollout.share
    return rollout.candidate if is_new else rollout.stable, rollout.id


async def start(tx: AsyncSession, version: Version, share: float) -> Rollout:
    if not 0 < share < 1:
        raise RolloutError("The share must be between 0 and 1, for example 0.1")
    before = await latest(tx, lock=True)
    if before is not None and before.status == RolloutStatus.RUNNING:
        raise RolloutError(f"{before.candidate} is still being rolled out")
    if await tx.get(Version, version.name) is not None:
        raise RolloutError(f"Version {version.name} exists. Versions never change, take a new name")
    tx.add(version)
    await tx.flush()
    rollout = Rollout(
        stable=before.current if before else None, candidate=version.name, share=share
    )
    tx.add(rollout)
    await tx.flush()
    return rollout


async def finish(tx: AsyncSession, status: RolloutStatus) -> Rollout:
    """A person promotes the new version or takes it back."""
    rollout = await latest(tx, lock=True)
    if rollout is None or rollout.status != RolloutStatus.RUNNING:
        raise RolloutError("Nothing is being rolled out")
    rollout.status, rollout.ended_at = status, func.now()
    return rollout


async def record(tx: AsyncSession, run: Run, failure: str | None) -> Rollout:
    """Save the verdict on one run, and roll back when there is enough evidence."""
    # The lock puts the verdicts in one order, and only one of them can end the rollout.
    rollout = await tx.get_one(
        Rollout, run.rollout_id, with_for_update=True, populate_existing=True
    )
    tx.add(Verdict(run_id=run.id, passed=failure is None, failure=failure))
    await tx.flush()
    if rollout.status == RolloutStatus.RUNNING and (await _capital(tx, rollout)) >= ENOUGH:
        rollout.status, rollout.ended_at = RolloutStatus.ROLLED_BACK, func.now()
    return rollout


async def not_graded(tx: AsyncSession, rollout_id: int) -> list[UUID]:
    """Finished runs of this rollout without a verdict. Cancelled ones have no answer."""
    ids = await tx.scalars(
        select(Run.id)
        .join(Rollout, Run.rollout_id == Rollout.id)
        .outerjoin(Verdict, Verdict.run_id == Run.id)
        .where(
            Run.rollout_id == rollout_id,
            Rollout.status == RolloutStatus.RUNNING,
            Run.status.in_((RunStatus.SUCCEEDED, RunStatus.FAILED)),
            Verdict.id.is_(None),
        )
        .order_by(Run.created_at)
    )
    return list(ids)


async def progress(tx: AsyncSession, rollout_id: int | None = None) -> Progress:
    rollout = await latest(tx) if rollout_id is None else await tx.get_one(Rollout, rollout_id)
    if rollout is None:
        raise RolloutError("Nothing has been rolled out yet")
    return Progress(rollout, await _capital(tx, rollout), Counter(await _verdicts(tx, rollout)))


async def latest(tx: AsyncSession, *, lock: bool = False) -> Rollout | None:
    query = select(Rollout).order_by(Rollout.id.desc()).limit(1)
    return await tx.scalar(query.with_for_update() if lock else query)


async def _capital(tx: AsyncSession, rollout: Rollout) -> float:
    return evidence(await _verdicts(tx, rollout), rollout.share)


async def _verdicts(tx: AsyncSession, rollout: Rollout) -> list[tuple[bool, bool]]:
    rows = await tx.execute(
        select(Run.version, Verdict.passed)
        .join(Verdict, Verdict.run_id == Run.id)
        .where(Run.rollout_id == rollout.id)
        .order_by(Verdict.id)
    )
    return [(version == rollout.candidate, passed) for version, passed in rows]
