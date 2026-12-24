from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str


class ApiSettings(DatabaseSettings):
    api_keys: dict[str, str]
    max_file_bytes: int = 1_000_000


class WorkerSettings(DatabaseSettings):
    openai_api_key: str
    openai_model: str
    lease_seconds: float = 30
    max_attempts: int = 3
    poll_seconds: float = 0.5
