"""Integration fixtures: real PostgreSQL 16 (pgserver, or TEST_DATABASE_URL) and two app replicas.

Redis defaults to an in-process fakeredis server shared by both replicas (pub/sub works across
clients); set TEST_REDIS_URL to run against a real Redis, e.g. the one from docker compose.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any

import fakeredis
import fakeredis.aioredis
import httpx
import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from sqlalchemy import text

from app.config import Settings
from app.db.migrate import upgrade_to_head
from app.db.session import Database
from app.main import create_app


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    """Session database with the schema built by the real migrations, exactly as in production."""
    if url := os.environ.get("TEST_DATABASE_URL"):
        upgrade_to_head(url)
        yield url
        return
    import pgserver

    with tempfile.TemporaryDirectory() as tmp:
        server = pgserver.get_server(tmp, cleanup_mode="stop")
        sock_dir = server.get_uri().split("host=")[1]
        url = f"postgresql+asyncpg://postgres@/postgres?host={sock_dir}"
        try:
            upgrade_to_head(url)
            yield url
        finally:
            server.cleanup()


@pytest.fixture(scope="session")
def fake_redis_server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


def _redis_for(server: fakeredis.FakeServer):
    if url := os.environ.get("TEST_REDIS_URL"):
        from app.db.session import make_redis

        return make_redis(url)
    return fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)


ADMIN_KEY = "test-admin-key"
CLIENT_KEY = "test-client-key"


@dataclass
class Replica:
    client: httpx.AsyncClient
    replica_id: str
    app: Any = None


@dataclass
class Cluster:
    replicas: list[Replica]
    db: Database

    def client(self, i: int) -> httpx.AsyncClient:
        return self.replicas[i % len(self.replicas)].client

    def raw_client(self, i: int = 0, api_key: str | None = None) -> httpx.AsyncClient:
        """Client for replica ``i`` with a chosen API key (or none); caller closes it."""
        headers = {"X-API-Key": api_key} if api_key else {}
        app = self.replicas[i % len(self.replicas)].app
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers)

    async def create_and_publish(self, rules: list[dict[str, Any]], name: str = "t", via: int = 0) -> int:
        resp = await self.client(via).post("/rulesets", json={"name": name, "rules": rules})
        assert resp.status_code == 201, resp.text
        version = resp.json()["version"]
        pub = await self.client(via).post(f"/rulesets/{version}/publish")
        assert pub.status_code == 200, pub.text
        await self.wait_for_version(version)
        return version

    async def wait_for_version(self, version: int, timeout: float = 10.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            seen = [(await r.client.get("/health")).json()["active_ruleset_version"] for r in self.replicas]
            if all(v == version for v in seen):
                return
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError(f"replicas did not converge on version {version}: {seen}")
            await asyncio.sleep(0.02)

    async def scalar(self, sql: str, **params: Any) -> Any:
        async with self.db.engine.connect() as conn:
            return (await conn.execute(text(sql), params)).scalar()


@pytest_asyncio.fixture
async def cluster(database_url: str, fake_redis_server: fakeredis.FakeServer) -> AsyncIterator[Cluster]:
    admin = Database(Settings(database_url=database_url, db_pool_size=2, db_max_overflow=2))
    async with admin.engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE redemption_claims, customer_visits, orders, quotes, ruleset_versions RESTART IDENTITY CASCADE"
            )
        )
    if not os.environ.get("TEST_REDIS_URL"):
        await _redis_for(fake_redis_server).flushall()

    managers: list[LifespanManager] = []
    replicas: list[Replica] = []
    try:
        for name in ("replica-1", "replica-2"):
            settings = Settings(
                database_url=database_url,
                replica_id=name,
                db_pool_size=12,
                db_max_overflow=4,
                version_poll_interval_s=0.25,
                gc_tuning=False,
                admin_api_keys=ADMIN_KEY,
                client_api_keys=CLIENT_KEY,
                json_logs=False,  # gc.freeze() per test app would pin every earlier test's objects
            )
            app = create_app(settings, redis_client=_redis_for(fake_redis_server))
            manager = LifespanManager(app)
            await manager.__aenter__()
            managers.append(manager)
            # Default client acts as marketing (admin) so tests can publish; test_api.py covers the roles.
            client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
                timeout=60,
                headers={"X-API-Key": ADMIN_KEY},
            )
            replicas.append(Replica(client, name, app))
        yield Cluster(replicas, admin)
    finally:
        for r in replicas:
            await r.client.aclose()
        for m in reversed(managers):
            await m.__aexit__(None, None, None)
        await admin.dispose()
