"""REST endpoints."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, ConfigDict, Field
from redis.asyncio import Redis

from app.api.security import Role, require
from app.config import Settings
from app.db.session import Database
from app.domain.rule_checks import check_ruleset
from app.domain.schemas import QuoteRequest, QuoteResponse, RuleSetDefinition
from app.services.cache import RuleSetManager
from app.services.pricing_service import PricingService
from app.services.redemption_service import RedemptionService


@dataclass
class Container:
    settings: Settings
    db: Database
    redis: Redis
    manager: RuleSetManager
    pricing: PricingService
    redemption: RedemptionService


router = APIRouter()

CLIENT = [Depends(require(Role.CLIENT))]
ADMIN = [Depends(require(Role.ADMIN))]


def _c(request: Request) -> Container:
    return request.app.state.container


class RedeemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    quote_id: str
    order_id: str | None = Field(default=None, max_length=64)


class ReturnItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    line_id: str
    quantity: Annotated[int, Field(strict=True, ge=1)] | None = None  # None = all remaining units


class ReturnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[ReturnItem] = Field(min_length=1)


class SimulateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ruleset: RuleSetDefinition
    quote_ids: list[str] | None = None
    since: datetime | None = None
    until: datetime | None = None
    limit: int = Field(default=1000, ge=1, le=5000)


@router.get("/health")
async def health(request: Request) -> dict:
    c = _c(request)
    active = c.manager.cache.active
    db_ok = await c.db.ping()
    try:
        redis_ok = bool(await c.redis.ping())
    except Exception:
        redis_ok = False
    return {
        "status": "ok" if db_ok and redis_ok else "degraded",
        "replica_id": c.settings.replica_id,
        "active_ruleset_version": active.version if active else None,
        "db": "ok" if db_ok else "error",
        "redis": "ok" if redis_ok else "error",
    }


@router.get("/metrics", include_in_schema=False)
async def prometheus_metrics() -> Response:
    # Not exposed through the gateway (nginx denies /metrics); Prometheus scrapes each replica directly.
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@router.post("/rulesets/validate", dependencies=ADMIN)
async def validate_ruleset(body: RuleSetDefinition) -> dict:
    """Schema-valid (otherwise 422) plus authoring warnings. Saves nothing."""
    return {"valid": True, "rule_count": len(body.rules), "warnings": [w.model_dump() for w in check_ruleset(body)]}


@router.post("/rulesets", status_code=201, dependencies=ADMIN)
async def create_ruleset(body: RuleSetDefinition, request: Request) -> dict:
    version = await _c(request).manager.create(body)
    return {
        "version": version,
        "rule_count": len(body.rules),
        "is_active": False,
        "warnings": [w.model_dump() for w in check_ruleset(body)],
    }


@router.post("/rulesets/simulate", dependencies=ADMIN)
async def simulate(body: SimulateRequest, request: Request) -> dict:
    return await _c(request).pricing.simulate(body.ruleset, body.quote_ids, body.since, body.until, body.limit)


@router.post("/rulesets/{version}/publish", dependencies=ADMIN)
async def publish_ruleset(version: int, request: Request) -> dict:
    return await _c(request).manager.publish(version)


@router.post("/quotes", response_model=QuoteResponse, dependencies=CLIENT)
async def create_quote(body: QuoteRequest, request: Request) -> QuoteResponse:
    return await _c(request).pricing.quote(body)


@router.get("/quotes/{quote_id}/replay", dependencies=CLIENT)
async def replay_quote(quote_id: str, request: Request) -> dict:
    return await _c(request).pricing.replay(quote_id)


@router.post("/orders/redeem", dependencies=CLIENT)
async def redeem(body: RedeemRequest, request: Request) -> dict:
    return await _c(request).redemption.redeem(body.quote_id, body.order_id)


@router.post("/orders/{order_id}/cancel", dependencies=CLIENT)
async def cancel_order(order_id: str, request: Request) -> dict:
    return await _c(request).redemption.cancel(order_id)


@router.post("/orders/{order_id}/returns", dependencies=CLIENT)
async def return_items(order_id: str, body: ReturnRequest, request: Request) -> dict:
    return await _c(request).redemption.process_return(order_id, [(i.line_id, i.quantity) for i in body.items])
