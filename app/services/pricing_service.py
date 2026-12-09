"""Quote generation, replay, partial-return refunds and what-if simulation."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, text

from app.config import Settings
from app.db.models import CustomerVisit, Quote, RedemptionClaim
from app.db.session import Database
from app.domain.matcher import CompiledRuleSet, compile_ruleset
from app.domain.money import split_evenly
from app.domain.schemas import (
    Cart,
    PriceResult,
    PricingContext,
    QuoteRequest,
    QuoteResponse,
    RuleSetDefinition,
)
from app.services.cache import RuleSetManager
from app.services.errors import ServiceError
from app.services.pricer import Pricer


def compute_refund(
    lines: list[dict[str, Any]], already_returned: dict[str, int], requested: dict[str, int | None]
) -> tuple[int, list[dict[str, int | str]]]:
    """Exact cent refund for returning units. Each line's ``net_paid`` is split over its units with
    the largest-remainder method, so refunding every unit returns exactly ``net_paid``."""
    by_id = {ln["line_id"]: ln for ln in lines}
    total = 0
    detail: list[dict[str, int | str]] = []
    for line_id, qty in requested.items():
        ln = by_id.get(line_id)
        if ln is None:
            raise ServiceError(422, f"unknown line_id {line_id}")
        done = already_returned.get(line_id, 0)
        left = ln["quantity"] - done
        n = left if qty is None else qty
        if n < 1 or n > left:
            raise ServiceError(409, f"line {line_id}: cannot return {n} unit(s); {left} unit(s) remain")
        unit_nets = split_evenly(ln["net_paid_cents"], ln["quantity"])
        refund = sum(unit_nets[done : done + n])
        total += refund
        detail.append({"line_id": line_id, "quantity": n, "refund_cents": refund})
    return total, detail


# --------------------------------------------------------------------------- service


class PricingService:
    def __init__(self, db: Database, manager: RuleSetManager, pricer: Pricer, settings: Settings) -> None:
        self.db, self.manager, self.pricer, self.settings = db, manager, pricer, settings

    async def resolve_context(self, compiled: CompiledRuleSet, req: QuoteRequest) -> PricingContext:
        """Read-only lookups for customer state; skipped entirely when the ruleset can't use them."""
        cid = req.customer.customer_id
        visit = req.customer.visit_count
        redeemed: list[str] = []
        if cid is not None and (compiled.once_rule_ids or (compiled.has_nth_visit and visit is None)):
            async with self.db.session() as s:
                if compiled.once_rule_ids:
                    redeemed = list(
                        await s.scalars(
                            select(RedemptionClaim.rule_id)
                            .where(
                                RedemptionClaim.customer_id == cid,
                                RedemptionClaim.rule_id.in_(compiled.once_rule_ids),
                                RedemptionClaim.released_at.is_(None),
                                RedemptionClaim.redeemed_at
                                > func.now() - text(f"interval '{int(self.settings.claim_window_days)} days'"),
                            )
                            .distinct()
                        )
                    )
                if compiled.has_nth_visit and visit is None:
                    count = await s.scalar(
                        select(func.count())
                        .select_from(CustomerVisit)
                        .where(
                            CustomerVisit.customer_id == cid,
                            CustomerVisit.cancelled.is_(False),
                            CustomerVisit.visited_at >= func.date_trunc("month", func.now()),
                        )
                    )
                    visit = int(count or 0) + 1
        return PricingContext(customer_id=cid, visit_count=visit, redeemed_rule_ids=tuple(sorted(redeemed)))

    async def quote(self, req: QuoteRequest) -> QuoteResponse:
        compiled = self.manager.cache.active  # one atomic read: this request uses this version only
        if compiled is None:
            raise ServiceError(503, "no active ruleset has been published")
        ctx = await self.resolve_context(compiled, req)
        cart = req.cart()
        result = await self.pricer.price(compiled, cart, ctx)
        quote_id = uuid.uuid4().hex
        await self.persist_quote(quote_id, cart, ctx, result)
        return QuoteResponse(quote_id=quote_id, **result.model_dump())

    async def persist_quote(
        self,
        quote_id: str,
        cart: Cart,
        ctx: PricingContext,
        result: PriceResult,
        parent: str | None = None,
        session=None,  # noqa: ANN001
    ) -> None:
        row = Quote(
            quote_id=quote_id,
            ruleset_version=result.ruleset_version,
            customer_id=ctx.customer_id,
            cart_snapshot_json=cart.model_dump(mode="json"),
            customer_context_json=ctx.model_dump(mode="json"),
            result_json=result.model_dump(mode="json"),
            final_total_cents=result.final_total_cents,
            parent_quote_id=parent,
        )
        if session is not None:
            session.add(row)
            await session.flush()
            return
        async with self.db.session() as s, s.begin():
            if self.settings.quote_async_commit:
                # A quote is a read-only price preview. Skipping the WAL flush wait for its insert takes
                # the fsync off the p95 path. A crash can lose at most the last ~200 ms of quotes, and
                # redeeming a lost quote returns 404. Redemptions and claims still commit synchronously.
                await s.execute(text("SET LOCAL synchronous_commit = off"))
            s.add(row)

    async def replay(self, quote_id: str) -> dict[str, Any]:
        async with self.db.session() as s:
            q = await s.get(Quote, quote_id)
        if q is None:
            raise ServiceError(404, f"quote {quote_id} not found")
        compiled = await self.manager.get_compiled(q.ruleset_version)
        stored = PriceResult.model_validate(q.result_json)
        fresh = await self.pricer.price(
            compiled,
            Cart.model_validate(q.cart_snapshot_json),
            PricingContext.model_validate(q.customer_context_json),
        )
        if fresh != stored:
            raise ServiceError(
                409,
                {
                    "message": "replay parity violated",
                    "stored_final_total_cents": stored.final_total_cents,
                    "replayed_final_total_cents": fresh.final_total_cents,
                },
            )
        return {
            "quote_id": quote_id,
            "ruleset_version": q.ruleset_version,
            "parity": True,
            "final_total_cents": fresh.final_total_cents,
            "trace": fresh.trace.model_dump(mode="json"),
        }

    async def simulate(
        self,
        draft: RuleSetDefinition,
        quote_ids: list[str] | None,
        since: datetime | None,
        until: datetime | None,
        limit: int,
    ) -> dict[str, Any]:
        """Re-price historical quotes under a draft ruleset in memory. Writes nothing."""
        limit = min(limit, self.settings.simulate_max_quotes)
        stmt = select(Quote).order_by(Quote.created_at, Quote.quote_id).limit(limit)
        if quote_ids:
            stmt = stmt.where(Quote.quote_id.in_(quote_ids))
        else:
            if since:
                stmt = stmt.where(Quote.created_at >= since)
            if until:
                stmt = stmt.where(Quote.created_at < until)
        async with self.db.session() as s:
            rows = list((await s.scalars(stmt)).all())
        compiled = compile_ruleset(0, 0, draft)
        items = [
            (Cart.model_validate(q.cart_snapshot_json), PricingContext.model_validate(q.customer_context_json))
            for q in rows
        ]
        priced = await self.pricer.price_many(compiled, items)

        per_quote = []
        base_rev = sim_rev = base_disc = sim_disc = changed = 0
        for q, new in zip(rows, priced, strict=True):
            old = PriceResult.model_validate(q.result_json)
            base_rev += old.final_total_cents
            sim_rev += new.final_total_cents
            base_disc += old.discount_cents
            sim_disc += new.discount_cents
            old_rules = sorted(a.rule_id for a in old.trace.applied)
            new_rules = sorted(a.rule_id for a in new.trace.applied)
            if new.final_total_cents != old.final_total_cents or old_rules != new_rules:
                changed += 1
                per_quote.append(
                    {
                        "quote_id": q.quote_id,
                        "original_final_total_cents": old.final_total_cents,
                        "simulated_final_total_cents": new.final_total_cents,
                        "revenue_delta_cents": new.final_total_cents - old.final_total_cents,
                        "original_rules": old_rules,
                        "simulated_rules": new_rules,
                    }
                )
        return {
            "quotes_evaluated": len(rows),
            "quotes_changed": changed,
            "baseline_revenue_cents": base_rev,
            "simulated_revenue_cents": sim_rev,
            "revenue_delta_cents": sim_rev - base_rev,
            "baseline_discount_cents": base_disc,
            "simulated_discount_cents": sim_disc,
            "discount_delta_cents": sim_disc - base_disc,
            "per_quote": per_quote,
        }
