"""Process-pool pricing gives exactly the same results as inline pricing, and survives a worker crash."""

from __future__ import annotations

import os
import random
import signal

import pytest

from app.domain.matcher import compile_ruleset
from app.domain.pricing import price_cart
from app.domain.schemas import Cart, PricingContext, RuleSetDefinition
from app.observability import metrics
from app.services.pricer import Pricer
from harness.data_generator import generate_cart, generate_rules, golden_pack

BUDGET = 100_000


@pytest.fixture
async def pool_pricer():
    pricer = Pricer(workers=2, node_budget=BUDGET)
    await pricer.start()
    try:
        yield pricer
    finally:
        await pricer.stop()


async def test_pool_matches_inline_on_golden_pack(pool_pricer: Pricer):
    for case in golden_pack():
        compiled = compile_ruleset(1, 1, RuleSetDefinition.model_validate({"rules": case.rules}))
        cart = Cart.model_validate({"lines": case.lines})
        ctx = PricingContext(
            customer_id=case.customer_id, visit_count=case.visit_count, redeemed_rule_ids=case.redeemed
        )
        assert await pool_pricer.price(compiled, cart, ctx) == price_cart(compiled, cart, ctx, BUDGET), case.name


async def test_pool_matches_inline_on_500_rule_carts_and_bulk(pool_pricer: Pricer):
    rules = generate_rules(500)
    compiled = compile_ruleset(7, 3, RuleSetDefinition.model_validate({"rules": rules}))
    rng = random.Random(5)
    items = [(Cart.model_validate({"lines": generate_cart(rng, 30, rules)}), PricingContext()) for _ in range(60)]
    expected = [price_cart(compiled, c, x, BUDGET) for c, x in items]
    assert [await pool_pricer.price(compiled, c, x) for c, x in items[:10]] == expected[:10]
    assert await pool_pricer.price_many(compiled, items, chunk=7) == expected


async def test_same_version_number_with_different_rules_never_hits_a_stale_worker_cache(pool_pricer: Pricer):
    cart = Cart.model_validate({"lines": [{"line_id": "1", "sku": "A", "unit_price_cents": 1000, "quantity": 1}]})
    for bps, expected in ((1000, 900), (2000, 800)):
        rules = [{"id": "p", "type": "ITEM_PERCENT", "target_skus": ["A"], "percent_bps": bps}]
        compiled = compile_ruleset(1, 1, RuleSetDefinition.model_validate({"rules": rules}))
        for _ in range(4):  # reach both workers
            assert (await pool_pricer.price(compiled, cart, PricingContext())).final_total_cents == expected


async def test_pool_recovers_after_a_worker_is_killed(pool_pricer: Pricer):
    rules = [{"id": "p", "type": "ITEM_PERCENT", "target_skus": ["A"], "percent_bps": 1000}]
    compiled = compile_ruleset(1, 1, RuleSetDefinition.model_validate({"rules": rules}))
    cart = Cart.model_validate({"lines": [{"line_id": "1", "sku": "A", "unit_price_cents": 1000, "quantity": 1}]})
    assert (await pool_pricer.price(compiled, cart, PricingContext())).final_total_cents == 900

    before = metrics.PRICING_POOL_RESTARTS._value.get()
    pid = next(iter(pool_pricer._pool._processes))  # noqa: SLF001
    os.kill(pid, signal.SIGKILL)

    for _ in range(3):
        assert (await pool_pricer.price(compiled, cart, PricingContext())).final_total_cents == 900
    assert metrics.PRICING_POOL_RESTARTS._value.get() == before + 1
