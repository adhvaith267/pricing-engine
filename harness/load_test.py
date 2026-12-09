"""Open-loop load test: 500 active rules, 30-line carts, fixed request rate, latency percentiles.

    python -m harness.load_test --base-url http://localhost:8000 --rps 200 --duration 20

Steps: create two 500-rule versions (v2 renames every rule id) and publish v1, fire quotes at a
constant rate (open loop, so a slow server cannot throttle the load generator) and publish v2
halfway through, then run the invariant checker over every response, check that no quote's trace
mixes rule ids from the two versions, re-quote a sample to prove determinism, replay 200 old quotes,
and race 200 concurrent redemptions of a once-per-30-days promo by one customer. Exit status is
non-zero if p95 exceeds the budget or any invariant fails.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import statistics
import sys
import time
import uuid
from typing import Any

import httpx

from harness.data_generator import generate_cart, generate_rules, item_pct, line
from harness.invariant_checker import (
    check_price_result,
    check_replay_parity,
    check_single_claim,
    check_trace_determinism,
)

ONCE_RULE = "LOAD_ONCE"
ONCE_SKU = "__once_sku__"


def percentile(sorted_values: list[float], p: float) -> float:
    if not sorted_values:
        return float("nan")
    k = min(len(sorted_values) - 1, max(0, round(p / 100 * len(sorted_values) + 0.5) - 1))
    return sorted_values[k]


async def publish_ruleset(
    client: httpx.AsyncClient, bases: list[str], n_rules: int
) -> tuple[int, list[dict[str, Any]]]:
    rules = [*generate_rules(n_rules - 1), item_pct(ONCE_RULE, [ONCE_SKU], 9000, once_per_30_days=True, priority=99)]
    created = await client.post(f"{bases[0]}/rulesets", json={"name": f"load-{n_rules}", "rules": rules})
    created.raise_for_status()
    version = created.json()["version"]
    (await client.post(f"{bases[0]}/rulesets/{version}/publish")).raise_for_status()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        seen = [(await client.get(f"{b}/health")).json()["active_ruleset_version"] for b in bases]
        if all(v == version for v in seen):
            return version, rules
        await asyncio.sleep(0.1)
    raise SystemExit("replicas did not converge on the published ruleset")


async def run_load(
    client: httpx.AsyncClient, bases: list[str], carts: list[dict[str, Any]], rps: int, duration: float
) -> tuple[list[float], list[dict[str, Any]], int]:
    latencies: list[float] = []
    rows: list[dict[str, Any]] = []
    errors = 0

    async def one(i: int) -> None:
        nonlocal errors
        body = carts[i % len(carts)]
        started = time.perf_counter()
        try:
            resp = await client.post(f"{bases[i % len(bases)]}/quotes", json=body)
            elapsed = (time.perf_counter() - started) * 1000
            if resp.status_code != 200:
                errors += 1
                return
            latencies.append(elapsed)
            rows.append({"request": body, "response": resp.json()})
        except httpx.HTTPError:
            errors += 1

    total = int(rps * duration)
    start = time.perf_counter()
    tasks = []
    for i in range(total):
        delay = start + i / rps - time.perf_counter()
        if delay > 0:
            await asyncio.sleep(delay)
        tasks.append(asyncio.create_task(one(i)))
    await asyncio.gather(*tasks)
    return latencies, rows, errors


async def redemption_race(client: httpx.AsyncClient, bases: list[str], n: int) -> list[str]:
    customer = f"race-{uuid.uuid4().hex[:8]}"
    body = {"lines": [line("1", ONCE_SKU, 10_000)], "customer": {"customer_id": customer}}
    quotes = await asyncio.gather(*[client.post(f"{bases[i % len(bases)]}/quotes", json=body) for i in range(n)])
    redeems = await asyncio.gather(
        *[
            client.post(f"{bases[i % len(bases)]}/orders/redeem", json={"quote_id": q.json()["quote_id"]})
            for i, q in enumerate(quotes)
        ]
    )
    if any(r.status_code != 200 for r in redeems):
        return [f"redeem returned {sorted({r.status_code for r in redeems})}"]
    orders = [r.json() for r in redeems]
    errs = check_single_claim(orders, ONCE_RULE, [customer] * n)
    winners = sum(any(a["rule_id"] == ONCE_RULE for a in o["quote"]["trace"]["applied"]) for o in orders)
    if winners != 1:
        errs.append(f"expected exactly 1 winner, got {winners}")
    for o in orders:
        errs += check_price_result(body["lines"], o["quote"])
    return errs


async def main_async(args: argparse.Namespace) -> int:
    bases = [b.rstrip("/") for b in args.base_url]
    rng = random.Random(args.seed)
    limits = httpx.Limits(max_connections=500, max_keepalive_connections=200)
    headers = {"X-API-Key": args.api_key}  # admin key: the harness both publishes and quotes
    async with httpx.AsyncClient(timeout=30, limits=limits, headers=headers) as client:
        version, rules = await publish_ruleset(client, bases, args.rules)
        print(f"published ruleset v{version} with {len(rules)} rules; replicas: {len(bases)}")

        carts = []
        for i in range(args.carts):
            body: dict[str, Any] = {"lines": generate_cart(rng, args.lines, rules)}
            if i % 2:
                body["customer"] = {"customer_id": f"load-cust-{i % 40}"}
            carts.append(body)

        # Second version for the mid-load publish: same shapes, renamed rule ids, so any quote whose trace
        # contains ids from the other version would be a mixed-version quote. LOAD_ONCE keeps its id so the
        # redemption race below still targets it.
        v2_rules = [{**r, "id": r["id"] if r["id"] == ONCE_RULE else f"V2_{r['id']}"} for r in rules]
        created = await client.post(f"{bases[0]}/rulesets", json={"name": f"load-{args.rules}-v2", "rules": v2_rules})
        created.raise_for_status()
        version2 = created.json()["version"]
        rule_ids = {version: {r["id"] for r in rules}, version2: {r["id"] for r in v2_rules}}

        await run_load(client, bases, carts, rps=args.rps, duration=args.warmup)  # warm-up at target rate, not measured
        print(f"firing {args.rps} RPS x {args.duration}s of {args.lines}-line carts, publishing v{version2} midway ...")

        async def publish_midway() -> float:
            await asyncio.sleep(args.duration / 2)
            (await client.post(f"{bases[0]}/rulesets/{version2}/publish")).raise_for_status()
            return time.perf_counter()

        t0 = time.perf_counter()
        publisher = asyncio.create_task(publish_midway())
        lat, rows, errors = await run_load(client, bases, carts, args.rps, args.duration)
        wall = time.perf_counter() - t0
        await publisher

        lat.sort()
        p50, p95, p99 = (percentile(lat, p) for p in (50, 95, 99))
        print(
            f"requests={len(lat) + errors} ok={len(lat)} errors={errors} achieved_rps={len(lat) / wall:.1f}\n"
            f"latency ms: p50={p50:.1f} p95={p95:.1f} p99={p99:.1f} max={lat[-1]:.1f} mean={statistics.mean(lat):.1f}"
        )
        budget_hits = sum(r["response"]["trace"]["search"]["budget_exhausted"] for r in rows)
        print(f"search budget exhausted in {budget_hits}/{len(rows)} quotes")

        problems: list[str] = []
        for i, row in enumerate(rows):
            problems += [f"quote {i}: {e}" for e in check_price_result(row["request"]["lines"], row["response"])]
        print(f"invariants (cent-exact sums, bounds, trace sums): {len(rows)} responses, {len(problems)} violation(s)")

        per_version: dict[int, int] = {}
        mixed = 0
        for i, row in enumerate(rows):
            resp = row["response"]
            v = resp["ruleset_version"]
            per_version[v] = per_version.get(v, 0) + 1
            trace = resp["trace"]
            seen = {a["rule_id"] for a in trace["applied"]} | {r["rule_id"] for r in trace["rejected"]}
            if v not in rule_ids or not seen <= rule_ids[v]:
                mixed += 1
                problems.append(f"quote {i}: version {v} trace has rules outside that version")
        versions = dict(sorted(per_version.items()))
        print(f"mid-load publish: quotes per version {versions}, mixed-version quotes: {mixed}")
        if len(per_version) < 2:
            problems.append(f"mid-load publish not observed: only versions {sorted(per_version)}")

        sample = rng.sample(range(len(carts)), min(20, len(carts)))
        for i in sample:
            a, b = await asyncio.gather(
                client.post(f"{bases[0]}/quotes", json=carts[i]), client.post(f"{bases[-1]}/quotes", json=carts[i])
            )
            problems += check_trace_determinism(a.json(), b.json())
        print(f"trace determinism across replicas: {len(sample)} carts compared")

        replay_sample = rng.sample(rows, min(args.replay_sample, len(rows)))
        replays = await asyncio.gather(
            *[
                client.get(f"{bases[i % len(bases)]}/quotes/{r['response']['quote_id']}/replay")
                for i, r in enumerate(replay_sample)
            ]
        )
        for r, rep in zip(replay_sample, replays, strict=True):
            problems += (
                [f"replay: HTTP {rep.status_code}"]
                if rep.status_code != 200
                else check_replay_parity(r["response"], rep.json())
            )
        print(f"replay parity: {len(replay_sample)} quotes replayed")

        race = await redemption_race(client, bases, args.race)
        problems += race
        verdict = "OK, exactly 1 claim" if not race else race[:3]
        print(f"once-per-30-days race: {args.race} concurrent redemptions -> {verdict}")

        if args.output:
            with open(args.output, "w") as f:
                for row in rows:
                    f.write(json.dumps(row) + "\n")
            print(f"wrote {len(rows)} request/response pairs to {args.output}")

    ok = True
    if errors:
        print(f"FAIL: {errors} request error(s)")
        ok = False
    if p95 >= args.p95_budget_ms:
        print(f"FAIL: p95 {p95:.1f} ms >= {args.p95_budget_ms} ms")
        ok = False
    if problems:
        print(f"FAIL: {len(problems)} invariant violation(s); first: {problems[:5]}")
        ok = False
    print("PASS" if ok else "FAILED")
    return 0 if ok else 1


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", action="append", default=None, help="repeatable; requests round-robin across them")
    ap.add_argument("--rps", type=int, default=200)
    ap.add_argument("--duration", type=float, default=20.0)
    ap.add_argument("--warmup", type=float, default=5.0)
    ap.add_argument("--rules", type=int, default=500)
    ap.add_argument("--lines", type=int, default=30)
    ap.add_argument("--carts", type=int, default=400)
    ap.add_argument("--race", type=int, default=200)
    ap.add_argument("--replay-sample", type=int, default=200)
    ap.add_argument("--p95-budget-ms", type=float, default=50.0)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--api-key", default=os.environ.get("PROMO_ADMIN_KEY", "dev-admin-key"))
    ap.add_argument("--output", default=None, help="write request/response JSONL for harness.invariant_checker")
    args = ap.parse_args()
    args.base_url = args.base_url or ["http://localhost:8000"]
    sys.exit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
