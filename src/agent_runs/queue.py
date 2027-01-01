"""A run queue in PostgreSQL.

A worker owns a run while its lease is valid. If the worker dies, the lease expires and
another worker claims the run with a higher attempt number. Every write checks that number
under a row lock, so a worker that was only slow cannot overwrite the new owner's result.

A tool call that may change something is an action. The run waits, without a worker, until a
person decides. An approved action is marked as started before the call and is never started
twice: if its worker dies, nobody can know whether the call went through.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Select, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runs.db import (
    Action,
    ActionStatus,
    Database,
    Event,
    Message,
    Run,
    RunStatus,
    Session,
    Version,
)


class LeaseLost(Exception):
    """This worker no longer owns the run: it was cancelled, taken over or put aside."""


class ApprovalNeeded(LeaseLost):
    """The run was put aside until a person decides."""


class StaleReview(Exception):
    def __init__(self, previous_actions: list[dict[str, Any]]) -> None:
        self.previous_actions = previous_actions


class NotWaiting(Exception):
    """The action was already decided, or its run was cancelled."""


@dataclass(frozen=True)
class Claim:
    run_id: UUID
    session_id: UUID
    attempt: int
    input: str
    messages: list[dict[str, Any]]
    traceparent: str | None
    version: Version | None
    previous_actions: list[dict[str, Any]]


async def _previous_actions(
    tx: AsyncSession, session_id: UUID, *, exclude_run: UUID | None = None
) -> list[dict[str, Any]]:
    query = (
        select(Action.tool, Action.arguments, Action.status)
        .join(Run)
        .where(
            Run.session_id == session_id,
            Action.status.in_([ActionStatus.STARTED, ActionStatus.FINISHED]),
        )
        .order_by(Action.created_at, Action.step)
    )
    if exclude_run is not None:
        query = query.where(Action.run_id != exclude_run)
    return [dict(row) for row in (await tx.execute(query)).mappings()]


async def approval_history(
    tx: AsyncSession, session_id: UUID, action: Action
) -> list[dict[str, Any]]:
    previous = await _previous_actions(tx, session_id)
    owner = select(Session.owner).where(Session.id == session_id).scalar_subquery()
    matches = await tx.execute(
        select(Action.id, Action.status)
        .join(Run)
        .join(Session)
        .where(
            Session.owner == owner,
            Session.id != session_id,
            Action.tool == action.tool,
            Action.arguments == action.arguments,
            or_(
                Action.status.in_([ActionStatus.STARTED, ActionStatus.FINISHED]),
                and_(
                    Action.status == ActionStatus.APPROVED,
                    Run.status.in_([RunStatus.QUEUED, RunStatus.RUNNING]),
                ),
            ),
        )
        .order_by(Action.created_at, Action.id)
    )
    for action_id, status in matches:
        previous.append(
            dict(
                action_id=str(action_id),
                tool=action.tool,
                arguments=action.arguments,
                status=status,
                other_session=True,
            )
        )
    return previous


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
                if run.status == RunStatus.RUNNING:
                    run.crashes += 1
                if run.crashes >= self._max_attempts:
                    _finish(tx, run, RunStatus.FAILED, error="Worker stopped on every attempt")
                    continue
                run.status = RunStatus.RUNNING
                run.attempt += 1
                run.lease_until = func.now() + self._lease
                tx.add(Event(run_id=run.id, type="started", data={"attempt": run.attempt}))
                return Claim(
                    run.id,
                    run.session_id,
                    run.attempt,
                    run.input,
                    list(run.messages),
                    run.traceparent,
                    await tx.get_one(Version, run.version) if run.version is not None else None,
                    await _previous_actions(tx, run.session_id, exclude_run=run.id),
                )

    async def renew(self, claim: Claim) -> None:
        async with self._db.begin() as tx:
            run = await _owned(tx, claim)
            run.lease_until = func.now() + self._lease

    async def save(
        self,
        claim: Claim,
        messages: list[dict[str, Any]],
        calls: Sequence[dict[str, str]] = (),
        *,
        finished_step: int | None = None,
    ) -> None:
        """Save the conversation so far, and announce the tool calls the model asked for."""
        async with self._db.begin() as tx:
            run = await _owned(tx, claim)
            run.messages = list(messages)
            # A replacement worker must see the reply as soon as the action says finished.
            if finished_step is not None:
                action = (await tx.scalars(_action(claim, finished_step))).one()
                action.status = ActionStatus.FINISHED
            for call in calls:
                data = {"name": call["name"], "arguments": call["arguments"]}
                tx.add(Event(run_id=run.id, type="tool_call", data=data))

    async def start_action(
        self,
        claim: Claim,
        step: int,
        tool: str,
        arguments: dict[str, Any],
        read_before: list[dict[str, Any]],
    ) -> ActionStatus:
        """Return the status before this call. Only APPROVED allows the caller to execute it."""
        async with self._db.begin() as tx:
            run = await _owned(tx, claim)
            action = await tx.scalar(_action(claim, step))
            if action is not None:
                status = ActionStatus(action.status)
                if status == ActionStatus.APPROVED:
                    action.status = ActionStatus.STARTED
                    # A lease that is about to end, or has ended, would let another worker in
                    # during the call.
                    run.lease_until = func.now() + self._lease
                return status
            action = Action(
                id=uuid4(),
                run_id=run.id,
                step=step,
                tool=tool,
                arguments=arguments,
                read_before=read_before,
            )
            tx.add(action)
            run.status, run.lease_until = RunStatus.WAITING, None
            data = {
                "action_id": str(action.id),
                "request": run.input,
                "tool": tool,
                "arguments": arguments,
                "read_before": read_before,
                "previous_actions": await approval_history(tx, run.session_id, action),
            }
            tx.add(Event(run_id=run.id, type="approval_needed", data=data))
        raise ApprovalNeeded

    async def was_started(self, claim: Claim, step: int) -> bool:
        async with self._db() as tx:
            action = await tx.scalar(_action(claim, step))
        return action is not None and action.status in (ActionStatus.STARTED, ActionStatus.FINISHED)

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


async def decide(
    tx: AsyncSession, action: Action, approved: bool, previous_actions: list[dict[str, Any]]
) -> None:
    """Record a person's decision and put the run back in the queue."""
    run = await tx.get_one(Run, action.run_id, with_for_update=True, populate_existing=True)
    await tx.refresh(action)
    if run.status != RunStatus.WAITING or action.status != ActionStatus.WAITING:
        raise NotWaiting
    if approved:
        # Use PostgreSQL's JSONB equality semantics. Read history in a separate statement
        # after the lock so it sees the preceding reviewer's commit at READ COMMITTED.
        await tx.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtext(Session.owner + Action.tool), func.jsonb_hash(Action.arguments)
                )
            )
            .select_from(Action)
            .join(Run)
            .join(Session)
            .where(Action.id == action.id)
        )
    history = await approval_history(tx, run.session_id, action)
    if approved and history != previous_actions:
        raise StaleReview(history)
    action.status = ActionStatus.APPROVED if approved else ActionStatus.DECLINED
    action.decided_at = func.now()
    run.status = RunStatus.QUEUED
    data = {
        "action_id": str(action.id),
        "previous_actions": history,
    }
    tx.add(Event(run_id=run.id, type=action.status, data=data))


def _action(claim: Claim, step: int) -> Select[tuple[Action]]:
    return select(Action).where(Action.run_id == claim.run_id, Action.step == step)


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
