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
    # Worker processes for pricing. 0 prices inline on the event loop (simplest; fine for tests and
    # light load). >0 moves the CPU-bound solve off the event loop so one slow cart can't stall the replica.
    pricing_workers: int = 0

    # Comma-separated API keys (see app/api/security.py). The app refuses to start without an admin key.
    admin_api_keys: str = ""
    client_api_keys: str = ""

    log_level: str = "INFO"
    json_logs: bool = True
    slow_request_ms: float = 250.0
