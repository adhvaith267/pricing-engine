"""40 hand-computed carts, 10 of them adversarial for greedy pricing."""

from __future__ import annotations

import pytest

from app.domain.matcher import compile_ruleset
from app.domain.schemas import Cart, PricingContext, RuleSetDefinition
from app.services.pricing_service import price_cart
from harness.data_generator import GoldenCase, golden_pack
from harness.invariant_checker import check_price_result

CASES = golden_pack()


def run(case: GoldenCase, rules: list[dict] | None = None):
    compiled = compile_ruleset(1, 1, RuleSetDefinition.model_validate({"rules": rules or case.rules}))
    ctx = PricingContext(customer_id=case.customer_id, visit_count=case.visit_count, redeemed_rule_ids=case.redeemed)
    return price_cart(compiled, Cart.model_validate({"lines": case.lines}), ctx)


def test_pack_shape():
    assert len(CASES) == 40
    assert sum(c.adversarial for c in CASES) == 10
    assert len({c.name for c in CASES}) == 40


@pytest.mark.parametrize("case", CASES, ids=[c.name for c in CASES])
def test_golden_cart(case: GoldenCase):
    result = run(case)
    assert result.final_total_cents == case.expected_final, case.note
    assert check_price_result(case.lines, result) == []
    applied = {a.rule_id for a in result.trace.applied}
    if case.expected_applied is not None:
        assert applied == case.expected_applied, case.note
    rejected = {r.rule_id: r.reason for r in result.trace.rejected}
    for rid, reason in case.expected_rejected.items():
        assert rejected.get(rid) == reason, f"{rid}: {rejected}"
    assert not (applied & rejected.keys())
    assert not result.trace.search.budget_exhausted


@pytest.mark.parametrize("case", [c for c in CASES if c.adversarial], ids=lambda c: c.name)
def test_adversarial_beats_greedy(case: GoldenCase):
    """The solver must strictly beat the biggest-standalone-saving-first stack."""
    assert case.greedy_final is not None
    assert run(case).final_total_cents < case.greedy_final

    # And every single rule on its own is worse than the optimal stack.
    for rule in case.rules:
        alone = run(case, [rule])
        assert alone.final_total_cents >= case.expected_final


@pytest.mark.parametrize("case", [c for c in CASES if c.adversarial], ids=lambda c: c.name)
def test_optimal_stack_saves_more_than_any_single_rule(case: GoldenCase):
    """Confirms the carts really are adversarial: no single rule (the greedy first pick) reaches the optimum."""
    best_single = max(run(case, [r]).discount_cents for r in case.rules)
    assert run(case).discount_cents > best_single


def test_tie_breaking_is_stable_across_1000_runs():
    tie = next(c for c in CASES if c.name == "G28_tie_lexicographic_id")
    outcomes = {
        (r.final_total_cents, tuple(a.rule_id for a in r.trace.applied), r.trace.search.nodes_explored)
        for r in (run(tie) for _ in range(1000))
    }
    assert len(outcomes) == 1

    fewer = next(c for c in CASES if c.name == "G27_tie_fewer_rules")
    assert len({tuple(a.rule_id for a in run(fewer).trace.applied) for _ in range(1000)}) == 1


def test_rule_order_in_request_does_not_change_the_result():
    case = next(c for c in CASES if c.name == "G26_tie_priority")
    forward = run(case)
    backward = run(case, list(reversed(case.rules)))
    assert forward == backward


def test_search_budget_returns_best_so_far():
    case = next(c for c in CASES if c.name == "A04_overlapping_bundles")
    compiled = compile_ruleset(1, 1, RuleSetDefinition.model_validate({"rules": case.rules}))
    cart = Cart.model_validate({"lines": case.lines})
    tiny = price_cart(compiled, cart, PricingContext(), node_budget=1)
    assert tiny.trace.search.budget_exhausted
    assert tiny.final_total_cents <= tiny.subtotal_cents  # still a valid, well-formed quote
    assert check_price_result(case.lines, tiny) == []
