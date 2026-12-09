"""Authoring checks for a ruleset: legal rules that are probably not what marketing meant.

These are warnings, not errors. Schema validation (``RuleSetDefinition``) already rejects rules that
are invalid. ``POST /rulesets`` and ``POST /rulesets/validate`` return the warnings so they can be
shown in the authoring tool before anyone publishes.
"""

from __future__ import annotations

from collections import defaultdict

from pydantic import BaseModel, ConfigDict

from app.domain.schemas import (
    BundlePrice,
    CategoryFixed,
    CategoryPercent,
    ItemFixed,
    ItemPercent,
    OrderThreshold,
    Rule,
    RuleSetDefinition,
)


class RuleWarning(BaseModel):
    model_config = ConfigDict(frozen=True)
    rule_id: str
    code: str
    message: str


UnitRule = ItemPercent | ItemFixed | CategoryPercent | CategoryFixed


def _targets(rule: UnitRule) -> frozenset[str]:
    if isinstance(rule, ItemPercent | ItemFixed):
        return frozenset(rule.target_skus)
    return frozenset(rule.target_categories)


def _value(rule: UnitRule) -> int:
    return rule.percent_bps if isinstance(rule, ItemPercent | CategoryPercent) else rule.amount_cents


def _can_dominate(rule: Rule) -> bool:
    """A rule that always applies when its units are free: non-stackable, not limited per customer, and
    not in an exclusivity group (where the search may switch it off in favour of a group sibling)."""
    return not rule.stackable and not rule.once_per_30_days and rule.exclusivity_group is None


def _dominated(rules: list[UnitRule]) -> list[RuleWarning]:
    out: list[RuleWarning] = []
    by_target: dict[tuple[type, str], list[UnitRule]] = defaultdict(list)
    for r in rules:
        for t in _targets(r):
            by_target[(type(r), t)].append(r)
    reported: set[str] = set()
    for r in sorted(rules, key=lambda r: r.id):
        if r.stackable or r.id in reported:
            continue
        rivals = {o.id: o for t in _targets(r) for o in by_target[(type(r), t)] if o.id != r.id}
        for o in sorted(rivals.values(), key=lambda o: o.id):
            if _can_dominate(o) and _targets(r) <= _targets(o) and _value(o) > _value(r):
                out.append(
                    RuleWarning(
                        rule_id=r.id,
                        code="dominated_rule",
                        message=f"{o.id} gives a bigger discount on every unit this rule targets, "
                        f"so this rule can never lower a price",
                    )
                )
                reported.add(r.id)
                break
    return out


def check_ruleset(definition: RuleSetDefinition) -> list[RuleWarning]:
    rules = sorted(definition.rules, key=lambda r: r.id)
    warnings: list[RuleWarning] = []

    groups: dict[str, list[Rule]] = defaultdict(list)
    for r in rules:
        if r.exclusivity_group:
            groups[r.exclusivity_group].append(r)
    for name, members in sorted(groups.items()):
        if len(members) == 1:
            warnings.append(
                RuleWarning(
                    rule_id=members[0].id,
                    code="single_member_exclusivity_group",
                    message=f"exclusivity group {name!r} has only this rule; check the group name for a typo",
                )
            )
        by_priority: dict[int, list[str]] = defaultdict(list)
        for m in members:
            by_priority[m.priority].append(m.id)
        for prio, ids in sorted(by_priority.items()):
            if len(ids) > 1:
                for rid in ids:
                    warnings.append(
                        RuleWarning(
                            rule_id=rid,
                            code="priority_tie_in_group",
                            message=f"rules {', '.join(ids)} in group {name!r} share priority {prio}; "
                            f"equal-price ties fall back to rule id order",
                        )
                    )

    for r in rules:
        if isinstance(r, OrderThreshold) and r.min_spend_cents == 0:
            warnings.append(RuleWarning(rule_id=r.id, code="applies_to_every_cart", message="min_spend_cents is 0"))
        if isinstance(r, BundlePrice) and r.bundle_price_cents == 0:
            warnings.append(RuleWarning(rule_id=r.id, code="free_bundle", message="bundle_price_cents is 0"))
        if isinstance(r, ItemPercent | CategoryPercent) and r.percent_bps == 10_000:
            warnings.append(RuleWarning(rule_id=r.id, code="free_items", message="percent_bps is 10000 (100% off)"))

    warnings += _dominated([r for r in rules if isinstance(r, UnitRule)])
    return sorted(warnings, key=lambda w: (w.rule_id, w.code))
