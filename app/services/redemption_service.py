"""Transactional checkout: once-per-30-days enforcement, order finalisation, cancel and returns.

Concurrency model: ``redeem`` takes a Postgres transaction-scoped advisory lock per
``(customer_id, rule_id)`` (always in sorted order, so no deadlocks) before reading the claim table,
re-pricing, and inserting claims. Redemptions for the same customer and promo are therefore
serialised: exactly one sees "no claim" and wins; the rest re-price without that promo.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError

from app.config import Settings
from app.db.models import CustomerVisit, Order, Quote, RedemptionClaim
from app.db.session import Database
from app.domain.schemas import Cart, PriceResult, PricingContext, QuoteResponse
from app.services.cache import RuleSetManager
from app.services.errors import ServiceError
from app.services.pricing_service import PricingService, compute_refund, price_cart


class RedemptionService:
    def __init__(self, db: Database, manager: RuleSetManager, pricing: PricingService, settings: Settings) -> None:
        self.db, self.manager, self.pricing, self.settings = db, manager, pricing, settings

    async def redeem(self, quote_id: str, order_id: str | None = None) -> dict[str, Any]:
        order_id = order_id or uuid.uuid4().hex
        try:
            return await self._redeem(quote_id, order_id)
        except IntegrityError:
            # Same order_id raced with itself: the loser returns the winner's order.
            existing = await self._load_order_response(order_id)
            if existing is None:
                raise
            return existing

    async def _redeem(self, quote_id: str, order_id: str) -> dict[str, Any]:
        async with self.db.session() as s, s.begin():
            existing = await s.get(Order, order_id)
            if existing is not None:
                return await self._order_response(s, existing, idempotent=True)
            q = await s.get(Quote, quote_id)
            if q is None:
                raise ServiceError(404, f"quote {quote_id} not found")

            compiled = await self.manager.get_compiled(q.ruleset_version)
            cart = Cart.model_validate(q.cart_snapshot_json)
            ctx = PricingContext.model_validate(q.customer_context_json)
            customer = ctx.customer_id
            claimed: set[str] = set()

            if customer is not None:
                once_ids = compiled.once_rule_ids_for(cart.lines)
                for rid in once_ids:  # sorted -> consistent lock order across transactions
                    await s.execute(
                        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"{customer}|{rid}"}
                    )
                if once_ids:
                    claimed = set(
                        await s.scalars(
                            select(RedemptionClaim.rule_id).where(
                                RedemptionClaim.customer_id == customer,
                                RedemptionClaim.rule_id.in_(once_ids),
                                RedemptionClaim.released_at.is_(None),
                                RedemptionClaim.redeemed_at
                                > func.now() - text(f"interval '{int(self.settings.claim_window_days)} days'"),
                            )
                        )
                    )

            fresh_ctx = ctx.model_copy(update={"redeemed_rule_ids": tuple(sorted(claimed))})
            result = price_cart(compiled, cart, fresh_ctx, self.settings.search_node_budget)
            stored = PriceResult.model_validate(q.result_json)
            repriced = result != stored
            final_quote_id = quote_id
            if repriced:
                final_quote_id = uuid.uuid4().hex
                await self.pricing.persist_quote(final_quote_id, cart, fresh_ctx, result, parent=quote_id, session=s)

            order = Order(
                order_id=order_id,
                quote_id=final_quote_id,
                original_quote_id=quote_id,
                customer_id=customer,
                status="placed",
                repriced=repriced,
                final_total_cents=result.final_total_cents,
                returned_json={},
            )
            s.add(order)
            await s.flush()
            if customer is not None:
                applied = {a.rule_id for a in result.trace.applied}
                for rule in compiled.rules:
                    if rule.once_per_30_days and rule.id in applied:
                        s.add(RedemptionClaim(customer_id=customer, rule_id=rule.id, order_id=order_id))
                s.add(CustomerVisit(customer_id=customer, order_id=order_id))
            await s.flush()
            return {
                "order_id": order_id,
                "status": "placed",
                "repriced": repriced,
                "original_quote_id": quote_id,
                "quote": QuoteResponse(quote_id=final_quote_id, **result.model_dump()).model_dump(mode="json"),
            }

    async def _order_response(self, s, order: Order, idempotent: bool = False) -> dict[str, Any]:  # noqa: ANN001
        q = await s.get(Quote, order.quote_id)
        result = PriceResult.model_validate(q.result_json)
        return {
            "order_id": order.order_id,
            "status": order.status,
            "repriced": order.repriced,
            "original_quote_id": order.original_quote_id,
            "idempotent_replay": idempotent,
            "quote": QuoteResponse(quote_id=q.quote_id, **result.model_dump()).model_dump(mode="json"),
        }

    async def _load_order_response(self, order_id: str) -> dict[str, Any] | None:
        async with self.db.session() as s:
            order = await s.get(Order, order_id)
            return None if order is None else await self._order_response(s, order, idempotent=True)

    async def cancel(self, order_id: str) -> dict[str, Any]:
        """Cancel an order: release its claims and its visit so the customer can redeem again."""
        async with self.db.session() as s, s.begin():
            order = (
                await s.execute(select(Order).where(Order.order_id == order_id).with_for_update())
            ).scalar_one_or_none()
            if order is None:
                raise ServiceError(404, f"order {order_id} not found")
            if order.status == "cancelled":
                return {"order_id": order_id, "status": "cancelled", "released_claims": 0}
            if order.returned_json:
                raise ServiceError(409, "order has returns; it cannot be cancelled")
            order.status = "cancelled"
            released = await s.execute(
                update(RedemptionClaim)
                .where(RedemptionClaim.order_id == order_id, RedemptionClaim.released_at.is_(None))
                .values(released_at=func.now())
            )
            await s.execute(update(CustomerVisit).where(CustomerVisit.order_id == order_id).values(cancelled=True))
            return {"order_id": order_id, "status": "cancelled", "released_claims": released.rowcount}

    async def process_return(self, order_id: str, items: list[tuple[str, int | None]]) -> dict[str, Any]:
        """Refund exact net_paid cents for returned units; cumulative and idempotent per unit."""
        async with self.db.session() as s, s.begin():
            order = (
                await s.execute(select(Order).where(Order.order_id == order_id).with_for_update())
            ).scalar_one_or_none()
            if order is None:
                raise ServiceError(404, f"order {order_id} not found")
            if order.status != "placed":
                raise ServiceError(409, f"order is {order.status}")
            q = await s.get(Quote, order.quote_id)
            requested: dict[str, int | None] = {}
            for line_id, qty in items:
                if line_id in requested:
                    raise ServiceError(422, f"duplicate line_id {line_id} in return request")
                requested[line_id] = qty
            returned = dict(order.returned_json or {})
            total, detail = compute_refund(q.result_json["lines"], returned, requested)
            for d in detail:
                returned[d["line_id"]] = returned.get(d["line_id"], 0) + int(d["quantity"])
            order.returned_json = returned
            return {"order_id": order_id, "refund_cents": total, "lines": detail}
