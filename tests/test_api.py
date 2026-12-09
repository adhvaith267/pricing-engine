"""API surface: key roles, request ids, metrics, authoring warnings."""

from __future__ import annotations

import pytest

from app.config import Settings
from app.domain.rule_checks import check_ruleset
from app.domain.schemas import RuleSetDefinition
from app.main import create_app
from harness.data_generator import item_fixed, item_pct, line, threshold
from tests.conftest import ADMIN_KEY, CLIENT_KEY, Cluster

QUOTE = {"lines": [line("1", "A", 1000)]}


async def test_keys_and_roles(cluster: Cluster):
    await cluster.create_and_publish([item_pct("p", ["A"], 1000)])
    ruleset = {"name": "x", "rules": [item_pct("p", ["A"], 2000)]}
    async with (
        cluster.raw_client(0) as anon,
        cluster.raw_client(0, "wrong") as wrong,
        cluster.raw_client(0, CLIENT_KEY) as till,
        cluster.raw_client(1, ADMIN_KEY) as marketing,
    ):
        assert (await anon.post("/quotes", json=QUOTE)).status_code == 401
        assert (await wrong.post("/quotes", json=QUOTE)).status_code == 401
        assert (await anon.get("/health")).status_code == 200  # probes need no key

        quote = await till.post("/quotes", json=QUOTE)
        assert quote.status_code == 200 and quote.json()["final_total_cents"] == 900
        assert (await till.get(f"/quotes/{quote.json()['quote_id']}/replay")).status_code == 200
        assert (await till.post("/rulesets", json=ruleset)).status_code == 403
        assert (await till.post("/rulesets/1/publish")).status_code == 403

        assert (await marketing.post("/rulesets", json=ruleset)).status_code == 201
        assert (await marketing.post("/quotes", json=QUOTE)).status_code == 200  # admin can do client work


async def test_request_id_is_echoed_or_generated(cluster: Cluster):
    await cluster.create_and_publish([item_pct("p", ["A"], 1000)])
    given = await cluster.client(0).post("/quotes", json=QUOTE, headers={"X-Request-ID": "till-4.order-77"})
    assert given.headers["x-request-id"] == "till-4.order-77"
    bad = await cluster.client(0).post("/quotes", json=QUOTE, headers={"X-Request-ID": "has spaces & junk"})
    assert len(bad.headers["x-request-id"]) == 32 and bad.headers["x-request-id"] != "has spaces & junk"


async def test_metrics_use_route_templates(cluster: Cluster):
    await cluster.create_and_publish([item_pct("p", ["A"], 1000)])
    q = (await cluster.client(0).post("/quotes", json=QUOTE)).json()
    await cluster.client(0).get(f"/quotes/{q['quote_id']}/replay")
    text = (await cluster.client(0).get("/metrics")).text
    assert 'route="/quotes/{quote_id}/replay"' in text
    assert q["quote_id"] not in text  # raw ids never become labels
    assert "promo_active_ruleset_version" in text and "promo_search_nodes_bucket" in text


async def test_create_returns_authoring_warnings_and_validate_saves_nothing(cluster: Cluster):
    rules = [
        item_pct("big", ["A", "B"], 3000),
        item_pct("small", ["A"], 1000),  # dominated by big
        threshold("everyone", 0, cents=100),
        {**item_pct("lonely", ["C"], 500), "exclusivity_group": "typo-grp"},
    ]
    resp = await cluster.client(0).post("/rulesets/validate", json={"rules": rules})
    assert resp.status_code == 200
    codes = {(w["rule_id"], w["code"]) for w in resp.json()["warnings"]}
    assert codes == {
        ("small", "dominated_rule"),
        ("everyone", "applies_to_every_cart"),
        ("lonely", "single_member_exclusivity_group"),
    }
    assert await cluster.scalar("SELECT count(*) FROM ruleset_versions") == 0
    created = await cluster.client(0).post("/rulesets", json={"rules": rules})
    assert created.status_code == 201 and len(created.json()["warnings"]) == 3


def test_dominance_check_ignores_rules_that_can_be_switched_off():
    # A rule in an exclusivity group, a once-per-30-days rule, or a stackable rule can be absent from
    # the best price, so it never makes another rule unreachable.
    for extra in ({"exclusivity_group": "g"}, {"once_per_30_days": True}, {"stackable": True}):
        rules = [{**item_fixed("big", ["A"], 500), **extra}, item_fixed("small", ["A"], 100)]
        warnings = check_ruleset(RuleSetDefinition.model_validate({"rules": rules}))
        assert not [w for w in warnings if w.code == "dominated_rule"], extra


def test_app_refuses_to_start_without_an_admin_key():
    with pytest.raises(RuntimeError, match="ADMIN_API_KEYS"):
        create_app(Settings(admin_api_keys=" , "))
