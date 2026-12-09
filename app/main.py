"""FastAPI application factory, lifespan (schema, version sync worker) and error mapping."""

from __future__ import annotations

import gc
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis

from app.api.routes import Container, router
from app.config import Settings
from app.db.session import Database, make_redis
from app.services.cache import RuleSetCache, RuleSetManager
from app.services.errors import ServiceError
from app.services.pricer import Pricer
from app.services.pricing_service import PricingService
from app.services.redemption_service import RedemptionService

log = logging.getLogger("promo")


def create_app(settings: Settings | None = None, redis_client: Redis | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db = Database(settings)
        redis = redis_client or make_redis(settings.redis_url)
        await db.create_schema()
        await db.warm_pool(settings.db_pool_size)
        cache = RuleSetCache()
        manager = RuleSetManager(db, redis, cache)
        pricer = Pricer(settings.pricing_workers, settings.search_node_budget)
        await pricer.start()
        pricing = PricingService(db, manager, pricer, settings)
        redemption = RedemptionService(db, manager, pricing, settings)
        app.state.container = Container(settings, db, redis, manager, pricing, redemption)
        await manager.refresh_active()  # warm the in-memory ruleset before serving traffic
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

    app = FastAPI(title="Promotion & Pricing Engine", version="1.0.0", lifespan=lifespan)
    app.include_router(router)

    @app.exception_handler(ServiceError)
    async def _service_error(_: Request, exc: ServiceError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    return app


app = create_app()
