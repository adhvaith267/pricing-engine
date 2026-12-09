"""Multi-replica behaviour: one winner for once-per-30-days and Nth visit, atomic version publishing under load."""

from __future__ import annotations

import asyncio

from harness.data_generator import item_pct, line, nth_visit
from harness.invariant_checker import check_price_result, check_replay_parity, check_single_claim
from tests.conftest import Cluster

PROMO = "once50"


async def test_health_reports_replica_version_and_dependencies(cluster: Cluster):
    version = await cluster.create_and_publish([item_pct("p", ["A"], 1000)])
    for i, name in enumerate(("replica-1", "replica-2")):
        body = (await cluster.client(i).get("/health")).json()
        assert body == {
            "status": "ok",
            "replica_id": name,
            "active_ruleset_version": version,
            "db": "ok",
            "redis": "ok",
        }


async def test_200_concurrent_redemptions_exactly_one_winner(cluster: Cluster):
    rules = [item_pct(PROMO, ["A"], 5000, once_per_30_days=True)]
    await cluster.create_and_publish(rules)
    lines = [line("1", "A", 2000)]
    body = {"lines": lines, "customer": {"customer_id": "cust-1"}}

    quotes = await asyncio.gather(*[cluster.client(i).post("/quotes", json=body) for i in range(200)])
    assert {q.json()["final_total_cents"] for q in quotes} == {1000}  # every quote sees the promo

    redeems = await asyncio.gather(
        *[
            cluster.client(i).post("/orders/redeem", json={"quote_id": q.json()["quote_id"], "order_id": f"order-{i}"})
            for i, q in enumerate(quotes)
        ]
    )
    assert [r.status_code for r in redeems] == [200] * 200
    orders = [r.json() for r in redeems]

    winners = [o for o in orders if any(a["rule_id"] == PROMO for a in o["quote"]["trace"]["applied"])]
    losers = [o for o in orders if o not in winners]
    assert len(winners) == 1
    assert winners[0]["quote"]["final_total_cents"] == 1000 and not winners[0]["repriced"]
    assert len(losers) == 199
    for o in losers:
        assert o["repriced"] is True
        assert o["quote"]["final_total_cents"] == 2000  # valid fallback price without the promo
        assert {"rule_id": PROMO, "reason": "already_redeemed_30d"} in o["quote"]["trace"]["rejected"]
        assert check_price_result(lines, o["quote"]) == []

    assert check_single_claim(orders, PROMO, ["cust-1"] * 200) == []
    assert await cluster.scalar("SELECT count(*) FROM redemption_claims WHERE rule_id = :r", r=PROMO) == 1
    assert await cluster.scalar("SELECT count(*) FROM orders") == 200

    # Re-priced quotes are persisted and replayable.
    replay = await cluster.client(1).get(f"/quotes/{losers[0]['quote']['quote_id']}/replay")
    assert replay.status_code == 200 and replay.json()["parity"] is True


async def test_redeem_is_idempotent_per_order_id(cluster: Cluster):
    await cluster.create_and_publish([item_pct(PROMO, ["A"], 5000, once_per_30_days=True)])
    q = (
        await cluster.client(0).post(
            "/quotes", json={"lines": [line("1", "A", 2000)], "customer": {"customer_id": "c"}}
        )
    ).json()
    first, second = await asyncio.gather(
        cluster.client(0).post("/orders/redeem", json={"quote_id": q["quote_id"], "order_id": "same"}),
        cluster.client(1).post("/orders/redeem", json={"quote_id": q["quote_id"], "order_id": "same"}),
    )
    assert first.status_code == second.status_code == 200
    assert first.json()["quote"]["final_total_cents"] == second.json()["quote"]["final_total_cents"] == 1000
    assert await cluster.scalar("SELECT count(*) FROM redemption_claims") == 1


async def test_publish_mid_traffic_has_no_mixed_version_quotes(cluster: Cluster):
    v1 = await cluster.create_and_publish([item_pct("p", ["A"], 1000)], name="v1")  # 10% -> 100
    created = await cluster.client(0).post("/rulesets", json={"name": "v2", "rules": [item_pct("p", ["A"], 2000)]})
    v2 = created.json()["version"]  # 20% -> 200
    body = {"lines": [line("1", "A", 1000)]}
    expected_discount = {v1: 100, v2: 200}

    async def fire(i: int):
        return await cluster.client(i).post("/quotes", json=body)

    async def publisher():
        await asyncio.sleep(0.05)
        return await cluster.client(1).post(f"/rulesets/{v2}/publish")

    before = [asyncio.create_task(fire(i)) for i in range(150)]
    pub = asyncio.create_task(publisher())
    during = [asyncio.create_task(fire(i)) for i in range(150, 450)]
    await asyncio.sleep(0)
    results = await asyncio.gather(*before, *during)
    assert (await pub).status_code == 200
    await cluster.wait_for_version(v2)
    after = await asyncio.gather(*[fire(i) for i in range(100)])

    quotes = [r.json() for r in [*results, *after]]
    assert all(r.status_code == 200 for r in [*results, *after])
    for q in quotes:  # each quote is internally consistent with exactly one ruleset version
        assert q["ruleset_version"] in expected_discount
        assert q["discount_cents"] == expected_discount[q["ruleset_version"]]
        assert [a["rule_id"] for a in q["trace"]["applied"]] == ["p"]
    assert {q["ruleset_version"] for q in quotes[-100:]} == {v2}  # post-convergence traffic is all v2
    assert {q["ruleset_version"] for q in quotes} == {v1, v2}

    # 200 historical replays, spread over both replicas, must all match 100%.
    sample = quotes[::2][:200]
    replays = await asyncio.gather(
        *[cluster.client(i).get(f"/quotes/{q['quote_id']}/replay") for i, q in enumerate(sample)]
    )
    assert len(sample) == 200
    for q, r in zip(sample, replays, strict=True):
        assert r.status_code == 200
        assert check_replay_parity(q, r.json()) == []


async def test_stale_publish_message_cannot_roll_back_a_replica(cluster: Cluster):
    v1 = await cluster.create_and_publish([item_pct("p", ["A"], 1000)])
    v2 = await cluster.create_and_publish([item_pct("p", ["A"], 2000)])
    manager = cluster.replicas[0].client._transport.app.state.container.manager  # type: ignore[attr-defined]
    stale = manager.cache.lookup(v1)
    assert stale is not None and stale.seq < manager.cache.active.seq
    assert manager.cache.swap(stale) is False
    assert manager.cache.active.version == v2


async def test_concurrent_orders_cannot_both_be_the_nth_visit(cluster: Cluster):
    await cluster.create_and_publish([nth_visit("third", 3, bps=1000)])
    lines = [line("1", "A", 5000)]
    body = {"lines": lines, "customer": {"customer_id": "regular"}}
    for _ in range(2):  # visits 1 and 2 this month
        q = (await cluster.client(0).post("/quotes", json=body)).json()
        assert (await cluster.client(1).post("/orders/redeem", json={"quote_id": q["quote_id"]})).status_code == 200

    quotes = [(await cluster.client(i).post("/quotes", json=body)).json() for i in range(40)]
    assert {q["final_total_cents"] for q in quotes} == {4500}  # every quote thinks it is visit 3
    redeems = await asyncio.gather(
        *[cluster.client(i).post("/orders/redeem", json={"quote_id": q["quote_id"]}) for i, q in enumerate(quotes)]
    )
    assert [r.status_code for r in redeems] == [200] * 40
    orders = [r.json() for r in redeems]
    winners = [o for o in orders if o["quote"]["final_total_cents"] == 4500]
    assert len(winners) == 1 and not winners[0]["repriced"]
    for o in orders:
        if o is not winners[0]:
            assert o["repriced"] and o["quote"]["final_total_cents"] == 5000
            assert {"rule_id": "third", "reason": "visit_count_mismatch"} in o["quote"]["trace"]["rejected"]
    assert await cluster.scalar("SELECT count(*) FROM customer_visits WHERE customer_id = 'regular'") == 42


async def test_client_supplied_visit_count_is_used_as_given_at_redeem(cluster: Cluster):
    await cluster.create_and_publish([nth_visit("third", 3, bps=1000)])
    body = {"lines": [line("1", "A", 5000)], "customer": {"customer_id": "loyal", "visit_count": 3}}
    for _ in range(2):
        q = (await cluster.client(0).post("/quotes", json=body)).json()
        assert q["final_total_cents"] == 4500
        order = (await cluster.client(1).post("/orders/redeem", json={"quote_id": q["quote_id"]})).json()
        assert order["repriced"] is False and order["quote"]["final_total_cents"] == 4500
