"""Partial-return refunds, immutable replay, claim release on cancel, simulation and API validation."""

from __future__ import annotations

from harness.data_generator import item_fixed, item_pct, line, nth_visit, threshold
from harness.invariant_checker import check_price_result, check_replay_parity
from tests.conftest import Cluster

THREE_LINES = [line("1", "A", 1000), line("2", "B", 1000), line("3", "C", 1000)]


async def _order(cluster: Cluster, lines, customer: str | None = None, order_id: str | None = None):
    body = {"lines": lines, **({"customer": {"customer_id": customer}} if customer else {})}
    quote = (await cluster.client(0).post("/quotes", json=body)).json()
    resp = await cluster.client(1).post("/orders/redeem", json={"quote_id": quote["quote_id"], "order_id": order_id})
    assert resp.status_code == 200, resp.text
    return quote, resp.json()


async def test_split_ten_dollars_and_refund_exact_net_paid(cluster: Cluster):
    await cluster.create_and_publish([threshold("t", 3000, cents=1000)])
    quote, order = await _order(cluster, THREE_LINES)
    assert [ln["allocated_discount_cents"] for ln in quote["lines"]] == [333, 333, 334]
    assert [ln["net_paid_cents"] for ln in quote["lines"]] == [667, 667, 666]
    assert check_price_result(THREE_LINES, quote) == []
    oid = order["order_id"]

    r3 = await cluster.client(0).post(f"/orders/{oid}/returns", json={"items": [{"line_id": "3"}]})
    assert r3.status_code == 200 and r3.json()["refund_cents"] == 666  # $6.66 for the 334-cent-discounted line

    again = await cluster.client(1).post(f"/orders/{oid}/returns", json={"items": [{"line_id": "3"}]})
    assert again.status_code == 409  # cannot refund the same unit twice

    both = await cluster.client(1).post(f"/orders/{oid}/returns", json={"items": [{"line_id": "1"}, {"line_id": "2"}]})
    assert both.json()["refund_cents"] == 1334
    assert order["quote"]["final_total_cents"] == 666 + 1334  # everything refunded, to the cent


async def test_partial_quantity_returns_sum_to_net_paid(cluster: Cluster):
    await cluster.create_and_publish([threshold("t", 3000, cents=1000)])
    _, order = await _order(cluster, [line("1", "A", 1000, 3)])  # net paid 2000 over 3 units
    oid = order["order_id"]
    parts = []
    for qty in (1, 1, 1):
        r = await cluster.client(0).post(f"/orders/{oid}/returns", json={"items": [{"line_id": "1", "quantity": qty}]})
        assert r.status_code == 200, r.text
        parts.append(r.json()["refund_cents"])
    assert parts == [666, 667, 667] and sum(parts) == 2000
    assert (
        await cluster.client(0).post(f"/orders/{oid}/returns", json={"items": [{"line_id": "1"}]})
    ).status_code == 409


async def test_return_validation(cluster: Cluster):
    await cluster.create_and_publish([item_pct("p", ["A"], 1000)])
    _, order = await _order(cluster, [line("1", "A", 1000)])
    oid = order["order_id"]
    assert (
        await cluster.client(0).post(f"/orders/{oid}/returns", json={"items": [{"line_id": "nope"}]})
    ).status_code == 422
    assert (
        await cluster.client(0).post("/orders/missing/returns", json={"items": [{"line_id": "1"}]})
    ).status_code == 404
    assert (await cluster.client(0).post(f"/orders/{oid}/returns", json={"items": []})).status_code == 422


async def test_replay_is_immutable_across_new_ruleset_versions(cluster: Cluster):
    v1 = await cluster.create_and_publish([item_pct("p", ["A"], 1000)])
    lines = [line("1", "A", 1000, 2)]
    old = (await cluster.client(0).post("/quotes", json={"lines": lines})).json()
    assert old["ruleset_version"] == v1 and old["final_total_cents"] == 1800

    v2 = await cluster.create_and_publish([item_pct("p", ["A"], 5000), item_pct("extra", ["A"], 100)], via=1)
    new = (await cluster.client(0).post("/quotes", json={"lines": lines})).json()
    assert new["ruleset_version"] == v2 and new["final_total_cents"] == 1000

    for i in range(2):  # both replicas replay under v1, bit for bit
        replay = await cluster.client(i).get(f"/quotes/{old['quote_id']}/replay")
        assert replay.status_code == 200
        assert check_replay_parity(old, replay.json()) == []
        assert replay.json()["ruleset_version"] == v1
    assert (await cluster.client(0).get("/quotes/unknown/replay")).status_code == 404


async def test_cancel_releases_claim_so_promo_is_available_again(cluster: Cluster):
    await cluster.create_and_publish([item_pct("once", ["A"], 5000, once_per_30_days=True)])
    lines = [line("1", "A", 2000)]
    _, first = await _order(cluster, lines, "cust", "o1")
    _, second = await _order(cluster, lines, "cust", "o2")
    assert first["quote"]["final_total_cents"] == 1000
    assert second["quote"]["final_total_cents"] == 2000 and not second["repriced"]  # quoted after the claim

    cancelled = await cluster.client(0).post("/orders/o1/cancel")
    assert cancelled.json() == {"order_id": "o1", "status": "cancelled", "released_claims": 1}
    assert (await cluster.client(1).post("/orders/o1/cancel")).json()["released_claims"] == 0  # idempotent
    assert (await cluster.client(0).post("/orders/o1/returns", json={"items": [{"line_id": "1"}]})).status_code == 409

    _, third = await _order(cluster, lines, "cust", "o3")
    assert third["quote"]["final_total_cents"] == 1000 and not third["repriced"]
    assert (await cluster.client(0).post("/orders/nope/cancel")).status_code == 404


async def test_quote_alone_never_claims(cluster: Cluster):
    await cluster.create_and_publish([item_pct("once", ["A"], 5000, once_per_30_days=True)])
    body = {"lines": [line("1", "A", 2000)], "customer": {"customer_id": "cust"}}
    for _ in range(3):
        assert (await cluster.client(0).post("/quotes", json=body)).json()["final_total_cents"] == 1000
    assert await cluster.scalar("SELECT count(*) FROM redemption_claims") == 0
    anon = (await cluster.client(0).post("/quotes", json={"lines": [line("1", "A", 2000)]})).json()
    assert {"rule_id": "once", "reason": "customer_required"} in anon["trace"]["rejected"]


async def test_nth_visit_uses_orders_recorded_this_month(cluster: Cluster):
    await cluster.create_and_publish([nth_visit("third", 3, bps=1000)])
    lines = [line("1", "A", 5000)]
    totals = []
    for i in range(4):
        quote, _ = await _order(cluster, lines, "cust", f"v{i}")
        totals.append(quote["final_total_cents"])
    assert totals == [5000, 5000, 4500, 5000]  # only the 3rd visit of the month is discounted


async def test_simulation_is_read_only_and_reports_deltas(cluster: Cluster):
    await cluster.create_and_publish([item_pct("p", ["A"], 1000)])
    ids = []
    for qty in (1, 2, 3):
        ids.append(
            (await cluster.client(0).post("/quotes", json={"lines": [line("1", "A", 1000, qty)]})).json()["quote_id"]
        )
    ids.append((await cluster.client(0).post("/quotes", json={"lines": [line("1", "Z", 777)]})).json()["quote_id"])
    quotes_before = await cluster.scalar("SELECT count(*) FROM quotes")

    draft = {"rules": [item_pct("p", ["A"], 3000), item_fixed("z", ["Z"], 77)]}
    resp = await cluster.client(1).post("/rulesets/simulate", json={"ruleset": draft, "quote_ids": ids})
    assert resp.status_code == 200, resp.text
    sim = resp.json()
    assert sim["quotes_evaluated"] == 4 and sim["quotes_changed"] == 4
    assert sim["baseline_revenue_cents"] == (900 + 1800 + 2700 + 777)
    assert sim["simulated_revenue_cents"] == (700 + 1400 + 2100 + 700)
    assert sim["revenue_delta_cents"] == (700 + 1400 + 2100 + 700) - (900 + 1800 + 2700 + 777) == -1277
    assert sim["discount_delta_cents"] == -sim["revenue_delta_cents"]
    assert {d["quote_id"] for d in sim["per_quote"]} == set(ids)
    assert await cluster.scalar("SELECT count(*) FROM quotes") == quotes_before  # nothing persisted
    assert await cluster.scalar("SELECT count(*) FROM ruleset_versions") == 1

    window = await cluster.client(0).post(
        "/rulesets/simulate", json={"ruleset": draft, "since": "2000-01-01T00:00:00Z"}
    )
    assert window.json()["quotes_evaluated"] == 4


async def test_ruleset_validation_and_publish_errors(cluster: Cluster):
    dup = await cluster.client(0).post(
        "/rulesets", json={"rules": [item_pct("x", ["A"], 100), item_pct("x", ["B"], 100)]}
    )
    assert dup.status_code == 422
    bad_type = await cluster.client(0).post("/rulesets", json={"rules": [{"id": "x", "type": "NOPE"}]})
    assert bad_type.status_code == 422
    floaty = await cluster.client(0).post("/rulesets", json={"rules": [item_pct("x", ["A"], 100.5)]})
    assert floaty.status_code == 422
    both = await cluster.client(0).post(
        "/rulesets", json={"rules": [{**threshold("t", 100, cents=5), "percent_bps": 5}]}
    )
    assert both.status_code == 422
    assert (await cluster.client(0).post("/rulesets/999/publish")).status_code == 404
    # No active ruleset yet -> pricing is unavailable rather than wrong.
    assert (await cluster.client(0).post("/quotes", json={"lines": [line("1", "A", 100)]})).status_code == 503
    assert (await cluster.client(0).post("/quotes", json={"lines": [line("1", "A", 1.5)]})).status_code == 422
