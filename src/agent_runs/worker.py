import asyncio
import logging
from functools import partial

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agent_runs.agent import AgentError, Model, OpenAIModel, SessionFiles, run_agent
from agent_runs.db import Database, Message
from agent_runs.queue import Claim, LeaseLost, RunQueue
from agent_runs.settings import WorkerSettings

logger = logging.getLogger(__name__)


class Worker:
    def __init__(self, db: Database, queue: RunQueue, model: Model, lease_seconds: float) -> None:
        self._db = db
        self._queue = queue
        self._model = model
        self._heartbeat_seconds = lease_seconds / 3

    async def run_once(self) -> bool:
        """Process one run. Return False when the queue is empty."""
        claim = await self._queue.claim()
        if claim is None:
            return False
        try:
            async with asyncio.TaskGroup() as group:
                # A lost lease raises in the heartbeat, which cancels the model call.
                heartbeat = group.create_task(self._heartbeat(claim))
                await self._execute(claim)
                heartbeat.cancel()
        except* LeaseLost:
            logger.info("Run %s was cancelled or taken over", claim.run_id)
        return True

    async def _execute(self, claim: Claim) -> None:
        try:
            async with self._db() as tx:
                history = await tx.scalars(
                    select(Message.body)
                    .where(Message.session_id == claim.session_id)
                    .order_by(Message.id)
                )
            output, messages = await run_agent(
                self._model,
                SessionFiles(self._db, claim.session_id),
                list(history),
                claim.input,
                partial(self._queue.record, claim),
            )
        except LeaseLost:
            raise
        except AgentError as error:
            await self._queue.fail(claim, str(error))
        except Exception:
            logger.exception("Run %s failed", claim.run_id)
            await self._queue.fail(claim, "Internal error")
        else:
            await self._queue.succeed(claim, output, messages)

    async def _heartbeat(self, claim: Claim) -> None:
        while True:
            await asyncio.sleep(self._heartbeat_seconds)
            await self._queue.renew(claim)


async def serve(settings: WorkerSettings) -> None:
    engine = create_async_engine(settings.database_url)
    db = async_sessionmaker(engine, expire_on_commit=False)
    queue = RunQueue(db, lease_seconds=settings.lease_seconds, max_attempts=settings.max_attempts)
    model = OpenAIModel(settings.openai_api_key, settings.openai_model)
    worker = Worker(db, queue, model, settings.lease_seconds)
    try:
        while True:
            if not await worker.run_once():
                await asyncio.sleep(settings.poll_seconds)
    finally:
        await engine.dispose()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(serve(WorkerSettings()))
