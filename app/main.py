"""FastAPI application factory, lifespan (schema check, pricing pool, version sync) and error mapping.

Run with ``uvicorn app.main:create_app --factory``; settings come from the environment.
"""

from __future__ import annotations

import gc
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis

from app.api.routes import Container, router
from app.api.security import parse_keys
from app.config import Settings
from app.db.migrate import ensure_schema_at_head
from app.db.session import Database, make_redis
from app.observability.logging import configure_logging, request_id_var
from app.observability.middleware import RequestContextMiddleware
from app.services.cache import RuleSetCache, RuleSetManager
from app.services.errors import ServiceError
from app.services.pricer import Pricer
from app.services.pricing_service import PricingService
from app.services.redemption_service import RedemptionService

log = logging.getLogger("promo")


def create_app(settings: Settings | None = None, redis_client: Redis | None = None) -> FastAPI:
    settings = settings or Settings()
    if not parse_keys(settings.admin_api_keys):
        raise RuntimeError("ADMIN_API_KEYS is empty; set at least one admin key (and CLIENT_API_KEYS for tills)")
    configure_logging(settings.log_level, settings.json_logs)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db = Database(settings)
        redis = redis_client or make_redis(settings.redis_url)
        await ensure_schema_at_head(db.engine)  # migrations run separately (alembic upgrade head)
        await db.warm_pool(settings.db_pool_size)
        cache = RuleSetCache()
        manager = RuleSetManager(db, redis, cache)
        pricer = Pricer(settings.pricing_workers, settings.search_node_budget)
        await pricer.start()
        pricing = PricingService(db, manager, pricer, settings)
        redemption = RedemptionService(db, manager, pricing, settings)
        app.state.container = Container(settings, db, redis, manager, pricing, redemption)
        await manager.refresh_active()  # warm the in-memory ruleset before serving traffic
        log.info(
            "replica ready",
            extra={
                "fields": {
                    "replica_id": settings.replica_id,
                    "active_ruleset_version": cache.active.version if cache.active else None,
                    "pricing_workers": settings.pricing_workers,
                }
            },
        )
        manager.start(settings.version_poll_interval_s)
        if settings.gc_tuning:
            # Pricing allocates many short-lived objects per quote. With CPython's default gen-0 threshold
            # (700), collections run every few requests and full collections stall the event loop for tens
            # of ms. Freeze everything allocated at startup so the GC never rescans it, and collect less often.
            gc.collect()
            gc.freeze()
            gc.set_threshold(50_000, 20, 100)
        try:
            yield
        finally:
            await manager.stop()
            await pricer.stop()
            await redis.aclose()
            await db.dispose()

    app = FastAPI(title="Promotion & Pricing Engine", version="1.1.0", lifespan=lifespan)
    app.include_router(router)
    app.add_middleware(RequestContextMiddleware, slow_request_ms=settings.slow_request_ms)

    @app.exception_handler(ServiceError)
    async def _service_error(_: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    @app.exception_handler(Exception)
    async def _unhandled(_: Request, exc: Exception) -> JSONResponse:
        # Logged with its traceback by RequestContextMiddleware; the client gets an id to quote, not internals.
        return JSONResponse(status_code=500, content={"detail": "internal error", "request_id": request_id_var.get()})

    return app
