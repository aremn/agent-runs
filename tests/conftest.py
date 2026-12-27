import os
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from agent_runs import telemetry
from agent_runs.api import app
from agent_runs.db import Database
from agent_runs.queue import RunQueue
from agent_runs.settings import ApiSettings


class ScriptedModel:
    """Replies with prepared messages and keeps what it was asked."""

    def __init__(self, *replies: dict[str, Any] | Exception) -> None:
        self.replies = list(replies)
        self.models: list[str | None] = []
        self.requests: list[list[dict[str, Any]]] = []

    async def reply(self, messages, tools, *, model):
        self.models.append(model)
        self.requests.append(messages)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def say(content: str) -> dict[str, Any]:
    return {"role": "assistant", "content": content}


def call(name: str, arguments: str = "{}") -> dict[str, Any]:
    function = {"name": name, "arguments": arguments}
    tool_call = {"id": "call_1", "type": "function", "function": function}
    return {"role": "assistant", "tool_calls": [tool_call]}


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    url = os.environ["TEST_DATABASE_URL"]
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env={**os.environ, "DATABASE_URL": url},
        check=True,
    )
    yield url


@pytest.fixture
async def db(database_url: str) -> AsyncIterator[Database]:
    engine = create_async_engine(database_url, poolclass=NullPool)
    async with engine.begin() as connection:
        await connection.execute(text("TRUNCATE sessions, versions CASCADE"))
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def span_exporter(monkeypatch) -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(telemetry, "tracer", provider.get_tracer("test"))
    return exporter


@pytest.fixture
def queue(db: Database) -> RunQueue:
    return RunQueue(db, lease_seconds=30, max_attempts=2)


@pytest.fixture
async def client(db: Database, database_url: str) -> AsyncIterator[AsyncClient]:
    app.state.db = db
    app.state.settings = ApiSettings(
        database_url=database_url,
        api_keys={"alice-key": "alice", "bob-key": "bob"},
        max_file_bytes=100,
    )
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer alice-key"},
    ) as client:
        yield client


@pytest.fixture
async def session_id(client: AsyncClient) -> str:
    return (await client.post("/v1/sessions")).json()["id"]
