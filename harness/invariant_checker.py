"""Invariant checks over quote responses: cent-exact sums, trace determinism, replay parity and
the one-claim-per-customer-per-promo limit.

Library use:  ``check_price_result(request_lines, response)`` returns a list of violations.
CLI use:      ``python -m harness.invariant_checker results.jsonl [--base-url URL --replay-sample 50]``
              where each JSONL row is ``{"request": {...}, "response": {...}}``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import Counter
from typing import Any

from pydantic import BaseModel


def _as_dict(obj: Any) -> dict[str, Any]:
    return obj.model_dump(mode="json") if isinstance(obj, BaseModel) else obj


def _has_float(x: Any) -> bool:
    if isinstance(x, float):
        return True
    if isinstance(x, dict):
        return any(_has_float(v) for v in x.values())
    if isinstance(x, list | tuple):
        return any(_has_float(v) for v in x)
    return False


def check_price_result(request_lines: list[dict[str, Any]], result: Any) -> list[str]:
    """Cent-exact structural invariants for one priced cart."""
    r = _as_dict(result)
    errs: list[str] = []
    if _has_float(r):
        errs.append("float value in response")
    req = {ln["line_id"]: ln for ln in request_lines}
    lines = r["lines"]
    if [ln["line_id"] for ln in lines] != [ln["line_id"] for ln in request_lines]:
        errs.append("response lines differ from request lines")

    subtotal = 0
    for ln in lines:
        src = req.get(ln["line_id"])
        sub = ln["unit_price_cents"] * ln["quantity"]
        subtotal += sub
        if src and (src["unit_price_cents"], src["quantity"]) != (ln["unit_price_cents"], ln["quantity"]):
            errs.append(f"{ln['line_id']}: price/quantity altered")
        if ln["subtotal_cents"] != sub:
            errs.append(f"{ln['line_id']}: subtotal {ln['subtotal_cents']} != {sub}")
        if not 0 <= ln["allocated_discount_cents"] <= ln["subtotal_cents"]:
            errs.append(f"{ln['line_id']}: discount {ln['allocated_discount_cents']} outside [0, subtotal]")
        if ln["net_paid_cents"] != ln["subtotal_cents"] - ln["allocated_discount_cents"]:
            errs.append(f"{ln['line_id']}: net_paid != subtotal - discount")

    total_disc = sum(ln["allocated_discount_cents"] for ln in lines)
    if r["subtotal_cents"] != subtotal:
        errs.append(f"subtotal {r['subtotal_cents']} != sum of lines {subtotal}")
    if r["discount_cents"] != total_disc:
        errs.append(f"discount {r['discount_cents']} != sum of line discounts {total_disc}")
    if r["final_total_cents"] != r["subtotal_cents"] - r["discount_cents"]:
        errs.append("final_total != subtotal - discount")
    if r["final_total_cents"] != sum(ln["net_paid_cents"] for ln in lines):
        errs.append("final_total != sum of net_paid")

    applied = r["trace"]["applied"]
    if sum(a["saving_cents"] for a in applied) != r["discount_cents"]:
        errs.append("sum of applied savings != discount")
    for a in applied:
        if a["line_allocations"] and sum(a["line_allocations"].values()) != a["saving_cents"]:
            errs.append(f"{a['rule_id']}: line allocations != saving")
        for uid in a["unit_ids"]:
            line_id, _, idx = uid.rpartition("#")
            if line_id not in req or not idx.isdigit() or int(idx) >= req[line_id]["quantity"]:
                errs.append(f"{a['rule_id']}: bad unit id {uid}")
    overlap = {a["rule_id"] for a in applied} & {x["rule_id"] for x in r["trace"]["rejected"]}
    if overlap:
        errs.append(f"rules both applied and rejected: {sorted(overlap)}")
    return errs


def strip_volatile(quote: Any) -> dict[str, Any]:
    q = dict(_as_dict(quote))
    q.pop("quote_id", None)
    return q


def check_trace_determinism(first: Any, second: Any) -> list[str]:
    """Two quotes for the same cart/context/version must be identical apart from the quote id."""
    a, b = strip_volatile(first), strip_volatile(second)
    return [] if a == b else [f"non-deterministic result: {a['final_total_cents']} vs {b['final_total_cents']}"]


def check_replay_parity(quote: Any, replay: dict[str, Any]) -> list[str]:
    q = _as_dict(quote)
    errs = []
    if not replay.get("parity"):
        errs.append("replay did not report parity")
    if replay.get("final_total_cents") != q["final_total_cents"]:
        errs.append(f"replay total {replay.get('final_total_cents')} != {q['final_total_cents']}")
    if replay.get("trace") != q["trace"]:
        errs.append("replay trace differs from the original trace")
    if replay.get("ruleset_version") != q["ruleset_version"]:
        errs.append("replay used a different ruleset version")
    return errs


def check_single_claim(redemptions: list[dict[str, Any]], promo_rule_id: str, customers: list[str | None]) -> list[str]:
    """At most one placed order per customer may carry ``promo_rule_id`` (a once-per-30-days promo)."""
    wins: Counter[str | None] = Counter()
    for customer, order in zip(customers, redemptions, strict=True):
        applied = {a["rule_id"] for a in order["quote"]["trace"]["applied"]}
        if order["status"] == "placed" and promo_rule_id in applied:
            wins[customer] += 1
    return [f"customer {c} redeemed {promo_rule_id} {n} times" for c, n in wins.items() if n > 1]


# --------------------------------------------------------------------------- CLI


async def _replay_sample(base_url: str, rows: list[dict[str, Any]], sample: int, api_key: str) -> list[str]:
    import httpx

    errs: list[str] = []
    async with httpx.AsyncClient(base_url=base_url, timeout=30, headers={"X-API-Key": api_key}) as client:
        for row in rows[:sample]:
            resp = await client.get(f"/quotes/{row['response']['quote_id']}/replay")
            if resp.status_code != 200:
                errs.append(f"replay {row['response']['quote_id']}: HTTP {resp.status_code}")
            else:
                errs += check_replay_parity(row["response"], resp.json())
    return errs


def check_rows(rows: list[dict[str, Any]]) -> list[str]:
    errs: list[str] = []
    for i, row in enumerate(rows):
        errs += [f"row {i}: {e}" for e in check_price_result(row["request"]["lines"], row["response"])]
    return errs


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("results", help="JSONL file of request/response pairs")
    ap.add_argument("--base-url", help="if set, replay a sample of quotes against this server")
    ap.add_argument("--replay-sample", type=int, default=50)
    ap.add_argument("--api-key", default=os.environ.get("PROMO_API_KEY", "dev-client-key"))
    args = ap.parse_args(argv)

    with open(args.results) as f:
        rows = [json.loads(line) for line in f if line.strip()]
    errs = check_rows(rows)
    if args.base_url:
        errs += asyncio.run(_replay_sample(args.base_url, rows, args.replay_sample, args.api_key))
    print(f"checked {len(rows)} responses: {len(errs)} violation(s)")
    for e in errs[:20]:
        print("  -", e)
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
