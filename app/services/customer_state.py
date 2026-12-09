"""Customer state that affects a price: live once-per-30-days claims and visits this month.

Shared by quoting (read-only, no locks) and redeeming (the same reads, under advisory locks).
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import CustomerVisit, RedemptionClaim

VISIT_LOCK_SUFFIX = "__visits__"


async def live_claims(s: AsyncSession, customer_id: str, rule_ids: Iterable[str], window_days: int) -> set[str]:
    ids = list(rule_ids)
    if not ids:
        return set()
    rows = await s.scalars(
        select(RedemptionClaim.rule_id)
        .where(
            RedemptionClaim.customer_id == customer_id,
            RedemptionClaim.rule_id.in_(ids),
            RedemptionClaim.released_at.is_(None),
            RedemptionClaim.redeemed_at > func.now() - text(f"interval '{int(window_days)} days'"),
        )
        .distinct()
    )
    return set(rows)


async def visits_this_month(s: AsyncSession, customer_id: str) -> int:
    count = await s.scalar(
        select(func.count())
        .select_from(CustomerVisit)
        .where(
            CustomerVisit.customer_id == customer_id,
            CustomerVisit.cancelled.is_(False),
            CustomerVisit.visited_at >= func.date_trunc("month", func.now()),
        )
    )
    return int(count or 0)


async def lock_customer_keys(s: AsyncSession, customer_id: str, names: Iterable[str]) -> None:
    """Transaction-scoped advisory locks on ``customer|name``, always in sorted order (no deadlocks)."""
    for name in sorted(set(names)):
        await s.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"{customer_id}|{name}"})
