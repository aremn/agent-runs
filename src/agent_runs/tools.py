"""Tools the agent can call: the session's files and the configured MCP servers."""

import json
import re
from contextlib import AsyncExitStack
from typing import Any, Self
from uuid import UUID

from jsonschema.protocols import Validator
from jsonschema.validators import validator_for
from mcp import Client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.types import TextContent
from pydantic import BaseModel, ConfigDict, ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable
from sqlalchemy import select

from agent_runs.db import Database, File
from agent_runs.settings import McpServer

NUL = re.compile(r"(?<!\\)(\\\\)*\\u0000")  # as JSON escapes it, but not the text "\\u0000"


class AgentError(Exception):
    """The run cannot produce an answer. The text is safe to show to the caller."""


class ListFiles(BaseModel):
    """List the names of the files attached to this session."""

    model_config = ConfigDict(extra="forbid")


class ReadFile(BaseModel):
    """Read one attached file."""

    model_config = ConfigDict(extra="forbid")

    name: str


FILE_TOOLS: dict[str, type[BaseModel]] = {"list_files": ListFiles, "read_file": ReadFile}


def _schema(name: str, description: str | None, parameters: dict[str, Any]) -> dict[str, Any]:
    function = {"name": name, "description": description or "", "parameters": parameters}
    return {"type": "function", "function": function}


class Tools:
    """An MCP tool may change something unless the operator lists it as read-only.

    The server's own hints are not trusted for this: a wrong hint would skip the approval.
    """

    def __init__(self, db: Database, session_id: UUID, servers: dict[str, McpServer]) -> None:
        self._db = db
        self._session_id = session_id
        self._servers = servers
        self._stack = AsyncExitStack()
        self._remote: dict[str, tuple[Client, str, Validator]] = {}
        self._read_only = set(FILE_TOOLS)
        self.schemas = [
            _schema(name, args.__doc__, args.model_json_schema())
            for name, args in FILE_TOOLS.items()
        ]

    async def __aenter__(self) -> Self:
        try:
            for name, server in self._servers.items():
                try:
                    await self._connect(name, server)
                except Exception as error:
                    raise AgentError(f"Tool server is unavailable: {name}") from error
        except BaseException:
            await self.__aexit__()
            raise
        return self

    async def __aexit__(self, *error: Any) -> None:
        # Given the error, the MCP client would wrap it in an ExceptionGroup that nobody catches.
        await self._stack.aclose()

    async def _connect(self, name: str, server: McpServer) -> None:
        headers = {}
        if server.token:
            headers["Authorization"] = f"Bearer {server.token.get_secret_value()}"
        http = await self._stack.enter_async_context(create_mcp_http_client(headers))
        transport = streamable_http_client(server.url, http_client=http)
        client = await self._stack.enter_async_context(
            Client(transport, read_timeout_seconds=server.timeout_seconds)
        )
        cursor, seen = None, set()
        while True:
            page = await client.list_tools(cursor=cursor)
            for tool in page.tools:
                # Prefixed, so two servers can have tools with the same name.
                full_name = f"{name}__{tool.name}"
                validator = validator_for(tool.input_schema)
                validator.check_schema(tool.input_schema)
                # Resolve local references without fetching URLs supplied by a server.
                inputs = validator(tool.input_schema, registry=Registry())
                self._remote[full_name] = client, tool.name, inputs
                self.schemas.append(_schema(full_name, tool.description, tool.input_schema))
                if tool.name in server.read_only:
                    self._read_only.add(full_name)
            cursor = page.next_cursor
            if cursor is None:
                return
            if cursor in seen:
                raise RuntimeError(f"The server repeats a page of its tools: {cursor}")
            seen.add(cursor)

    def error_in(self, name: str, arguments: str) -> str | None:
        """Explain to the model why a call makes no sense, before anyone is asked to approve it."""
        if name not in FILE_TOOLS and name not in self._remote:
            return f"Unknown tool: {name}"
        try:
            parsed = json.loads(arguments)
            # Python reads more than PostgreSQL stores: NaN, half a surrogate pair, NUL.
            text = json.dumps(parsed, allow_nan=False, ensure_ascii=False)
            text.encode()
        except ValueError:
            return "Arguments are not valid JSON"
        if not isinstance(parsed, dict):
            return "Arguments must be a JSON object"
        if NUL.search(text):
            return "Arguments cannot contain NUL characters"
        if name in self._remote:
            _, _, inputs = self._remote[name]
            try:
                error = next(inputs.iter_errors(parsed), None)
            except Unresolvable as exc:
                raise AgentError(f"Invalid input schema for tool: {name}") from exc
            if error is not None:
                return f"Invalid arguments at {error.json_path}: {error.message}"
        return None

    def needs_approval(self, name: str) -> bool:
        return name not in self._read_only

    async def call(self, name: str, arguments: str) -> dict[str, Any]:
        if name in FILE_TOOLS:
            return await self._call_file_tool(name, arguments)
        client, remote_name, _ = self._remote[name]
        result = await client.call_tool(remote_name, json.loads(arguments))
        text = "\n".join(part.text for part in result.content if isinstance(part, TextContent))
        if result.is_error:
            return {"error": text}
        return {"content": result.structured_content or text}

    async def _call_file_tool(self, name: str, arguments: str) -> dict[str, Any]:
        try:
            args = FILE_TOOLS[name].model_validate_json(arguments)
        except ValidationError as error:
            return {"error": error.errors(include_url=False, include_context=False)}

        async with self._db() as tx:
            if isinstance(args, ReadFile):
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
