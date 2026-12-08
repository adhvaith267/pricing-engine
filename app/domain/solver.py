"""Bounded branch-and-bound search for the lowest-total promotion stack.

Model
-----
* Units are collapsed into *groups* (identical sku/category/price). A search state is the vector of
  remaining units per group, so a 30-line cart explores far fewer states than unit permutations.
* "Structured" rules (BUY_X_GET_Y, BUNDLE_PRICE) consume whole units and are branched on explicitly
  (how many applications, which static variant).
* Unit rules (ITEM_*/CATEGORY_*) are *not* branched per unit. Given the set of unit rules that are
  active, each remaining unit independently takes its best non-stackable rule plus any stackable
  ones, which is exact. Only rules sharing an ``exclusivity_group`` need an explicit choice.
* Order rules are evaluated at every leaf on the post-item-discount subtotal.

Pruning: ``savings so far + optimistic remaining + order upper bound < best`` is cut. A memo table
drops states already reached with equal or better savings, and a node budget guarantees a
bounded latency (the best solution found so far is returned, flagged ``budget_exhausted``).

Objective (deterministic): max total saving, then fewer applied rules, then the highest sorted tuple
of ``(priority, -rule_id)``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from app.domain.matcher import (
    Candidates,
    Group,
    OrderCand,
    StructCand,
    UnitCand,
    pick_get,
)
from app.domain.money import allocate_largest_remainder, percent_of

Rank = tuple[int, tuple[int, ...]]
Agg = tuple[tuple[int, ...], tuple[UnitCand | None, ...], tuple[int, ...], tuple[tuple[UnitCand, ...], ...]]
Cand = UnitCand | StructCand | OrderCand


@dataclass(frozen=True, slots=True)
class App:
    """One application of a BXGY/bundle rule."""

    sc: StructCand
    consume: tuple[int, ...]
    buy: tuple[int, ...]
    get: tuple[int, ...]
    saving: int


@dataclass(slots=True)
class ItemEntry:
    """Per-unit savings produced by one item-level rule: ``parts`` = [(group idx, [saving per unit])]."""

    rule_id: str
    rule_type: str
    parts: list[tuple[int, list[int]]]
    consuming: bool  # True: takes its own units (bundle/BXGY); False: shares the leftover units


@dataclass(frozen=True, slots=True)
class SolveOutcome:
    entries: list[ItemEntry]
    order_applied: tuple[OrderCand, ...]
    rejected: dict[str, str]
    nodes: int
    budget_exhausted: bool


@dataclass(slots=True)
class _Item:
    group: str | None
    members: list[UnitCand | StructCand]
    weight: int
    sort_id: str


def _fold(agg: Agg, u: UnitCand) -> Agg:
    """Add a unit rule to the per-group aggregate (best non-stackable + stackable sum)."""
    bv, br, sv, sr = agg
    n = len(bv)
    if u.stackable:
        sv2 = tuple(sv[g] + u.per_unit[g] for g in range(n))
        sr2 = tuple(
            tuple(sorted(sr[g] + (u,), key=lambda c: c.rank, reverse=True)) if u.per_unit[g] else sr[g]
            for g in range(n)
        )
        return bv, br, sv2, sr2
    nbv, nbr = list(bv), list(br)
    for g in range(n):
        v = u.per_unit[g]
        if v and (v, u.rank) > (nbv[g], nbr[g].rank if nbr[g] else ((-1, ()))):
            nbv[g], nbr[g] = v, u
    return tuple(nbv), tuple(nbr), sv, sr


_OPTIONAL = "\0optional"  # item group sentinel: an include/exclude choice for a single unit rule


def _ceil_div(a: int, b: int) -> int:
    return -(-a // b)


def solve(
    groups: Sequence[Group],
    cands: Candidates,
    subtotal: int,
    node_budget: int = 100_000,
) -> SolveOutcome:
    """Find the best promotion stack for the cart. Pure and deterministic."""
    G = len(groups)
    prices = tuple(g.price for g in groups)
    zeros = (0,) * G
    rem0 = tuple(g.count for g in groups)

    # ---- partition candidates ------------------------------------------------------------
    def _potential(c: UnitCand | StructCand) -> tuple[list[int], list[int]]:
        """Optimistic per-unit saving of a rule for each group: (non-stackable part, stackable part)."""
        ns, st = [0] * G, [0] * G
        if isinstance(c, UnitCand):
            (st if c.stackable else ns)[:] = c.per_unit
            return ns, st
        if c.kind == "bxgy":
            # The saving sits entirely on the discounted (get) units: their own per-unit saving.
            for gi in c.get_order:
                ns[gi] = percent_of(prices[gi], c.get_bps)
        else:
            # A bundle's saving is spread over its units proportionally to price, so a unit's share
            # is at most ceil(price * saving / sum_of_prices) and never exceeds its price.
            for v in c.variants:
                full = sum(prices[gi] * t for gi, t in enumerate(v.consume))
                for gi, t in enumerate(v.consume):
                    if t:
                        ns[gi] = max(ns[gi], _ceil_div(prices[gi] * v.saving, full))
        return ns, st

    pool = [u for u in cands.unit if u.group is None]
    # Item discounts lower the subtotal that thresholds are checked against. If some threshold
    # could be missed by applying every discount, pool rules must be optional (include/exclude);
    # otherwise including a rule never hurts (percent/fixed order rules lose less than the item saves).
    thresholds = [c.min_spend for c in cands.order if c.min_spend]
    pool_optional = False
    if thresholds and pool:
        ns_max, st_sum = [0] * G, [0] * G
        for c in [*cands.unit, *cands.struct]:
            ns, st = _potential(c)
            ns_max = [max(a, b) for a, b in zip(ns_max, ns, strict=True)]
            st_sum = [a + b for a, b in zip(st_sum, st, strict=True)]
        max_item = sum(groups[g].count * min(prices[g], ns_max[g] + st_sum[g]) for g in range(G))
        pool_optional = any(t > subtotal - max_item for t in thresholds)

    agg0: Agg = (zeros, (None,) * G, zeros, ((),) * G)
    by_group: dict[str, list[UnitCand | StructCand]] = {}
    items: list[_Item] = []
    for u in pool:
        if pool_optional:
            items.append(_Item(_OPTIONAL, [u], 0, u.rule.id))
        else:
            agg0 = _fold(agg0, u)
    # Dominance pruning against the always-on pool (valid only when pool rules are unconditional).
    grouped_units = [u for u in cands.unit if u.group is not None]
    structs = list(cands.struct)
    if not pool_optional:
        pool_value = [min(prices[g], agg0[0][g] + agg0[2][g]) for g in range(G)]

        def _beats_pool(u: UnitCand) -> bool:
            for g in range(G):
                v = u.per_unit[g]
                ref = agg0[1][g]
                if v and (ref is None or (v, u.rank) > (agg0[0][g], ref.rank)):
                    return True
            return False

        grouped_units = [u for u in grouped_units if u.stackable or _beats_pool(u)]
        structs = [
            sc
            for sc in structs
            if sc.kind == "bxgy"
            or any(v.saving >= sum(v.consume[g] * pool_value[g] for g in range(G)) for v in sc.variants)
        ]
    # Within one exclusivity group a unit rule that another member matches or beats everywhere is useless.
    kept: list[UnitCand] = []
    for u in grouped_units:
        dominated = any(
            o is not u
            and o.group == u.group
            and o.stackable == u.stackable
            and all(o.per_unit[g] >= u.per_unit[g] for g in range(G))
            and o.rank > u.rank
            for o in grouped_units
        )
        if not dominated:
            kept.append(u)
    grouped_units = kept
    for u in grouped_units:
        by_group.setdefault(u.group, []).append(u)  # type: ignore[arg-type]
    for sc in structs:
        if sc.group is None:
            items.append(_Item(None, [sc], 0, sc.rule.id))
        else:
            by_group.setdefault(sc.group, []).append(sc)
    for name, members in by_group.items():
        items.append(_Item(name, members, 0, name))

    def _item_pot(item: _Item) -> tuple[list[int], list[int]]:
        ns, st = [0] * G, [0] * G
        for m in item.members:
            mns, mst = _potential(m)
            ns = [max(a, b) for a, b in zip(ns, mns, strict=True)]
            st = [max(a, b) for a, b in zip(st, mst, strict=True)]
        return ns, st

    pots = [_item_pot(it) for it in items]
    for it, (ns, st) in zip(items, pots, strict=True):
        it.weight = sum(groups[g].count * min(prices[g], ns[g] + st[g]) for g in range(G))
    order_idx = sorted(range(len(items)), key=lambda k: (-items[k].weight, items[k].sort_id))
    items = [items[k] for k in order_idx]
    pots = [pots[k] for k in order_idx]
    n_items = len(items)

    ns_suf: list[tuple[int, ...]] = [zeros] * (n_items + 1)
    st_suf: list[tuple[int, ...]] = [zeros] * (n_items + 1)
    for i in range(n_items - 1, -1, -1):
        ns, st = pots[i]
        ns_suf[i] = tuple(max(a, b) for a, b in zip(ns_suf[i + 1], ns, strict=True))
        st_suf[i] = tuple(a + b for a, b in zip(st_suf[i + 1], st, strict=True))

    # ---- order-level evaluation ----------------------------------------------------------
    order_cands = cands.order
    any_stackable_order = any(c.stackable for c in order_cands)
    order_memo: dict[tuple[int, frozenset[str]], tuple[int, tuple[OrderCand, ...]]] = {}

    def best_order(base: int, used_groups: frozenset[str]) -> tuple[int, tuple[OrderCand, ...]]:
        if not order_cands:
            return 0, ()
        key = (base, used_groups)
        hit = order_memo.get(key)
        if hit is not None:
            return hit
        if not any_stackable_order:  # fast path: at most one order rule, so just take the best one
            top: tuple[tuple[int, Rank], OrderCand] | None = None
            for c in order_cands:
                s = c.saving(base)
                if s > 0 and (c.group is None or c.group not in used_groups):
                    k = (s, c.rank)
                    if top is None or k > top[0]:
                        top = (k, c)
            fast = (top[0][0], (top[1],)) if top else (0, ())
            order_memo[key] = fast
            return fast
        elig = []
        for c in order_cands:
            s = c.saving(base)
            if s > 0 and (c.group is None or c.group not in used_groups):
                elig.append((c, s))
        nonstack = [(c, s) for c, s in elig if not c.stackable]
        stack = [(c, s) for c, s in elig if c.stackable]
        best: tuple[tuple[int, int, tuple[Rank, ...]], tuple[OrderCand, ...]] | None = None
        for opt in [None, *nonstack]:
            chosen: list[OrderCand] = []
            total = 0
            taken: set[str] = set()
            if opt is not None:
                chosen.append(opt[0])
                total += opt[1]
                if opt[0].group:
                    taken.add(opt[0].group)
            per_group: dict[str, tuple[OrderCand, int]] = {}
            for c, s in stack:
                if c.group is None:
                    chosen.append(c)
                    total += s
                elif c.group not in taken:
                    cur = per_group.get(c.group)
                    if cur is None or (s, c.rank) > (cur[1], cur[0].rank):
                        per_group[c.group] = (c, s)
            for c, s in per_group.values():
                chosen.append(c)
                total += s
            total = min(total, base)
            ranks = tuple(sorted((c.rank for c in chosen), reverse=True))
            ckey = (total, -len(chosen), ranks)
            if best is None or ckey > best[0]:
                best = (ckey, tuple(sorted(chosen, key=lambda c: c.rank, reverse=True)))
        assert best is not None
        result = (best[0][0], best[1])
        order_memo[key] = result
        return result

    order_ub = best_order(subtotal, frozenset())[0]

    # ---- leaf helpers --------------------------------------------------------------------
    def assign(rem: tuple[int, ...], agg: Agg) -> tuple[list[tuple[UnitCand, int, int, int]], int]:
        """Best per-unit assignment for the units left after structured rules."""
        bv, br, sv, sr = agg
        uses: list[tuple[UnitCand, int, int, int]] = []
        total = 0
        for g in range(G):
            r = rem[g]
            if not r:
                continue
            cap = prices[g]
            ref = br[g]
            if ref is not None:
                v = min(bv[g], cap)
                if v > 0:
                    uses.append((ref, g, r, v))
                    cap -= v
            for sref in sr[g]:
                s = min(sref.per_unit[g], cap)
                if s > 0:
                    uses.append((sref, g, r, s))
                    cap -= s
            total += r * (prices[g] - cap)
        return uses, total

    best_total = -1
    best_state: tuple | None = None
    best_tie: tuple[int, tuple[Rank, ...]] | None = None

    def leaf(rem: tuple[int, ...], agg: Agg, apps: tuple[App, ...], struct_sav: int) -> None:
        nonlocal best_total, best_state, best_tie
        uses, unit_sav = assign(rem, agg)
        item_sav = struct_sav + unit_sav
        if item_sav + order_ub < best_total:
            return
        applied: set[Cand] = {a.sc for a in apps}
        applied.update(u[0] for u in uses)
        if order_cands:
            used_groups = frozenset(c.group for c in applied if c.group)  # type: ignore[union-attr]
            osav, ochosen = best_order(subtotal - item_sav, used_groups)
        else:
            osav, ochosen = 0, ()
        total = item_sav + osav
        if total < best_total:
            return
        count = len(applied) + len(ochosen)
        ranks = tuple(sorted([c.rank for c in applied] + [c.rank for c in ochosen], reverse=True))
        tie = (-count, ranks)
        if total > best_total or (best_tie is not None and tie > best_tie):
            best_total, best_tie = total, tie
            best_state = (rem, agg, apps, ochosen)

    # ---- search --------------------------------------------------------------------------
    nodes = 0
    exhausted = False
    memo: dict[tuple, int] = {}

    def prune(i: int, rem: tuple[int, ...], agg: Agg, sav: int) -> bool:
        if best_total < 0:
            return False
        bv, _, sv, _ = agg
        ub = sav + order_ub
        ns, st = ns_suf[i], st_suf[i]
        for g in range(G):
            r = rem[g]
            if r:
                p = max(bv[g], ns[g]) + sv[g] + st[g]
                ub += r * (p if p < prices[g] else prices[g])
        return ub < best_total

    def try_apply(sc: StructCand, v: int, rem: tuple[int, ...]) -> tuple[tuple[int, ...], App] | None:
        var = sc.variants[v]
        c = var.consume
        for g in range(G):
            if rem[g] < c[g]:
                return None
        mid = tuple(rem[g] - c[g] for g in range(G))
        if sc.kind == "bundle":
            return mid, App(sc, c, c, zeros, var.saving)
        picked = pick_get(prices, sc.get_order, sc.get_mask, sc.get_qty, sc.get_bps, mid, c)
        if picked is None:
            return None
        get, saving = picked
        new_rem = tuple(mid[g] - get[g] for g in range(G))
        consume = tuple(c[g] + get[g] for g in range(G))
        return new_rem, App(sc, consume, c, tuple(get), saving)

    def spend_node() -> bool:
        nonlocal nodes, exhausted
        nodes += 1
        if nodes > node_budget:
            exhausted = True
        return exhausted

    def dfs(
        i: int,
        rem: tuple[int, ...],
        agg: Agg,
        members: tuple[str, ...],
        apps: tuple[App, ...],
        sav: int,
        sig: tuple[str, ...],
    ) -> None:
        if exhausted or spend_node():
            return
        if prune(i, rem, agg, sav):
            return
        mk = (i, rem, members, sig)
        if memo.get(mk, -1) >= sav:
            return
        memo[mk] = sav
        if i == n_items:
            leaf(rem, agg, apps, sav)
            return
        item = items[i]
        if item.group is None:
            expand(i, item.members[0], 0, rem, agg, members, apps, sav, sig, 0, False)  # type: ignore[arg-type]
            return
        for m in item.members:
            if isinstance(m, UnitCand):
                dfs(i + 1, rem, _fold(agg, m), (*members, m.rule.id), apps, sav, sig)
            else:
                expand(i, m, 0, rem, agg, members, apps, sav, sig, 0, True)
            if exhausted:
                return
        dfs(i + 1, rem, agg, members, apps, sav, sig)  # no rule from this exclusivity group

    def expand(
        i: int,
        sc: StructCand,
        vstart: int,
        rem: tuple[int, ...],
        agg: Agg,
        members: tuple[str, ...],
        apps: tuple[App, ...],
        sav: int,
        sig: tuple[str, ...],
        added: int,
        need_one: bool,
    ) -> None:
        if exhausted or spend_node():
            return
        for v in range(vstart, len(sc.variants)):
            res = try_apply(sc, v, rem)
            if res is None:
                continue
            new_rem, app = res
            if prune(i, new_rem, agg, sav + app.saving):
                continue
            expand(
                i,
                sc,
                v,
                new_rem,
                agg,
                members,
                (*apps, app),
                sav + app.saving,
                tuple(sorted((*sig, sc.rule.id))),
                added + 1,
                need_one,
            )
            if exhausted:
                return
        if added or not need_one:
            dfs(i + 1, rem, agg, members, apps, sav, sig)

    leaf(rem0, agg0, (), 0)  # baseline: pool rules only (guarantees a solution under any budget)
    dfs(0, rem0, agg0, (), (), 0, ())
    assert best_state is not None
    return _materialize(groups, cands, subtotal, best_state, assign, nodes, exhausted)


def _materialize(groups, cands, subtotal, state, assign, nodes, exhausted) -> SolveOutcome:  # noqa: ANN001
    rem, agg, apps, ochosen = state
    prices = [g.price for g in groups]
    entries: dict[str, ItemEntry] = {}

    def entry_for(rule, consuming: bool) -> ItemEntry:  # noqa: ANN001
        if rule.id not in entries:
            entries[rule.id] = ItemEntry(rule.id, rule.type, [], consuming)
        return entries[rule.id]

    for app in apps:
        e = entry_for(app.sc.rule, True)
        if app.sc.kind == "bundle":
            weights: list[int] = []
            for g, n in enumerate(app.consume):
                weights.extend([prices[g]] * n)
            shares = allocate_largest_remainder(app.saving, weights)
            pos = 0
            for g, n in enumerate(app.consume):
                if n:
                    e.parts.append((g, shares[pos : pos + n]))
                    pos += n
        else:
            for g in range(len(prices)):
                total = app.consume[g]
                if total:
                    unit_save = percent_of(prices[g], app.sc.get_bps)
                    e.parts.append((g, [0] * app.buy[g] + [unit_save] * app.get[g]))

    uses, unit_sav = assign(rem, agg)
    for ref, g, n, v in uses:
        entry_for(ref.rule, False).parts.append((g, [v] * n))

    item_sav = sum(sum(s) for e in entries.values() for _, s in e.parts)
    base = subtotal - item_sav

    applied_ids = set(entries) | {c.rule.id for c in ochosen}
    group_owner: dict[str, str] = {}
    cand_by_id: dict[str, Cand] = {}
    for c in [*cands.unit, *cands.struct, *cands.order]:
        cand_by_id[c.rule.id] = c
    for rid in sorted(applied_ids):
        grp = cand_by_id[rid].group
        if grp and grp not in group_owner:
            group_owner[grp] = rid
    nonstack_order = next((c.rule.id for c in ochosen if not c.stackable), None)

    rejected = dict(cands.rejected)
    for rid, c in cand_by_id.items():
        if rid in applied_ids:
            continue
        if isinstance(c, OrderCand) and c.min_spend is not None and base < c.min_spend:
            rejected[rid] = "threshold_not_met"
        elif c.group and c.group in group_owner:
            rejected[rid] = f"exclusive_with:{group_owner[c.group]}"
        elif isinstance(c, OrderCand) and not c.stackable and nonstack_order:
            rejected[rid] = f"exclusive_with:{nonstack_order}"
        else:
            rejected[rid] = "worse_total"
    return SolveOutcome(list(entries.values()), tuple(ochosen), rejected, nodes, exhausted)
