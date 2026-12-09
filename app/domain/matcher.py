"""Rule compilation (SKU/category index) and eligibility filtering.

``compile_ruleset`` builds an immutable :class:`CompiledRuleSet`. ``prepare_candidates`` takes a
cart (collapsed into *unit groups*) and returns only the rules that can possibly apply, each in a
solver-ready form, plus the rules rejected up-front with a reason code.

Unit groups collapse identical units (same sku, category and unit price) from any number of
lines into one count, which removes symmetry from the search.
"""

from __future__ import annotations

import hashlib
import itertools
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from app.domain.money import percent_of
from app.domain.schemas import (
    BundlePrice,
    BuyXGetY,
    CategoryFixed,
    CategoryPercent,
    ItemFixed,
    ItemPercent,
    LineItem,
    NthVisitInMonth,
    OrderThreshold,
    PricingContext,
    Rule,
    RuleSetDefinition,
)

MAX_BUY_VARIANTS = 64
MAX_BUNDLE_VARIANTS = 256
MAX_BUNDLE_SKU_SPLITS = 32

UNIT_TYPES = (ItemPercent, ItemFixed, CategoryPercent, CategoryFixed)
ORDER_TYPES = (OrderThreshold, NthVisitInMonth)


def rank(rule: Rule) -> tuple[int, tuple[int, ...]]:
    """Larger is better: higher priority first, then lexicographically smaller id.

    The id is negated character-wise with a terminator so that a prefix ("a") outranks its
    extension ("ab"), exactly like negating the string would.
    """
    return (rule.priority, tuple(-ord(c) for c in rule.id) + (1,))


# --------------------------------------------------------------------------- compile


def rule_index_keys(rule: Rule) -> tuple[frozenset[str], frozenset[str]]:
    """SKUs and categories that make ``rule`` relevant for a cart. Order rules are global."""
    if isinstance(rule, ItemPercent | ItemFixed):
        return frozenset(rule.target_skus), frozenset()
    if isinstance(rule, CategoryPercent | CategoryFixed):
        return frozenset(), frozenset(rule.target_categories)
    if isinstance(rule, BuyXGetY):
        return (
            frozenset(rule.buy_skus) | frozenset(rule.get_skus),
            frozenset(rule.buy_categories) | frozenset(rule.get_categories),
        )
    if isinstance(rule, BundlePrice):
        return frozenset(rule.required_items), frozenset()
    return frozenset(), frozenset()


@dataclass(frozen=True, slots=True, eq=False)
class CompiledRuleSet:
    """Immutable, pre-indexed ruleset. Safe to share between concurrent requests."""

    version: int
    seq: int
    # Identifies the exact rule content (version + hash). Worker processes cache compiled rulesets
    # by this key, so a reused version number with different rules can never hit a stale entry.
    key: str
    rules: tuple[Rule, ...]
    by_sku: dict[str, tuple[int, ...]]
    by_category: dict[str, tuple[int, ...]]
    order_rules: tuple[int, ...]
    once_rule_ids: frozenset[str]
    has_nth_visit: bool

    def candidate_indices(self, skus: Iterable[str], categories: Iterable[str]) -> list[int]:
        """Indices of non-order rules sharing a sku/category with the cart, in id order."""
        hits: set[int] = set()
        for sku in skus:
            hits.update(self.by_sku.get(sku, ()))
        for cat in categories:
            hits.update(self.by_category.get(cat, ()))
        return sorted(hits)

    def once_rule_ids_for(self, lines: Sequence[LineItem]) -> list[str]:
        """once_per_30_days rule ids that could matter for these lines (used for locking)."""
        idx = self.candidate_indices({ln.sku for ln in lines}, {ln.category for ln in lines if ln.category})
        idx += self.order_rules
        return sorted({self.rules[i].id for i in idx if self.rules[i].once_per_30_days})


def compile_ruleset(version: int, seq: int, definition: RuleSetDefinition) -> CompiledRuleSet:
    """Sort rules by id (deterministic indices) and build the sku/category inverted index."""
    rules = tuple(sorted(definition.rules, key=lambda r: r.id))
    by_sku: dict[str, list[int]] = {}
    by_cat: dict[str, list[int]] = {}
    order: list[int] = []
    for i, rule in enumerate(rules):
        if isinstance(rule, ORDER_TYPES):
            order.append(i)
            continue
        skus, cats = rule_index_keys(rule)
        for sku in skus:
            by_sku.setdefault(sku, []).append(i)
        for cat in cats:
            by_cat.setdefault(cat, []).append(i)
    digest = hashlib.sha256(
        json.dumps([r.model_dump(mode="json") for r in rules], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:16]
    return CompiledRuleSet(
        version=version,
        seq=seq,
        key=f"{version}:{digest}",
        rules=rules,
        by_sku={k: tuple(v) for k, v in by_sku.items()},
        by_category={k: tuple(v) for k, v in by_cat.items()},
        order_rules=tuple(order),
        once_rule_ids=frozenset(r.id for r in rules if r.once_per_30_days),
        has_nth_visit=any(isinstance(r, NthVisitInMonth) for r in rules),
    )


# --------------------------------------------------------------------------- cart groups


@dataclass(frozen=True, slots=True)
class Group:
    """Identical units (same sku/category/price) pooled across cart lines."""

    idx: int
    sku: str
    category: str
    price: int
    count: int
    lines: tuple[tuple[int, int], ...]  # (line index, units of this group in that line)


def build_groups(lines: Sequence[LineItem]) -> list[Group]:
    order: dict[tuple[str, str, int], int] = {}
    members: list[list[tuple[int, int]]] = []
    for li, line in enumerate(lines):
        key = (line.sku, line.category, line.unit_price_cents)
        gi = order.setdefault(key, len(order))
        if gi == len(members):
            members.append([])
        members[gi].append((li, line.quantity))
    return [
        Group(gi, sku, cat, price, sum(c for _, c in members[gi]), tuple(members[gi]))
        for (sku, cat, price), gi in order.items()
    ]


# --------------------------------------------------------------------------- candidates


@dataclass(frozen=True, slots=True, eq=False)
class UnitCand:
    """ITEM_*/CATEGORY_* rule: ``per_unit[g]`` is the saving on one unit of group g."""

    rule: Rule
    per_unit: tuple[int, ...]
    stackable: bool
    group: str | None
    rank: tuple[int, tuple[int, ...]]


@dataclass(frozen=True, slots=True)
class Variant:
    consume: tuple[int, ...]
    saving: int


@dataclass(frozen=True, slots=True, eq=False)
class StructCand:
    """BUY_X_GET_Y or BUNDLE_PRICE: consumes whole units. ``variants`` lists static options."""

    rule: Rule
    kind: str  # "bundle" | "bxgy"
    variants: tuple[Variant, ...]
    group: str | None
    rank: tuple[int, tuple[int, ...]]
    get_order: tuple[int, ...] = ()  # bxgy: eligible get groups, cheapest first
    get_mask: tuple[bool, ...] = ()  # bxgy: group is get-eligible
    get_qty: int = 0
    get_bps: int = 0
    saving_ub: int = 0  # max saving of one application
    units_per_app: int = 1


@dataclass(frozen=True, slots=True, eq=False)
class OrderCand:
    rule: Rule
    group: str | None
    stackable: bool
    min_spend: int | None
    fixed: int | None
    bps: int | None
    rank: tuple[int, tuple[int, ...]]

    def saving(self, base_cents: int) -> int:
        if self.min_spend is not None and base_cents < self.min_spend:
            return 0
        if self.fixed is not None:
            return min(base_cents, self.fixed)
        return percent_of(base_cents, self.bps or 0)


@dataclass(slots=True)
class Candidates:
    unit: list[UnitCand] = field(default_factory=list)
    struct: list[StructCand] = field(default_factory=list)
    order: list[OrderCand] = field(default_factory=list)
    rejected: dict[str, str] = field(default_factory=dict)
    considered: list[str] = field(default_factory=list)


def _compositions(caps: Sequence[tuple[int, int]], qty: int, limit: int) -> list[dict[int, int]]:
    """Ways to draw ``qty`` units from groups (index, capacity); earlier groups are drained first."""
    out: list[dict[int, int]] = []
    suffix = [0] * (len(caps) + 1)
    for i in range(len(caps) - 1, -1, -1):
        suffix[i] = suffix[i + 1] + caps[i][1]
    cur: dict[int, int] = {}

    def rec(pos: int, left: int) -> None:
        if len(out) >= limit:
            return
        if left == 0:
            out.append(dict(cur))
            return
        if pos == len(caps) or suffix[pos] < left:
            return
        gi, cap = caps[pos]
        for take in range(min(cap, left), -1, -1):
            if take:
                cur[gi] = take
            rec(pos + 1, left - take)
            if take:
                del cur[gi]

    rec(0, qty)
    return out


def pick_get(
    prices: Sequence[int],
    get_order: Sequence[int],
    get_mask: Sequence[bool],
    get_qty: int,
    bps: int,
    mid: Sequence[int],
    buy: Sequence[int],
) -> tuple[tuple[int, ...], int] | None:
    """Choose the discounted units of one BXGY application: the cheapest eligible units left after
    the buy units are taken. If a buy unit is itself get-eligible and cheaper than a chosen get unit,
    the application is invalid (that cheaper unit is the one that must be discounted)."""
    n = len(prices)
    need = get_qty
    get = [0] * n
    saving = 0
    top = -1
    for g in get_order:
        if need == 0:
            break
        take = min(need, mid[g])
        if take:
            get[g] = take
            need -= take
            saving += take * percent_of(prices[g], bps)
            top = max(top, prices[g])
    if need or saving <= 0:
        return None
    for g in range(n):
        if buy[g] and get_mask[g] and prices[g] < top:
            return None
    return tuple(get), saving


def _vec(n: int, parts: dict[int, int]) -> tuple[int, ...]:
    return tuple(parts.get(i, 0) for i in range(n))


def _unit_cand(rule: Rule, groups: Sequence[Group]) -> UnitCand | None:
    per_unit: list[int] = []
    for g in groups:
        eligible = (
            g.sku in rule.target_skus
            if isinstance(rule, ItemPercent | ItemFixed)
            else bool(g.category) and g.category in rule.target_categories
        )
        if not eligible:
            per_unit.append(0)
        elif isinstance(rule, ItemPercent | CategoryPercent):
            per_unit.append(min(g.price, percent_of(g.price, rule.percent_bps)))
        else:
            per_unit.append(min(g.price, rule.amount_cents))
    if not any(per_unit):
        return None
    return UnitCand(rule, tuple(per_unit), rule.stackable, rule.exclusivity_group, rank(rule))


def _bundle_cand(rule: BundlePrice, groups: Sequence[Group]) -> StructCand | None:
    n = len(groups)
    per_sku: list[list[dict[int, int]]] = []
    for sku, qty in sorted(rule.required_items.items()):
        caps = sorted(((g.idx, g.count) for g in groups if g.sku == sku), key=lambda c: (groups[c[0]].price, c[0]))
        comps = _compositions(caps, qty, MAX_BUNDLE_SKU_SPLITS)
        if not comps:
            return None
        per_sku.append(comps)
    variants: dict[tuple[int, ...], int] = {}
    for combo in itertools.islice(itertools.product(*per_sku), MAX_BUNDLE_VARIANTS):
        parts: dict[int, int] = {}
        for comp in combo:
            for gi, t in comp.items():
                parts[gi] = parts.get(gi, 0) + t
        full = sum(groups[gi].price * t for gi, t in parts.items())
        saving = full - rule.bundle_price_cents
        if saving > 0:
            variants[_vec(n, parts)] = saving
    if not variants:
        return None
    ordered = tuple(Variant(c, s) for c, s in sorted(variants.items(), key=lambda kv: (-kv[1], kv[0])))
    return StructCand(
        rule,
        "bundle",
        ordered,
        rule.exclusivity_group,
        rank(rule),
        saving_ub=ordered[0].saving,
        units_per_app=sum(rule.required_items.values()),
    )


def _bxgy_cand(rule: BuyXGetY, groups: Sequence[Group]) -> StructCand | None:
    n = len(groups)

    def matches(g: Group, skus: tuple[str, ...], cats: tuple[str, ...]) -> bool:
        return g.sku in skus or (bool(g.category) and g.category in cats)

    buy_caps = sorted(
        ((g.idx, g.count) for g in groups if matches(g, rule.buy_skus, rule.buy_categories)),
        key=lambda c: (groups[c[0]].price, c[0]),
    )
    # Cheapest first. Among equal prices, discount units that cannot also serve as buy units first:
    # buy-eligible units are the scarcer resource, and spending one as the free unit can block a
    # further application (buy 1 C get 1 of {C, A}, cart C,C,A,A: two applications only if A is free).
    get_order = tuple(
        g.idx
        for g in sorted(groups, key=lambda g: (g.price, matches(g, rule.buy_skus, rule.buy_categories), g.idx))
        if matches(g, rule.get_skus, rule.get_categories)
    )
    if not buy_caps or not get_order:
        return None
    prices = [g.price for g in groups]
    get_mask = tuple(matches(g, rule.get_skus, rule.get_categories) for g in groups)
    variants: list[Variant] = []
    for comp in _compositions(buy_caps, rule.buy_qty, MAX_BUY_VARIANTS):
        buy = _vec(n, comp)
        mid = [groups[i].count - buy[i] for i in range(n)]
        picked = pick_get(prices, get_order, get_mask, rule.get_qty, rule.discount_percent_bps, mid, buy)
        if picked is not None:
            variants.append(Variant(buy, picked[1]))
    if not variants:
        return None
    max_price = max(groups[gi].price for gi in get_order)
    return StructCand(
        rule,
        "bxgy",
        tuple(variants),
        rule.exclusivity_group,
        rank(rule),
        get_order=get_order,
        get_mask=get_mask,
        get_qty=rule.get_qty,
        get_bps=rule.discount_percent_bps,
        saving_ub=rule.get_qty * percent_of(max_price, rule.discount_percent_bps),
        units_per_app=rule.buy_qty + rule.get_qty,
    )


def _order_cand(rule: OrderThreshold | NthVisitInMonth) -> OrderCand:
    min_spend = rule.min_spend_cents if isinstance(rule, OrderThreshold) else None
    return OrderCand(
        rule, rule.exclusivity_group, rule.stackable, min_spend, rule.discount_cents, rule.percent_bps, rank(rule)
    )


def prepare_candidates(
    compiled: CompiledRuleSet, groups: Sequence[Group], subtotal: int, ctx: PricingContext
) -> Candidates:
    """Filter the ruleset down to rules relevant to this cart; reject ineligible ones with a reason."""
    out = Candidates()
    redeemed = set(ctx.redeemed_rule_ids)
    idxs = compiled.candidate_indices({g.sku for g in groups}, {g.category for g in groups if g.category})
    idxs = sorted(idxs + list(compiled.order_rules), key=lambda i: compiled.rules[i].id)

    for i in idxs:
        rule = compiled.rules[i]
        out.considered.append(rule.id)
        if rule.once_per_30_days:
            if ctx.customer_id is None:
                out.rejected[rule.id] = "customer_required"
                continue
            if rule.id in redeemed:
                out.rejected[rule.id] = "already_redeemed_30d"
                continue
        if isinstance(rule, NthVisitInMonth) and ctx.visit_count != rule.nth_visit:
            out.rejected[rule.id] = "visit_count_mismatch"
            continue
        if isinstance(rule, OrderThreshold) and subtotal < rule.min_spend_cents:
            out.rejected[rule.id] = "threshold_not_met"
            continue
        if isinstance(rule, ORDER_TYPES):
            out.order.append(_order_cand(rule))
        elif isinstance(rule, UNIT_TYPES):
            unit = _unit_cand(rule, groups)
            if unit is None:
                out.rejected[rule.id] = "insufficient_units"
            else:
                out.unit.append(unit)
        else:
            struct = _bundle_cand(rule, groups) if isinstance(rule, BundlePrice) else _bxgy_cand(rule, groups)
            if struct is None:
                out.rejected[rule.id] = "insufficient_units"
            else:
                out.struct.append(struct)
    return out
