import asyncio
import json
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, UploadFile
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent_runs import queue, rollout, telemetry
from agent_runs.db import Action, ActionStatus, Database, Event, File, Run, RunStatus, Session
from agent_runs.settings import ApiSettings

EVENT_POLL_SECONDS = 0.3


def _without_nul(text: str) -> str:
    if "\x00" in text:
        raise ValueError("PostgreSQL cannot store NUL characters")
    return text


class SessionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID


class FileOut(BaseModel):
    name: str


class RunIn(BaseModel):
    input: Annotated[str, AfterValidator(_without_nul)] = Field(min_length=1, max_length=20_000)


class RunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    session_id: UUID
    status: RunStatus
    version: str | None
    output: str | None
    error: str | None


class ActionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    run_id: UUID
    tool: str
    arguments: dict[str, Any]
    request: str = Field(description="What the user asked for in this run")
    read_before: list[dict[str, Any]] | None = Field(
        description="Tool calls whose results the agent had seen. If the request does not ask for "
        "this action, the idea came from one of them."
    )
    status: ActionStatus
    previous_actions: list[dict[str, Any]] | None = Field(
        default=None,
        description="Earlier calls in this session plus one entry per matching action for the "
        "same tool and arguments in this owner's other sessions (other_session=true). "
        "Refreshed while waiting, "
        "then recorded at decision time. Approved means awaiting execution. Started means "
        "the outcome is unknown. Finished means the tool returned, possibly with an error.",
    )


class Decision(BaseModel):
    approved: bool
    previous_actions: list[dict[str, Any]] = Field(
        default_factory=list, description="History shown to the reviewer. Ignored on decline."
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = ApiSettings()
    engine = create_async_engine(settings.database_url)
    app.state.settings = settings
    app.state.db = async_sessionmaker(engine, expire_on_commit=False)
    yield
    await engine.dispose()


app = FastAPI(title="agent-runs", lifespan=lifespan)
telemetry.configure("agent-runs-api")
FastAPIInstrumentor.instrument_app(app, excluded_urls="/health", exclude_spans=["receive", "send"])


def get_settings(request: Request) -> ApiSettings:
    return request.app.state.settings


def get_db(request: Request) -> Database:
    return request.app.state.db


def get_owner(
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(HTTPBearer())],
    settings: Annotated[ApiSettings, Depends(get_settings)],
) -> str:
    given = credentials.credentials.encode()
    for key, owner in settings.api_keys.items():
        if secrets.compare_digest(given, key.encode()):
            return owner
    raise HTTPException(401, "Invalid API key")


Db = Annotated[Database, Depends(get_db)]
Owner = Annotated[str, Depends(get_owner)]


async def owned_session(tx: AsyncSession, session_id: UUID, owner: str) -> Session:
    session = await tx.get(Session, session_id)
    if session is None or session.owner != owner:
        raise HTTPException(404, "Session not found")
    return session


async def owned_run(tx: AsyncSession, run_id: UUID, owner: str) -> Run:
    run = await tx.scalar(select(Run).join(Session).where(Run.id == run_id, Session.owner == owner))
    if run is None:
        raise HTTPException(404, "Run not found")
    return run


@app.get("/health")
async def health(db: Db) -> dict[str, str]:
    async with db() as tx:
        await tx.execute(text("SELECT 1"))
    return {"status": "ok"}


@app.post("/v1/sessions", status_code=201, response_model=SessionOut)
async def create_session(db: Db, owner: Owner) -> Session:
    async with db.begin() as tx:
        session = Session(owner=owner)
        tx.add(session)
    return session


@app.post("/v1/sessions/{session_id}/files", status_code=201)
async def upload_file(
    session_id: UUID,
    file: UploadFile,
    db: Db,
    owner: Owner,
    settings: Annotated[ApiSettings, Depends(get_settings)],
) -> FileOut:
    """Attach a UTF-8 text file. Uploading the same name again replaces the content."""
    raw = await file.read(settings.max_file_bytes + 1)
    if len(raw) > settings.max_file_bytes:
        raise HTTPException(413, "File is too large")
    try:
        content = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(415, "Only UTF-8 text files are supported") from None
    if "\x00" in content:
        raise HTTPException(415, "Only UTF-8 text files are supported")
    if not file.filename or "\x00" in file.filename:
        raise HTTPException(422, "File name is missing or invalid")
    async with db.begin() as tx:
        await owned_session(tx, session_id, owner)
        await tx.execute(
            insert(File)
            .values(session_id=session_id, name=file.filename, content=content)
            .on_conflict_do_update(
                index_elements=[File.session_id, File.name], set_={"content": content}
            )
        )
    return FileOut(name=file.filename)


@app.post("/v1/sessions/{session_id}/runs", status_code=202, response_model=RunOut)
async def create_run(
    session_id: UUID,
    body: RunIn,
    response: Response,
    db: Db,
    owner: Owner,
    idempotency_key: Annotated[str, Header(min_length=1, max_length=200)],
) -> Run:
    """Queue a run. Retrying with the same Idempotency-Key returns the original run."""
    try:
        async with db.begin() as tx:
            await owned_session(tx, session_id, owner)
            version, rollout_id = await rollout.choose_version(tx)
            run = Run(
                session_id=session_id,
                version=version,
                rollout_id=rollout_id,
                idempotency_key=idempotency_key,
                input=body.input,
                traceparent=telemetry.current_traceparent(),
            )
            tx.add(run)
    except IntegrityError:
        async with db() as tx:
            existing = await tx.scalar(
                select(Run).where(
                    Run.session_id == session_id, Run.idempotency_key == idempotency_key
                )
            )
        if existing is None:
            raise HTTPException(409, "This session already has an active run") from None
        if existing.input != body.input:
            raise HTTPException(422, "Idempotency-Key was used with another input") from None
        response.status_code = 200
        return existing
    return run


@app.get("/v1/runs/{run_id}", response_model=RunOut)
async def get_run(run_id: UUID, db: Db, owner: Owner) -> Run:
    async with db() as tx:
        return await owned_run(tx, run_id, owner)


@app.post("/v1/runs/{run_id}/cancel", response_model=RunOut)
async def cancel_run(run_id: UUID, db: Db, owner: Owner) -> Run:
    async with db.begin() as tx:
        await owned_run(tx, run_id, owner)
        return await queue.cancel(tx, run_id)


async def _approvals(tx: AsyncSession, run_id: UUID) -> dict[str, list[dict[str, Any]]]:
    events = await tx.scalars(
        select(Event.data)
        .where(Event.run_id == run_id, Event.type.in_(["approval_needed", "approved", "declined"]))
        .order_by(Event.id)
    )
    return {e["action_id"]: e["previous_actions"] for e in events if "previous_actions" in e}


@app.get("/v1/runs/{run_id}/actions")
async def list_actions(run_id: UUID, db: Db, owner: Owner) -> list[ActionOut]:
    """Every call that needed an approval, with the decision."""
    async with db() as tx:
        run = await owned_run(tx, run_id, owner)
        actions = await tx.scalars(
            select(Action).where(Action.run_id == run_id).order_by(Action.step)
        )
        approvals = await _approvals(tx, run_id)
        result = []
        for action in actions:
            item = ActionOut.model_validate(action)
            if run.status == RunStatus.WAITING and action.status == ActionStatus.WAITING:
                item.previous_actions = await queue.approval_history(tx, run.session_id, action)
            else:
                item.previous_actions = approvals.get(str(item.id))
            result.append(item)
        return result


@app.post("/v1/actions/{action_id}/decision")
async def decide_action(action_id: UUID, body: Decision, db: Db, owner: Owner) -> ActionOut:
    async with db.begin() as tx:
        action = await tx.scalar(
            select(Action)
            .join(Run)
            .join(Session)
            .where(Action.id == action_id, Session.owner == owner)
        )
        if action is None:
            raise HTTPException(404, "Action not found")
        try:
            await queue.decide(tx, action, body.approved, body.previous_actions)
        except queue.StaleReview as exc:
            raise HTTPException(409, {"previous_actions": exc.previous_actions}) from None
        except queue.NotWaiting:
            raise HTTPException(409, "This action is not waiting for a decision") from None
        result = ActionOut.model_validate(action)
        result.previous_actions = (await _approvals(tx, action.run_id)).get(str(action.id))
        return result


@app.get("/v1/runs/{run_id}/events")
async def stream_events(
    run_id: UUID,
    db: Db,
    owner: Owner,
    last_event_id: Annotated[int, Header(ge=0, le=2**63 - 1)] = 0,
) -> StreamingResponse:
    """Server-sent events. A client that reconnects with Last-Event-ID misses nothing."""
    async with db() as tx:
        await owned_run(tx, run_id, owner)
    return StreamingResponse(_events(db, run_id, last_event_id), media_type="text/event-stream")


async def _events(db: Database, run_id: UUID, last_id: int) -> AsyncIterator[str]:
    while True:
        async with db() as tx:
            # Read the status first: the final event commits together with the final status.
            status = await tx.scalar(select(Run.status).where(Run.id == run_id))
            events = await tx.scalars(
                select(Event).where(Event.run_id == run_id, Event.id > last_id).order_by(Event.id)
            )
            batch = list(events)
        for event in batch:
            last_id = event.id
            yield f"id: {event.id}\nevent: {event.type}\ndata: {json.dumps(event.data)}\n\n"
        if not RunStatus(status).is_active:
            return
        await asyncio.sleep(EVENT_POLL_SECONDS)
