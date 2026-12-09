"""Pure cart pricing: one immutable ruleset + cart + context -> priced result with trace.

No I/O and no clock, so the same inputs always give the same output. That is what makes replay,
simulation and running in worker processes safe.
"""

from __future__ import annotations

from app.domain.matcher import CompiledRuleSet, build_groups, prepare_candidates
from app.domain.money import allocate_largest_remainder
from app.domain.schemas import (
    AppliedRule,
    Cart,
    PriceResult,
    PricingContext,
    QuoteLine,
    RejectedRule,
    SearchStats,
    Trace,
)
from app.domain.solver import solve

DEFAULT_NODE_BUDGET = 100_000


def price_cart(
    compiled: CompiledRuleSet, cart: Cart, ctx: PricingContext, node_budget: int = DEFAULT_NODE_BUDGET
) -> PriceResult:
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
