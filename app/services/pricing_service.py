"""Quote generation, replay, partial-return refunds and what-if simulation."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, text

from app.config import Settings
from app.db.models import CustomerVisit, Quote, RedemptionClaim
from app.db.session import Database
from app.domain.matcher import CompiledRuleSet, build_groups, compile_ruleset, prepare_candidates
from app.domain.money import allocate_largest_remainder, split_evenly
from app.domain.schemas import (
    AppliedRule,
    Cart,
    PriceResult,
    PricingContext,
    QuoteLine,
    QuoteRequest,
    QuoteResponse,
    RejectedRule,
    RuleSetDefinition,
    SearchStats,
    Trace,
)
from app.domain.solver import solve
from app.services.cache import RuleSetManager
from app.services.errors import ServiceError

# --------------------------------------------------------------------------- pure pricing


def price_cart(compiled: CompiledRuleSet, cart: Cart, ctx: PricingContext, node_budget: int = 100_000) -> PriceResult:
    """Price a cart under one immutable ruleset. Pure and deterministic (no I/O, no clock)."""
    lines = cart.lines
    groups = build_groups(lines)
    subtotal = sum(ln.unit_price_cents * ln.quantity for ln in lines)
    cands = prepare_candidates(compiled, groups, subtotal, ctx)
    outcome = solve(groups, cands, subtotal, node_budget)

    # Walk the physical units of each group in line order; consuming entries advance the cursor,
    # unit-rule entries share whatever is left.
    slots: list[list[tuple[int, int]]] = []
    for g in groups:
        seq: list[tuple[int, int]] = []
        taken = {}
        for li, count in g.lines:
            for _ in range(count):
                seq.append((li, taken.get(li, 0)))
                taken[li] = taken.get(li, 0) + 1
        slots.append(seq)
    cursor = [0] * len(groups)

    line_disc = [0] * len(lines)
    applied: list[AppliedRule] = []

    def emit(entry, consuming: bool) -> None:  # noqa: ANN001
        saving = 0
        unit_ids: list[str] = []
        for gi, per_unit in entry.parts:
            start = cursor[gi]
            chosen = slots[gi][start : start + len(per_unit)]
            if consuming:
                cursor[gi] += len(per_unit)
            for (li, k), s in zip(chosen, per_unit, strict=True):
                line_disc[li] += s
                saving += s
                unit_ids.append(f"{lines[li].line_id}#{k}")
        if saving > 0 or consuming:
            applied.append(
                AppliedRule(
                    rule_id=entry.rule_id, rule_type=entry.rule_type, saving_cents=saving, unit_ids=tuple(unit_ids)
                )
            )

    consuming_entries = [e for e in outcome.entries if e.consuming]
    shared_entries = [e for e in outcome.entries if not e.consuming]
    for e in sorted(consuming_entries, key=lambda e: e.rule_id):
        emit(e, True)
    for e in sorted(shared_entries, key=lambda e: e.rule_id):
        emit(e, False)

    nets = [ln.unit_price_cents * ln.quantity - line_disc[i] for i, ln in enumerate(lines)]
    base = sum(nets)
    order_alloc = [0] * len(lines)
    for oc in outcome.order_applied:
        s = min(oc.saving(base), sum(nets))
        if s <= 0:
            continue
        shares = allocate_largest_remainder(s, nets)
        nets = [n - sh for n, sh in zip(nets, shares, strict=True)]
        for i, sh in enumerate(shares):
            order_alloc[i] += sh
        applied.append(
            AppliedRule(
                rule_id=oc.rule.id,
                rule_type=oc.rule.type,
                saving_cents=s,
                line_allocations={lines[i].line_id: sh for i, sh in enumerate(shares) if sh},
            )
        )

    out_lines: list[QuoteLine] = []
    for i, ln in enumerate(lines):
        sub = ln.unit_price_cents * ln.quantity
        disc = line_disc[i] + order_alloc[i]
        out_lines.append(
            QuoteLine(
                line_id=ln.line_id,
                sku=ln.sku,
                category=ln.category,
                unit_price_cents=ln.unit_price_cents,
                quantity=ln.quantity,
                subtotal_cents=sub,
                allocated_discount_cents=disc,
                net_paid_cents=sub - disc,
            )
        )
    discount = sum(ln.allocated_discount_cents for ln in out_lines)
    applied_ids = {a.rule_id for a in applied}
    rejected = tuple(
        RejectedRule(rule_id=rid, reason=reason)
        for rid, reason in sorted(outcome.rejected.items())
        if rid not in applied_ids
    )
    return PriceResult(
        ruleset_version=compiled.version,
        subtotal_cents=subtotal,
        discount_cents=discount,
        final_total_cents=subtotal - discount,
        lines=tuple(out_lines),
        trace=Trace(
            applied=tuple(applied),
            rejected=rejected,
            search=SearchStats(nodes_explored=outcome.nodes, budget_exhausted=outcome.budget_exhausted),
        ),
    )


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
    def __init__(self, db: Database, manager: RuleSetManager, settings: Settings) -> None:
        self.db, self.manager, self.settings = db, manager, settings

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
        result = price_cart(compiled, cart, ctx, self.settings.search_node_budget)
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
        fresh = price_cart(
            compiled,
            Cart.model_validate(q.cart_snapshot_json),
            PricingContext.model_validate(q.customer_context_json),
            self.settings.search_node_budget,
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
        budget = self.settings.search_node_budget

        def run() -> dict[str, Any]:
            per_quote = []
            base_rev = sim_rev = base_disc = sim_disc = changed = 0
            for q in rows:
                old = PriceResult.model_validate(q.result_json)
                new = price_cart(
                    compiled,
                    Cart.model_validate(q.cart_snapshot_json),
                    PricingContext.model_validate(q.customer_context_json),
                    budget,
                )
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

        return await asyncio.to_thread(run)
