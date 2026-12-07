"""MCP server settings, loaded from environment variables or a .env file."""

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Reads the repo-root .env when run from mcp_server/, or a local .env.
    # Blank values (KEY=) count as unset, so an untouched .env.example line keeps the default.
    model_config = SettingsConfigDict(
        env_file=("../.env", ".env"), extra="ignore", env_ignore_empty=True
    )

    mcp_host: str = "127.0.0.1"
    mcp_port: int = 8001
    # The secret the backend sends as a bearer token. Callers name the role a query
    # runs as, so only the backend may call. No default, so a deployment cannot run
    # with a known secret.
    mcp_auth_token: SecretStr = Field(min_length=32)

    # Connection URLs for the two read-only database roles (see analytics_tool.py).
    # Each must sign in as the role it is named after.
    analytics_reader_url: SecretStr | None = None
    analytics_account_reader_url: SecretStr | None = None
    # A query still running after this long is stopped by the database.
    analytics_statement_timeout_ms: int = Field(default=5000, ge=1)
    # Rows returned per query; further rows are dropped and the result is marked truncated.
    analytics_max_rows: int = Field(default=200, ge=1, le=5000)

    # Connection URL for the role that writes tickets (see crm_tool.py). It must sign
    # in as crm_writer.
    crm_writer_url: SecretStr | None = None
    crm_statement_timeout_ms: int = Field(default=5000, ge=1)


@lru_cache
def get_settings() -> Settings:
    return Settings()
