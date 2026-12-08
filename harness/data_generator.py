"""Deterministic data for tests and load runs: rule builders, the 40-cart golden pack,
a 500-rule ruleset and 30-line carts.

Every golden expectation is hand-computed (see the ``note`` on each case) in integer cents.
"""

from __future__ import annotations

import json
import random
import sys
from dataclasses import dataclass, field
from typing import Any

# --------------------------------------------------------------------------- builders


def line(line_id: str, sku: str, price: int, qty: int = 1, cat: str = "") -> dict[str, Any]:
    return {"line_id": line_id, "sku": sku, "category": cat, "unit_price_cents": price, "quantity": qty}


def _rule(rid: str, rtype: str, **kw: Any) -> dict[str, Any]:
    return {"id": rid, "type": rtype, **kw}


def item_pct(rid: str, skus: list[str], bps: int, **kw: Any) -> dict[str, Any]:
    return _rule(rid, "ITEM_PERCENT", target_skus=skus, percent_bps=bps, **kw)


def item_fixed(rid: str, skus: list[str], cents: int, **kw: Any) -> dict[str, Any]:
    return _rule(rid, "ITEM_FIXED", target_skus=skus, amount_cents=cents, **kw)


def cat_pct(rid: str, cats: list[str], bps: int, **kw: Any) -> dict[str, Any]:
    return _rule(rid, "CATEGORY_PERCENT", target_categories=cats, percent_bps=bps, **kw)


def cat_fixed(rid: str, cats: list[str], cents: int, **kw: Any) -> dict[str, Any]:
    return _rule(rid, "CATEGORY_FIXED", target_categories=cats, amount_cents=cents, **kw)


def bxgy(rid: str, buy: list[str], buy_qty: int, get: list[str], get_qty: int, bps: int = 10_000, **kw: Any):
    return _rule(
        rid, "BUY_X_GET_Y", buy_skus=buy, buy_qty=buy_qty, get_skus=get, get_qty=get_qty, discount_percent_bps=bps, **kw
    )


def bundle(rid: str, items: dict[str, int], price: int, **kw: Any) -> dict[str, Any]:
    return _rule(rid, "BUNDLE_PRICE", required_items=items, bundle_price_cents=price, **kw)


def threshold(rid: str, min_spend: int, cents: int | None = None, bps: int | None = None, **kw: Any):
    extra = {"discount_cents": cents} if cents is not None else {"percent_bps": bps}
    return _rule(rid, "ORDER_THRESHOLD", min_spend_cents=min_spend, **extra, **kw)


def nth_visit(rid: str, nth: int, cents: int | None = None, bps: int | None = None, **kw: Any):
    extra = {"discount_cents": cents} if cents is not None else {"percent_bps": bps}
    return _rule(rid, "NTH_VISIT_IN_MONTH", nth_visit=nth, **extra, **kw)


# --------------------------------------------------------------------------- golden pack


@dataclass
class GoldenCase:
    name: str
    rules: list[dict[str, Any]]
    lines: list[dict[str, Any]]
    expected_final: int
    note: str
    expected_applied: set[str] | None = None
    expected_rejected: dict[str, str] = field(default_factory=dict)
    customer_id: str | None = None
    visit_count: int | None = None
    redeemed: tuple[str, ...] = ()
    adversarial: bool = False
    greedy_final: int | None = None  # what "apply the biggest standalone saving first" yields


def golden_pack() -> list[GoldenCase]:
    c: list[GoldenCase] = []
    add = c.append

    add(
        GoldenCase(
            "G01_item_percent",
            [item_pct("r", ["A"], 4000)],
            [line("1", "A", 2000, 2)],
            2400,
            "2 x 2000, 40% = 800 each -> 4000-1600",
            {"r"},
        )
    )
    add(
        GoldenCase(
            "G02_item_fixed", [item_fixed("r", ["B"], 200)], [line("1", "B", 1500, 3)], 3900, "3 x 200 off 4500", {"r"}
        )
    )
    add(
        GoldenCase(
            "G03_item_fixed_capped_at_price",
            [item_fixed("r", ["C"], 200)],
            [line("1", "C", 150, 2)],
            0,
            "saving per unit capped at the 150 unit price",
            {"r"},
        )
    )
    add(
        GoldenCase(
            "G04_category_percent",
            [cat_pct("r", ["toys"], 1000)],
            [line("1", "x", 1000, 1, "toys"), line("2", "y", 2000, 1, "toys"), line("3", "z", 500, 1, "food")],
            3200,
            "10% of 1000 + 10% of 2000 = 300 off 3500",
            {"r"},
        )
    )
    add(
        GoldenCase(
            "G05_category_fixed",
            [cat_fixed("r", ["toys"], 150)],
            [line("1", "x", 1000, 1, "toys"), line("2", "y", 2000, 1, "toys"), line("3", "z", 500, 1, "food")],
            3200,
            "150 off each of 2 toy units = 300 off 3500",
            {"r"},
        )
    )
    add(
        GoldenCase(
            "G06_bxgy_basic",
            [bxgy("r", ["shirt"], 2, ["cap"], 1)],
            [line("1", "shirt", 2000, 2), line("2", "cap", 1000)],
            4000,
            "cap free: 5000-1000",
            {"r"},
        )
    )
    add(
        GoldenCase(
            "G07_bxgy_repeats",
            [bxgy("r", ["A"], 1, ["A"], 1, 5000)],
            [line("1", "A", 1000, 4)],
            3000,
            "two applications, each 50% of 1000 = 500",
            {"r"},
        )
    )
    add(
        GoldenCase(
            "G08_bxgy_cheapest_is_free",
            [bxgy("r", ["t"], 2, ["t"], 1)],
            [line("1", "t", 3000), line("2", "t", 2000), line("3", "t", 1000)],
            5000,
            "buy 2 get 1 free: the cheapest (1000) is the free unit",
            {"r"},
        )
    )
    add(
        GoldenCase(
            "G09_bxgy_partial_percent",
            [bxgy("r", ["shirt"], 1, ["cap"], 1, 5000)],
            [line("1", "shirt", 2000), line("2", "cap", 1000)],
            2500,
            "50% of cap = 500",
            {"r"},
        )
    )
    add(
        GoldenCase(
            "G10_bxgy_insufficient_units",
            [bxgy("r", ["shirt"], 2, ["cap"], 1)],
            [line("1", "shirt", 2000), line("2", "cap", 1000)],
            3000,
            "only 1 shirt",
            set(),
            {"r": "insufficient_units"},
        )
    )
    add(
        GoldenCase(
            "G11_bundle",
            [bundle("r", {"shirt": 1, "hat": 1}, 3000)],
            [line("1", "shirt", 2000), line("2", "hat", 2000)],
            3000,
            "4000 -> 3000",
            {"r"},
        )
    )
    add(
        GoldenCase(
            "G12_bundle_repeats",
            [bundle("r", {"A": 2, "B": 1}, 2500)],
            [line("1", "A", 1500, 4), line("2", "B", 1000, 2)],
            5000,
            "2 bundles, each 4000 -> 2500: 8000-3000",
            {"r"},
        )
    )
    add(
        GoldenCase(
            "G13_bundle_not_a_saving",
            [bundle("r", {"A": 1, "B": 1}, 5000)],
            [line("1", "A", 2000), line("2", "B", 2000)],
            4000,
            "bundle price above item sum",
            set(),
            {"r": "insufficient_units"},
        )
    )
    add(
        GoldenCase(
            "G14_threshold_fixed_boundary",
            [threshold("r", 5000, cents=500)],
            [line("1", "A", 2500, 2)],
            4500,
            "subtotal == min_spend qualifies",
            {"r"},
        )
    )
    add(
        GoldenCase(
            "G15_threshold_percent",
            [threshold("r", 5000, bps=1000)],
            [line("1", "A", 5000, 2)],
            9000,
            "10% of 10000",
            {"r"},
        )
    )
    add(
        GoldenCase(
            "G16_threshold_not_met",
            [threshold("r", 5000, cents=500)],
            [line("1", "A", 4999)],
            4999,
            "one cent short",
            set(),
            {"r": "threshold_not_met"},
        )
    )
    add(
        GoldenCase(
            "G17_threshold_evaluated_post_item",
            [item_pct("i", ["X"], 2000), threshold("t", 10000, cents=1500)],
            [line("1", "X", 6000), line("2", "Y", 4000)],
            8500,
            "item rule drops subtotal to 8800 (<10000) so threshold would fail: take threshold only",
            {"t"},
            {"i": "worse_total"},
        )
    )
    add(
        GoldenCase(
            "G18_item_then_threshold",
            [item_pct("i", ["A"], 1000), threshold("t", 14000, cents=1000)],
            [line("1", "A", 8000), line("2", "B", 7000)],
            13200,
            "post-item subtotal 14200 >= 14000: 800 + 1000 off 15000",
            {"i", "t"},
        )
    )
    add(
        GoldenCase(
            "G19_nth_visit_match",
            [nth_visit("r", 3, bps=1000)],
            [line("1", "A", 5000)],
            4500,
            "3rd visit, 10%",
            {"r"},
            customer_id="c1",
            visit_count=3,
        )
    )
    add(
        GoldenCase(
            "G20_nth_visit_mismatch",
            [nth_visit("r", 3, bps=1000)],
            [line("1", "A", 5000)],
            5000,
            "2nd visit",
            set(),
            {"r": "visit_count_mismatch"},
            customer_id="c1",
            visit_count=2,
        )
    )
    add(
        GoldenCase(
            "G21_once_per_30_available",
            [item_pct("r", ["A"], 5000, once_per_30_days=True)],
            [line("1", "A", 2000)],
            1000,
            "50% once-per-30 promo available",
            {"r"},
            customer_id="c1",
        )
    )
    add(
        GoldenCase(
            "G22_once_per_30_already_redeemed",
            [item_pct("once", ["A"], 5000, once_per_30_days=True), item_pct("alt", ["A"], 1000)],
            [line("1", "A", 2000)],
            1800,
            "fallback to the 10% rule",
            {"alt"},
            {"once": "already_redeemed_30d"},
            customer_id="c1",
            redeemed=("once",),
        )
    )
    add(
        GoldenCase(
            "G23_exclusivity_group",
            [item_pct("gA", ["A"], 2000, exclusivity_group="G"), item_pct("gB", ["B"], 3000, exclusivity_group="G")],
            [line("1", "A", 2000, 2), line("2", "B", 1000)],
            4200,
            "gA saves 800, gB 300; only one of group G",
            {"gA"},
            {"gB": "exclusive_with:gA"},
        )
    )
    add(
        GoldenCase(
            "G24_stackable_rules_add_up",
            [
                item_pct("ns", ["A"], 2000),
                item_pct("st1", ["A"], 1000, stackable=True),
                item_fixed("st2", ["A"], 100, stackable=True),
            ],
            [line("1", "A", 2000)],
            1300,
            "400 + 200 + 100",
            {"ns", "st1", "st2"},
        )
    )
    add(
        GoldenCase(
            "G25_non_stackable_best_only",
            [item_pct("a", ["A"], 2000), item_fixed("b", ["A"], 300)],
            [line("1", "A", 2000)],
            1600,
            "only the better of 400/300",
            {"a"},
            {"b": "worse_total"},
        )
    )
    add(
        GoldenCase(
            "G26_tie_priority",
            [item_pct("a", ["A"], 1000, priority=1), item_fixed("b", ["A"], 200, priority=5)],
            [line("1", "A", 2000)],
            1800,
            "equal 200 saving: higher priority wins",
            {"b"},
        )
    )
    add(
        GoldenCase(
            "G27_tie_fewer_rules",
            [bundle("big", {"A": 1, "B": 1}, 3600), item_pct("ra", ["A"], 1000), item_pct("rb", ["B"], 1000)],
            [line("1", "A", 2000), line("2", "B", 2000)],
            3600,
            "400 either way: fewer rules wins",
            {"big"},
        )
    )
    add(
        GoldenCase(
            "G28_tie_lexicographic_id",
            [item_fixed("q", ["A"], 200), item_fixed("p", ["A"], 200)],
            [line("1", "A", 2000)],
            1800,
            "same saving and priority: smaller id wins",
            {"p"},
        )
    )
    add(
        GoldenCase(
            "G29_largest_remainder_split",
            [threshold("r", 3000, cents=1000)],
            [line("1", "A", 1000), line("2", "B", 1000), line("3", "C", 1000)],
            2000,
            "1000 over 3x1000 -> 333/333/334",
            {"r"},
        )
    )
    add(
        GoldenCase(
            "G30_bxgy_across_lines",
            [bxgy("r", ["A"], 1, ["A"], 1)],
            [line("1", "A", 1000, 2), line("2", "A", 1000)],
            2000,
            "3 units, one application",
            {"r"},
        )
    )

    # ---- adversarial: the best single standalone saving is the wrong first move ---------------
    add(
        GoldenCase(
            "A01_bundle_vs_two_item_discounts",
            [bundle("bun", {"shirt": 1, "hat": 1}, 3000), item_pct("s", ["shirt"], 3500), item_pct("h", ["hat"], 3500)],
            [line("1", "shirt", 2000), line("2", "hat", 2000)],
            2600,
            "bundle saves 1000 but 700+700 beats it",
            {"s", "h"},
            adversarial=True,
            greedy_final=3000,
        )
    )
    add(
        GoldenCase(
            "A02_bxgy_cap_free_vs_shirt_and_cap_discounts",
            [
                bxgy("free_cap", ["shirt"], 2, ["cap"], 1),
                item_pct("shirts40", ["shirt"], 4000),
                item_pct("cap50", ["cap"], 5000),
            ],
            [line("1", "shirt", 2000, 2), line("2", "cap", 3000)],
            3900,
            "BXGY saves 3000 (biggest) but 1600+1500 beats it",
            {"shirts40", "cap50"},
            adversarial=True,
            greedy_final=4000,
        )
    )
    add(
        GoldenCase(
            "A03_exclusivity_tradeoff",
            [
                item_pct("e1", ["A"], 4000, exclusivity_group="G"),
                item_pct("e2", ["B"], 5000, exclusivity_group="G"),
                item_pct("f", ["A"], 3000),
            ],
            [line("1", "A", 3000), line("2", "B", 2000)],
            3100,
            "e1 (1200) blocks e2 (1000); e2+f = 1900 wins",
            {"e2", "f"},
            {"e1": "exclusive_with:e2"},
            adversarial=True,
            greedy_final=3800,
        )
    )
    add(
        GoldenCase(
            "A04_overlapping_bundles",
            [
                bundle("x", {"A": 1, "B": 1}, 1400),
                bundle("y", {"C": 1, "D": 1}, 1400),
                bundle("z", {"B": 1, "C": 1}, 1200),
            ],
            [line("1", "A", 1000), line("2", "B", 1000), line("3", "C", 1000), line("4", "D", 1000)],
            2800,
            "z saves 800 but x+y saves 1200",
            {"x", "y"},
            adversarial=True,
            greedy_final=3200,
        )
    )
    add(
        GoldenCase(
            "A05_bxgy_leftover_vs_category_percent",
            [bxgy("b2g1", ["tee"], 2, ["tee"], 1), cat_pct("c30", ["tops"], 3000)],
            [line("1", "tee", 3000, 4, "tops")],
            8100,
            "category 30% = 3600 standalone, but b2g1 (3000) + 30% on the 4th tee (900) = 3900",
            {"b2g1", "c30"},
            adversarial=True,
            greedy_final=8400,
        )
    )
    add(
        GoldenCase(
            "A06_bundle_repeats_vs_item_discounts",
            [bundle("bun", {"shirt": 1, "hat": 1}, 3000), item_pct("s", ["shirt"], 3500), item_pct("h", ["hat"], 3500)],
            [line("1", "shirt", 2000, 2), line("2", "hat", 2000, 2)],
            5200,
            "two bundles save 2000; item discounts save 2800",
            {"s", "h"},
            adversarial=True,
            greedy_final=6000,
        )
    )
    add(
        GoldenCase(
            "A07_bxgy_vs_bundle_vs_items",
            [
                bxgy("free_hat", ["shirt"], 2, ["hat"], 1),
                bundle("bun", {"shirt": 1, "hat": 1}, 3000),
                item_pct("s", ["shirt"], 3500),
                item_pct("h", ["hat"], 3500),
            ],
            [line("1", "shirt", 2000, 2), line("2", "hat", 2000)],
            3900,
            "BXGY 2000 is biggest alone; item discounts 1400+700 = 2100",
            {"s", "h"},
            adversarial=True,
            greedy_final=4000,
        )
    )
    add(
        GoldenCase(
            "A08_exclusivity_tradeoff_qty2",
            [
                item_pct("e1", ["A"], 4000, exclusivity_group="G"),
                item_pct("e2", ["B"], 5000, exclusivity_group="G"),
                item_pct("f", ["A"], 3000),
            ],
            [line("1", "A", 3000, 2), line("2", "B", 2000, 2)],
            6200,
            "e1 = 2400 blocks e2 (2000) + f (1800) = 3800",
            {"e2", "f"},
            adversarial=True,
            greedy_final=7600,
        )
    )
    add(
        GoldenCase(
            "A09_three_way_bundle_vs_item_discounts",
            [
                bundle("bun", {"shirt": 1, "hat": 1, "sock": 1}, 3500),
                item_pct("s", ["shirt"], 3500),
                item_pct("h", ["hat"], 3500),
                item_pct("k", ["sock"], 3500),
            ],
            [line("1", "shirt", 2000), line("2", "hat", 2000), line("3", "sock", 1000)],
            3250,
            "bundle 1500 vs 700+700+350 = 1750",
            {"s", "h", "k"},
            adversarial=True,
            greedy_final=3500,
        )
    )
    add(
        GoldenCase(
            "A10_bxgy_vs_fixed_discounts",
            [
                bxgy("free_cap", ["shirt"], 2, ["cap"], 1),
                item_fixed("sf", ["shirt"], 1000),
                item_fixed("cf", ["cap"], 1500),
            ],
            [line("1", "shirt", 3000, 2), line("2", "cap", 2500)],
            5000,
            "BXGY 2500 vs 2x1000 + 1500 = 3500",
            {"sf", "cf"},
            adversarial=True,
            greedy_final=6000,
        )
    )
    assert len(c) == 40 and sum(g.adversarial for g in c) == 10
    return c


# --------------------------------------------------------------------------- bulk data

CATEGORIES = [f"cat{i:03d}" for i in range(100)]
SKUS = [f"sku{i:04d}" for i in range(1000)]


def catalog(seed: int = 7) -> dict[str, tuple[str, int]]:
    """sku -> (category, price_cents); fixed per seed so carts price consistently."""
    rng = random.Random(seed)
    return {sku: (CATEGORIES[i % len(CATEGORIES)], rng.choice(range(299, 9999, 50))) for i, sku in enumerate(SKUS)}


def generate_rules(n: int = 500, seed: int = 11) -> list[dict[str, Any]]:
    """A realistic mix of every rule type; ~25% sit in one of 20 exclusivity groups."""
    rng = random.Random(seed)
    cat = catalog()
    plan = (
        ["ITEM_PERCENT"] * 28
        + ["ITEM_FIXED"] * 16
        + ["CATEGORY_PERCENT"] * 10
        + ["CATEGORY_FIXED"] * 8
        + ["BUY_X_GET_Y"] * 14
        + ["BUNDLE_PRICE"] * 14
        + ["ORDER_THRESHOLD"] * 5
        + ["NTH_VISIT_IN_MONTH"] * 2
    )  # weights sum to 97 -> scaled to n
    rules: list[dict[str, Any]] = []
    for i in range(n):
        t = plan[i % len(plan)] if i < len(plan) * (n // len(plan)) else rng.choice(plan)
        rid = f"R{i:04d}"
        common: dict[str, Any] = {
            "name": f"rule {i}",
            "priority": rng.randint(0, 9),
            "stackable": rng.random() < 0.08 and t.startswith(("ITEM", "CATEGORY")),
            "once_per_30_days": rng.random() < 0.03,
        }
        if rng.random() < 0.25:
            common["exclusivity_group"] = f"grp{rng.randint(0, 19)}"
        sku = rng.choice(SKUS)
        if t == "ITEM_PERCENT":
            rules.append(
                _rule(
                    rid,
                    t,
                    target_skus=rng.sample(SKUS, 2),
                    percent_bps=rng.choice([500, 1000, 1500, 2000, 3000, 4000]),
                    **common,
                )
            )
        elif t == "ITEM_FIXED":
            rules.append(_rule(rid, t, target_skus=[sku], amount_cents=rng.choice([100, 200, 300, 500]), **common))
        elif t == "CATEGORY_PERCENT":
            rules.append(
                _rule(
                    rid,
                    t,
                    target_categories=[rng.choice(CATEGORIES)],
                    percent_bps=rng.choice([500, 1000, 1500]),
                    **common,
                )
            )
        elif t == "CATEGORY_FIXED":
            rules.append(
                _rule(
                    rid,
                    t,
                    target_categories=[rng.choice(CATEGORIES)],
                    amount_cents=rng.choice([50, 100, 150]),
                    **common,
                )
            )
        elif t == "BUY_X_GET_Y":
            buy, get = rng.sample(SKUS, 2)
            rules.append(
                _rule(
                    rid,
                    t,
                    buy_skus=[buy],
                    buy_qty=rng.choice([1, 2]),
                    get_skus=[get],
                    get_qty=1,
                    discount_percent_bps=rng.choice([5000, 10000]),
                    **common,
                )
            )
        elif t == "BUNDLE_PRICE":
            a, b = rng.sample(SKUS, 2)
            total = cat[a][1] + cat[b][1]
            rules.append(
                _rule(
                    rid,
                    t,
                    required_items={a: 1, b: 1},
                    bundle_price_cents=int(total * rng.choice([70, 80, 90]) // 100),
                    **common,
                )
            )
        elif t == "ORDER_THRESHOLD":
            spend = rng.choice([5000, 10000, 20000, 40000])
            if rng.random() < 0.5:
                rules.append(_rule(rid, t, min_spend_cents=spend, discount_cents=spend // 10, **common))
            else:
                rules.append(_rule(rid, t, min_spend_cents=spend, percent_bps=rng.choice([300, 500, 800]), **common))
        else:
            rules.append(_rule(rid, t, nth_visit=rng.choice([2, 3, 4]), percent_bps=rng.choice([500, 1000]), **common))
    return rules


def generate_cart(
    rng: random.Random, n_lines: int = 30, rules: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """A cart with ``n_lines`` distinct SKUs; ~30% of the SKUs come from rule targets so promos fire."""
    cat = catalog()
    hot: list[str] = []
    for r in rules or []:
        hot += (
            r.get("target_skus", []) + r.get("buy_skus", []) + r.get("get_skus", []) + list(r.get("required_items", {}))
        )
    hot = [sku for sku in hot if sku in cat]
    picked: list[str] = []
    while len(picked) < n_lines:
        sku = rng.choice(hot) if hot and rng.random() < 0.3 else rng.choice(SKUS)
        if sku not in picked:
            picked.append(sku)
    return [
        line(f"L{i:02d}", sku, cat[sku][1], rng.choice([1, 1, 1, 2, 3]), cat[sku][0]) for i, sku in enumerate(picked)
    ]


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 500
    print(json.dumps({"name": f"generated-{n}", "rules": generate_rules(n)}))
