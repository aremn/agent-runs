from typing import Annotated

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class McpServer(BaseModel):
    url: str
    token: SecretStr | None = None
    # Tools that change nothing. Every other tool waits for a person's approval.
    read_only: set[str] = set()
    timeout_seconds: float = 60


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    database_url: str


class ApiSettings(DatabaseSettings):
    api_keys: dict[str, str]
    max_file_bytes: int = 1_000_000


class WorkerSettings(DatabaseSettings):
    openai_api_key: str
    openai_model: str
    openai_base_url: str | None = None
    mcp_servers: dict[Annotated[str, Field(pattern=r"^[a-z0-9]{1,20}$")], McpServer] = {}
    lease_seconds: float = 30
    max_attempts: int = 3
    poll_seconds: float = 0.5
