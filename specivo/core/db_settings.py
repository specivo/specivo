"""Settings of the database connections: the pool of each process and the statement timeouts per request class.

Kept apart from :class:`specivo.core.config.Settings` (as the task time limits
and the vector index settings are): the engine and the statement timeout read
only these. The environment names are the field names in upper case
(``DB_POOL_SIZE``, ``DB_STATEMENT_TIMEOUT_READ_SECONDS``, ...).
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseSettings(BaseSettings):
    """Pool size and statement timeouts (see "Connection pool" and "Request time limits" in the guide)."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Connection pool of each process that serves requests (the api: pages, REST and MCP).
    # Connections it may open: pool size plus overflow; keep the sum over all processes below
    # the server's max_connections.
    db_pool_size: int = Field(default=10, ge=1, le=500)
    db_max_overflow: int = Field(default=20, ge=0, le=500)
    # Seconds a request waits for a free pooled connection before it fails.
    db_pool_timeout_seconds: float = Field(default=30.0, gt=0)

    # Optional hot standby. Pool limits apply per application process.
    replica_pool_size: int = Field(default=5, ge=1, le=500)
    replica_max_overflow: int = Field(default=10, ge=0, le=500)
    replica_sticky_seconds: int = Field(default=5, ge=1)
    replica_max_lag_seconds: float = Field(default=10.0, gt=0, allow_inf_nan=False)

    # Statement timeouts, in seconds, by request class (specivo.core.statement_timeout).
    # 0 sets nothing, so the server's own statement_timeout (of the role or database) applies.
    db_statement_timeout_read_seconds: float = Field(default=10.0, ge=0)
    db_statement_timeout_write_seconds: float = Field(default=30.0, ge=0)
    db_statement_timeout_report_seconds: float = Field(default=120.0, ge=0)
    db_statement_timeout_health_seconds: float = Field(default=3.0, ge=0)
    # A visitor without an account (anonymous reading): stricter than a signed-in read.
    db_statement_timeout_anonymous_seconds: float = Field(default=2.0, gt=0)


@lru_cache
def get_database_settings() -> DatabaseSettings:
    return DatabaseSettings()
