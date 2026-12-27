import asyncio
import logging
import signal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agent_runs import telemetry
from agent_runs.agent import Model, OpenAIModel, run_agent
from agent_runs.db import Database, Message
from agent_runs.queue import Claim, LeaseLost, RunQueue
from agent_runs.settings import McpServer, WorkerSettings
from agent_runs.tools import AgentError, Tools

logger = logging.getLogger(__name__)


class Worker:
    def __init__(
        self,
        db: Database,
        queue: RunQueue,
        model: Model,
        lease_seconds: float,
        servers: dict[str, McpServer] | None = None,
        heartbeat_file: Path | None = None,
    ) -> None:
        self._db = db
        self._queue = queue
        self._model = model
        self._servers = servers or {}
        self._heartbeat_seconds = lease_seconds / 3
        self._heartbeat_file = heartbeat_file

    def _mark_progress(self) -> None:
        if self._heartbeat_file is not None:
            self._heartbeat_file.touch()

    async def run_once(self) -> bool:
        """Process one run. Return False when the queue is empty."""
        claim = await self._queue.claim()
        self._mark_progress()
        if claim is None:
            return False
        try:
            async with asyncio.TaskGroup() as group:
                # A lost lease raises in the heartbeat, which cancels the model call.
                heartbeat = group.create_task(self._heartbeat(claim))
                context = telemetry.continue_trace(claim.traceparent)
                with telemetry.span("agent run", context) as span:
                    span.set_attribute("agent_runs.run_id", str(claim.run_id))
                    span.set_attribute("agent_runs.attempt", claim.attempt)
                    if claim.version is not None:
                        span.set_attribute("agent_runs.version", claim.version.name)
                    await self._execute(claim)
                heartbeat.cancel()
        except* LeaseLost:
            logger.info("Run %s no longer belongs to this worker", claim.run_id)
        return True

    async def _execute(self, claim: Claim) -> None:
        try:
            async with self._db() as tx:
                history = await tx.scalars(
                    select(Message.body)
                    .where(Message.session_id == claim.session_id)
                    .order_by(Message.id)
                )
            async with Tools(self._db, claim.session_id, self._servers) as tools:
                output, messages = await run_agent(
                    self._model, tools, self._queue, claim, list(history)
                )
            await self._queue.succeed(claim, output, messages)
        except LeaseLost:
            raise
        except AgentError as error:
            await self._queue.fail(claim, str(error))
        except Exception as error:
            lost = isinstance(error, DBAPIError) and error.connection_invalidated
            if lost or isinstance(error, ConnectionError):  # asyncpg does not wrap a refused one
                raise  # the lease ends and the run goes on from its last saved step
            logger.exception("Run %s failed", claim.run_id)
            await self._queue.fail(claim, "Internal error")

    async def _heartbeat(self, claim: Claim) -> None:
        while True:
            await asyncio.sleep(self._heartbeat_seconds)
            await self._queue.renew(claim)
            self._mark_progress()


async def run_until_sigterm(worker: Worker, poll_seconds: float) -> None:
    """On SIGTERM finish the current run and take no other."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    signal.signal(signal.SIGTERM, lambda *_: loop.call_soon_threadsafe(stop.set))
    while not stop.is_set():
        if not await worker.run_once():
            await asyncio.sleep(poll_seconds)


async def serve(settings: WorkerSettings) -> None:
    engine = create_async_engine(settings.database_url)
    db = async_sessionmaker(engine, expire_on_commit=False)
    queue = RunQueue(db, lease_seconds=settings.lease_seconds, max_attempts=settings.max_attempts)
    model = OpenAIModel(
        settings.openai_api_key, settings.openai_model, base_url=settings.openai_base_url
    )
    worker = Worker(
        db,
        queue,
        model,
        settings.lease_seconds,
        settings.mcp_servers,
        settings.worker_heartbeat_file,
    )
    try:
        await run_until_sigterm(worker, settings.poll_seconds)
    finally:
        await engine.dispose()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    telemetry.configure("agent-runs-worker")
    asyncio.run(serve(WorkerSettings()))
