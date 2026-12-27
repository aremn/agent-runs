from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

Database = async_sessionmaker[AsyncSession]


class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING = "waiting"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_active(self) -> bool:
        return self in (RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.WAITING)


class ActionStatus(StrEnum):
    WAITING = "waiting"
    APPROVED = "approved"
    DECLINED = "declined"
    STARTED = "started"
    FINISHED = "finished"


class RolloutStatus(StrEnum):
    RUNNING = "running"
    PROMOTED = "promoted"
    ROLLED_BACK = "rolled_back"


class Base(DeclarativeBase):
    type_annotation_map = {
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
        list[dict[str, Any]]: JSONB,
    }


class Session(Base):
    __tablename__ = "sessions"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    owner: Mapped[str] = mapped_column(index=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Message(Base):
    """One entry of the conversation, stored in the shape the model API expects."""

    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    session_id: Mapped[UUID] = mapped_column(ForeignKey("sessions.id"), index=True)
    body: Mapped[dict[str, Any]]


class File(Base):
    __tablename__ = "files"
    __table_args__ = (UniqueConstraint("session_id", "name"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    session_id: Mapped[UUID] = mapped_column(ForeignKey("sessions.id"))
    name: Mapped[str]
    content: Mapped[str]


class Version(Base):
    __tablename__ = "versions"

    name: Mapped[str] = mapped_column(primary_key=True)
    model: Mapped[str]
    instructions: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Rollout(Base):
    """A new version that gets a share of the new runs. The last row decides what they get."""

    __tablename__ = "rollouts"
    __table_args__ = (
        Index(
            "uq_rollouts_running",
            "status",
            unique=True,
            postgresql_where=text("status = 'running'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # None is the worker's own model and prompt.
    stable: Mapped[str | None] = mapped_column(ForeignKey("versions.name"))
    candidate: Mapped[str] = mapped_column(ForeignKey("versions.name"))
    share: Mapped[float]
    status: Mapped[str] = mapped_column(default=RolloutStatus.RUNNING)
    started_at: Mapped[datetime] = mapped_column(server_default=func.now())
    ended_at: Mapped[datetime | None]

    @property
    def current(self) -> str | None:
        """The version everyone gets when the rollout is over."""
        return self.candidate if self.status == RolloutStatus.PROMOTED else self.stable


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (
        UniqueConstraint("session_id", "idempotency_key", name="uq_runs_idempotency_key"),
        Index(
            "uq_runs_active_session",
            "session_id",
            unique=True,
            postgresql_where=text("status IN ('queued', 'running', 'waiting')"),
        ),
        Index("ix_runs_queue", "status", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    session_id: Mapped[UUID] = mapped_column(ForeignKey("sessions.id"))
    idempotency_key: Mapped[str]
    version: Mapped[str | None] = mapped_column(ForeignKey("versions.name"))
    # Set if the version was drawn at random, so that the run can count as evidence.
    rollout_id: Mapped[int | None] = mapped_column(ForeignKey("rollouts.id"), index=True)
    status: Mapped[str] = mapped_column(default=RunStatus.QUEUED)
    input: Mapped[str]
    output: Mapped[str | None]
    error: Mapped[str | None]
    # The conversation so far. It moves to the session when the run succeeds.
    messages: Mapped[list[dict[str, Any]]] = mapped_column(default=list)
    traceparent: Mapped[str | None]
    # The attempt number doubles as a fencing token: see queue.py.
    attempt: Mapped[int] = mapped_column(default=0)
    crashes: Mapped[int] = mapped_column(default=0)
    lease_until: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Verdict(Base):
    """Whether the answer of a run was good. The ids keep the order in which they were given."""

    __tablename__ = "verdicts"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("runs.id"), unique=True)
    passed: Mapped[bool]
    failure: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Action(Base):
    """A tool call that may change something, and what a person decided about it."""

    __tablename__ = "actions"
    __table_args__ = (UniqueConstraint("run_id", "step"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("runs.id"))
    step: Mapped[int]  # position of the call's result in Run.messages
    tool: Mapped[str]
    arguments: Mapped[dict[str, Any]]
    # Every tool call whose result the model had seen. Any of them can hold planted instructions.
    read_before: Mapped[list[dict[str, Any]] | None]
    status: Mapped[str] = mapped_column(default=ActionStatus.WAITING)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    decided_at: Mapped[datetime | None]

    run: Mapped[Run] = relationship(lazy="joined")

    @property
    def request(self) -> str:
        return self.run.input


class Event(Base):
    __tablename__ = "events"
    __table_args__ = (Index("ix_events_run", "run_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("runs.id"))
    type: Mapped[str]
    data: Mapped[dict[str, Any]]
