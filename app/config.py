"""Environment-driven settings."""

from __future__ import annotations

import socket

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://promo:promo@localhost:5432/promo"
    redis_url: str = "redis://localhost:6379/0"
    replica_id: str = Field(default_factory=socket.gethostname)

    search_node_budget: int = 100_000
    version_poll_interval_s: float = 2.0
    db_pool_size: int = 20
    db_max_overflow: int = 20
    claim_window_days: int = 30
    simulate_max_quotes: int = 5000
    quote_async_commit: bool = True
    gc_tuning: bool = True
