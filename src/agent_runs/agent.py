import json
from collections.abc import Awaitable, Callable
from typing import Any, Protocol
from uuid import UUID

from openai import AsyncOpenAI
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select

from agent_runs.db import Database, File

SYSTEM_PROMPT = (
    "Answer the user's question. Use the tools to read the files attached to this session, "
    "and name the file an answer comes from. If the files do not contain the answer, say so."
)
MAX_STEPS = 10

Record = Callable[[str, dict[str, Any]], Awaitable[None]]


class AgentError(Exception):
    """The run cannot produce an answer. The text is safe to show to the caller."""


class Model(Protocol):
    async def reply(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Return one assistant message in the Chat Completions format."""


class OpenAIModel:
    def __init__(self, api_key: str, model: str) -> None:
        self._client = AsyncOpenAI(api_key=api_key)
        self._model = model

    async def reply(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> dict[str, Any]:
        completion = await self._client.chat.completions.create(
            model=self._model, messages=messages, tools=tools
        )
        choice = completion.choices[0]
        if choice.finish_reason not in ("stop", "tool_calls"):
            raise AgentError(f"The model stopped early: {choice.finish_reason}")
        return choice.message.model_dump(
            include={"role", "content", "tool_calls"}, exclude_none=True
        )


class ListFiles(BaseModel):
    """List the names of the files attached to this session."""

    model_config = ConfigDict(extra="forbid")


class ReadFile(BaseModel):
    """Read one attached file."""

    model_config = ConfigDict(extra="forbid")

    name: str


TOOLS: dict[str, type[BaseModel]] = {"list_files": ListFiles, "read_file": ReadFile}
TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": args.__doc__,
            "parameters": args.model_json_schema(),
        },
    }
    for name, args in TOOLS.items()
]


class SessionFiles:
    """Read-only tools, limited to one session. Repeating a run therefore has no side effects."""

    def __init__(self, db: Database, session_id: UUID) -> None:
        self._db = db
        self._session_id = session_id

    async def call(self, name: str, arguments: str) -> dict[str, Any]:
        if name not in TOOLS:
            return {"error": f"Unknown tool: {name}"}
        try:
            args = TOOLS[name].model_validate_json(arguments)
        except ValidationError as error:
            return {"error": error.errors(include_url=False, include_context=False)}

        async with self._db() as tx:
            if isinstance(args, ReadFile):
                if "\x00" in args.name:  # PostgreSQL rejects it, even in a query
                    return {"error": "No such file"}
                content = await tx.scalar(
                    select(File.content).where(
                        File.session_id == self._session_id, File.name == args.name
                    )
                )
                if content is None:
                    return {"error": f"No such file: {args.name}"}
                return {"content": content}
            names = await tx.scalars(
                select(File.name).where(File.session_id == self._session_id).order_by(File.name)
            )
            return {"files": list(names)}


async def run_agent(
    model: Model,
    tools: SessionFiles,
    history: list[dict[str, Any]],
    question: str,
    record: Record,
) -> tuple[str, list[dict[str, Any]]]:
    """Return the answer and the new messages that led to it."""
    new: list[dict[str, Any]] = [{"role": "user", "content": question}]
    for _ in range(MAX_STEPS):
        messages = [{"role": "system", "content": SYSTEM_PROMPT}, *history, *new]
        reply = await model.reply(messages, TOOL_SCHEMAS)
        new.append(reply)
        calls = reply.get("tool_calls")
        if not calls:
            if not reply.get("content"):
                raise AgentError("The model returned an empty answer")
            return reply["content"], new
        for call in calls:
            name, arguments = call["function"]["name"], call["function"]["arguments"]
            await record("tool_call", {"name": name, "arguments": arguments})
            result = await tools.call(name, arguments)
            new.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result)})
    raise AgentError(f"No answer after {MAX_STEPS} steps")
