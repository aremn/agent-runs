from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, Field, SecretStr, StringConstraints
from pydantic_settings import BaseSettings, SettingsConfigDict

NonBlankStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class McpServer(BaseModel):
    url: str
    token: SecretStr | None = None
    # Tools that change nothing. Every other tool waits for a person's approval.
    read_only: set[str] = set()
    timeout_seconds: float = 60


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    database_url: NonBlankStr


class ApiSettings(DatabaseSettings):
    api_keys: dict[str, str]
    max_file_bytes: int = 1_000_000


class WorkerSettings(DatabaseSettings):
    openai_api_key: NonBlankStr
    openai_model: NonBlankStr
    openai_base_url: str | None = None
    mcp_servers: dict[Annotated[str, Field(pattern=r"^[a-z0-9]{1,20}$")], McpServer] = {}
    lease_seconds: float = 30
    max_attempts: int = 3
    poll_seconds: float = 0.5
    worker_heartbeat_file: Path | None = None
