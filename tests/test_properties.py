"""Hypothesis property tests: exact-sum allocation, determinism, monotonicity, optimality."""

from __future__ import annotations

import itertools
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.domain.matcher import compile_ruleset
from app.domain.money import allocate_largest_remainder
from app.domain.schemas import Cart, PricingContext, RuleSetDefinition
from app.services.pricing_service import price_cart
from harness.data_generator import (
    bundle,
    bxgy,
    cat_fixed,
    cat_pct,
    item_fixed,
    item_pct,
    nth_visit,
    threshold,
)
from harness.invariant_checker import check_price_result

SETTINGS = settings(max_examples=500, deadline=None, suppress_health_check=[HealthCheck.too_slow])

SKUS = ["A", "B", "C", "D"]
CATS = ["x", "y"]


# --------------------------------------------------------------------------- allocation


@SETTINGS
@given(
    weights=st.lists(st.integers(min_value=0, max_value=1_000_000), min_size=1, max_size=40),
    data=st.data(),
)
def test_largest_remainder_exact_sum_and_bounds(weights: list[int], data: st.DataObject):
    total = data.draw(st.integers(min_value=0, max_value=sum(weights)))
    shares = allocate_largest_remainder(total, weights)
    assert sum(shares) == total
    assert all(0 <= s <= w for s, w in zip(shares, weights, strict=True))
    if sum(weights):  # each share is within one cent of its exact proportional share
        for s, w in zip(shares, weights, strict=True):
            assert abs(s * sum(weights) - total * w) < sum(weights)
    assert shares == allocate_largest_remainder(total, weights)


def test_largest_remainder_spec_example():
    assert allocate_largest_remainder(1000, [1000, 1000, 1000]) == [333, 333, 334]
    assert allocate_largest_remainder(1, [5, 5]) == [0, 1]  # ties go to the last index


# --------------------------------------------------------------------------- strategies


@st.composite
def carts(draw, max_lines: int = 4) -> list[dict[str, Any]]:
    n = draw(st.integers(1, max_lines))
    out = []
    for i in range(n):
        out.append(
            {
                "line_id": f"L{i}",
                "sku": draw(st.sampled_from(SKUS)),
                "category": draw(st.sampled_from(CATS)),
                "unit_price_cents": draw(st.integers(0, 5000)),
                "quantity": draw(st.integers(1, 3)),
            }
        )
    return out


@st.composite
def rules(draw, rid: str) -> dict[str, Any]:
    kw: dict[str, Any] = {
        "priority": draw(st.integers(0, 3)),
        "exclusivity_group": draw(st.sampled_from([None, None, "g1", "g2"])),
    }
    kind = draw(st.sampled_from(["ip", "if", "cp", "cf", "bxgy", "bundle", "thr", "nth"]))
    if kind in ("ip", "if", "cp", "cf"):
        kw["stackable"] = draw(st.booleans())
    if kind == "ip":
        return item_pct(
            rid,
            draw(st.lists(st.sampled_from(SKUS), min_size=1, max_size=2, unique=True)),
            draw(st.integers(100, 10_000)),
            **kw,
        )
    if kind == "if":
        return item_fixed(rid, [draw(st.sampled_from(SKUS))], draw(st.integers(1, 2000)), **kw)
    if kind == "cp":
        return cat_pct(rid, [draw(st.sampled_from(CATS))], draw(st.integers(100, 10_000)), **kw)
    if kind == "cf":
        return cat_fixed(rid, [draw(st.sampled_from(CATS))], draw(st.integers(1, 2000)), **kw)
    if kind == "bxgy":
        return bxgy(
            rid,
            [draw(st.sampled_from(SKUS))],
            draw(st.integers(1, 2)),
            [draw(st.sampled_from(SKUS))],
            draw(st.integers(1, 2)),
            draw(st.sampled_from([5000, 10_000])),
            **kw,
        )
    if kind == "bundle":
        skus = draw(st.lists(st.sampled_from(SKUS), min_size=1, max_size=3, unique=True))
        return bundle(rid, {s: draw(st.integers(1, 2)) for s in skus}, draw(st.integers(0, 8000)), **kw)
    if kind == "thr":
        return threshold(rid, draw(st.integers(0, 12_000)), cents=draw(st.integers(1, 3000)), **kw)
    return nth_visit(rid, 2, bps=draw(st.integers(100, 5000)), **kw)


@st.composite
def rulesets(draw, max_rules: int = 5) -> list[dict[str, Any]]:
    n = draw(st.integers(0, max_rules))
    return [draw(rules(f"r{i}")) for i in range(n)]


def price(rule_list: list[dict[str, Any]], lines: list[dict[str, Any]], budget: int = 2_000_000):
    compiled = compile_ruleset(1, 1, RuleSetDefinition.model_validate({"rules": rule_list}))
    return price_cart(
        compiled, Cart.model_validate({"lines": lines}), PricingContext(customer_id="c", visit_count=2), budget
    )


# --------------------------------------------------------------------------- properties


@SETTINGS
@given(rule_list=rulesets(), lines=carts())
def test_pricing_invariants_and_determinism(rule_list, lines):
    first = price(rule_list, lines)
    assert check_price_result(lines, first) == []
    assert first.discount_cents == sum(ln.allocated_discount_cents for ln in first.lines)
    assert first == price(rule_list, lines)
    # Rule order in the request is irrelevant.
    assert first == price(list(reversed(rule_list)), lines)


@SETTINGS
@given(rule_list=rulesets(), extra=rules("extra"), lines=carts())
def test_adding_a_promo_never_increases_the_total(rule_list, extra, lines):
    before = price(rule_list, lines)
    after = price([*rule_list, extra], lines)
    assert not before.trace.search.budget_exhausted
    assert after.final_total_cents <= before.final_total_cents


# --------------------------------------------------------------------------- optimality oracle


def _oracle_best_saving(rule_list: list[dict[str, Any]], lines: list[dict[str, Any]]) -> int:
    """Independent brute force over explicit units for item rules, bundles and exclusivity groups."""
    units = [(ln["sku"], ln["unit_price_cents"]) for ln in lines for _ in range(ln["quantity"])]
    apps: list[tuple[str, str | None, frozenset[int], int]] = []
    for r in rule_list:
        grp = r.get("exclusivity_group")
        if r["type"] in ("ITEM_PERCENT", "ITEM_FIXED"):
            for i, (sku, price_) in enumerate(units):
                if sku in r["target_skus"]:
                    s = price_ * r["percent_bps"] // 10_000 if r["type"] == "ITEM_PERCENT" else r["amount_cents"]
                    s = min(s, price_)
                    if s > 0:
                        apps.append((r["id"], grp, frozenset([i]), s))
        else:  # BUNDLE_PRICE
            need = r["required_items"]
            picks = []
            for sku, q in sorted(need.items()):
                idx = [i for i, (u_sku, _) in enumerate(units) if u_sku == sku]
                picks.append(list(itertools.combinations(idx, q)))
            for combo in itertools.product(*picks):
                members = frozenset(i for part in combo for i in part)
                saving = sum(units[i][1] for i in members) - r["bundle_price_cents"]
                if saving > 0 and len(members) == sum(need.values()):
                    apps.append((r["id"], grp, members, saving))

    best = 0

    def rec(pos: int, used: frozenset[int], owners: dict[str, str], total: int) -> None:
        nonlocal best
        best = max(best, total)
        for k in range(pos, len(apps)):
            rid, grp, members, saving = apps[k]
            if members & used:
                continue
            if grp and owners.get(grp, rid) != rid:
                continue
            rec(k + 1, used | members, {**owners, **({grp: rid} if grp else {})}, total + saving)

    rec(0, frozenset(), {}, 0)
    return best


@st.composite
def oracle_rules(draw) -> list[dict[str, Any]]:
    out = []
    for i in range(draw(st.integers(1, 4))):
        grp = draw(st.sampled_from([None, None, "g1"]))
        kind = draw(st.sampled_from(["ip", "if", "bundle"]))
        if kind == "ip":
            out.append(
                item_pct(f"r{i}", [draw(st.sampled_from(SKUS))], draw(st.integers(500, 10_000)), exclusivity_group=grp)
            )
        elif kind == "if":
            out.append(
                item_fixed(f"r{i}", [draw(st.sampled_from(SKUS))], draw(st.integers(1, 1500)), exclusivity_group=grp)
            )
        else:
            skus = draw(st.lists(st.sampled_from(SKUS), min_size=2, max_size=3, unique=True))
            out.append(bundle(f"r{i}", {s: 1 for s in skus}, draw(st.integers(0, 6000)), exclusivity_group=grp))
    return out


@st.composite
def oracle_carts(draw) -> list[dict[str, Any]]:
    skus = draw(st.lists(st.sampled_from(SKUS), min_size=1, max_size=4, unique=True))
    return [
        {
            "line_id": f"L{i}",
            "sku": s,
            "category": "",
            "unit_price_cents": draw(st.integers(100, 4000)),
            "quantity": draw(st.integers(1, 2)),
        }
        for i, s in enumerate(skus)
    ]


@SETTINGS
@given(rule_list=oracle_rules(), lines=oracle_carts())
def test_solver_matches_brute_force_optimum(rule_list, lines):
    result = price(rule_list, lines)
    assert result.discount_cents == _oracle_best_saving(rule_list, lines)


@SETTINGS
@given(total=st.integers(0, 10**9), parts=st.integers(1, 50))
def test_split_evenly_matches_largest_remainder_with_equal_weights(total, parts):
    from app.domain.money import split_evenly

    shares = split_evenly(total, parts)
    assert sum(shares) == total and max(shares) - min(shares) <= 1
    assert shares == allocate_largest_remainder(total, [total + 1] * parts) if total else shares == [0] * parts


def _bxgy_oracle_floor(rule_list: list[dict[str, Any]], lines: list[dict[str, Any]]) -> int:
    """Brute force with a stricter rule than the solver (the discounted units must be the cheapest
    get-eligible units in the whole cart), so the solver must do at least as well."""
    units = [(ln["sku"], ln["unit_price_cents"]) for ln in lines for _ in range(ln["quantity"])]
    apps: list[tuple[frozenset[int], int]] = []
    for r in rule_list:
        for buy in itertools.combinations(range(len(units)), r["buy_qty"]):
            if not all(units[i][0] in r["buy_skus"] for i in buy):
                continue
            rest = [i for i in range(len(units)) if i not in buy and units[i][0] in r["get_skus"]]
            cheapest = sorted(units[i][1] for i in rest)[: r["get_qty"]]
            for get in itertools.combinations(rest, r["get_qty"]):
                if sorted(units[i][1] for i in get) != cheapest:
                    continue
                top = max(units[i][1] for i in get)
                if any(units[i][0] in r["get_skus"] and units[i][1] < top for i in buy):
                    continue
                saving = sum(units[i][1] * r["discount_percent_bps"] // 10_000 for i in get)
                if saving > 0:
                    apps.append((frozenset(buy) | frozenset(get), saving))
    best = 0

    def rec(pos: int, used: frozenset[int], total: int) -> None:
        nonlocal best
        best = max(best, total)
        for k in range(pos, len(apps)):
            if not apps[k][0] & used:
                rec(k + 1, used | apps[k][0], total + apps[k][1])

    rec(0, frozenset(), 0)
    return best


@st.composite
def bxgy_rules(draw) -> list[dict[str, Any]]:
    return [
        bxgy(
            f"r{i}",
            draw(st.lists(st.sampled_from(SKUS), min_size=1, max_size=2, unique=True)),
            draw(st.integers(1, 2)),
            draw(st.lists(st.sampled_from(SKUS), min_size=1, max_size=2, unique=True)),
            draw(st.integers(1, 2)),
            draw(st.sampled_from([5000, 10_000])),
        )
        for i in range(draw(st.integers(1, 2)))
    ]


@SETTINGS
@given(rule_list=bxgy_rules(), lines=oracle_carts())
def test_bxgy_solver_is_at_least_as_good_as_strict_brute_force(rule_list, lines):
    assert price(rule_list, lines).discount_cents >= _bxgy_oracle_floor(rule_list, lines)
