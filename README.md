# Promotion and Pricing Engine

Best-price promotion stacking over versioned rulesets. Python 3.12, FastAPI, SQLAlchemy 2 (async) + asyncpg, PostgreSQL 16, Redis 7, Nginx. See [DESIGN.md](DESIGN.md) for the architecture and trade-offs.

## Run it

```bash
docker compose up --build        # postgres, redis, 2 x app, nginx gateway on http://localhost:8000
curl localhost:8000/health       # replica id, active ruleset version, db/redis status (alternates between replicas)
```

Try it:

```bash
# 1. create + publish a ruleset
curl -s localhost:8000/rulesets -H 'content-type: application/json' -d '{
  "name": "demo",
  "rules": [
    {"id":"bundle","type":"BUNDLE_PRICE","required_items":{"shirt":1,"hat":1},"bundle_price_cents":3000},
    {"id":"s35","type":"ITEM_PERCENT","target_skus":["shirt"],"percent_bps":3500},
    {"id":"h35","type":"ITEM_PERCENT","target_skus":["hat"],"percent_bps":3500}
  ]}'
curl -s -X POST localhost:8000/rulesets/1/publish

# 2. quote (bundle saves 1000, the two item discounts save 1400, so the item discounts win)
curl -s localhost:8000/quotes -H 'content-type: application/json' -d '{
  "lines":[{"line_id":"1","sku":"shirt","unit_price_cents":2000,"quantity":1},
           {"line_id":"2","sku":"hat","unit_price_cents":2000,"quantity":1}],
  "customer":{"customer_id":"alice"}}'

# 3. replay, redeem, return
curl -s localhost:8000/quotes/<quote_id>/replay
curl -s localhost:8000/orders/redeem -H 'content-type: application/json' -d '{"quote_id":"<quote_id>"}'
curl -s localhost:8000/orders/<order_id>/returns -H 'content-type: application/json' -d '{"items":[{"line_id":"1"}]}'
```

Endpoints: `GET /health`, `POST /rulesets`, `POST /rulesets/{version}/publish`, `POST /rulesets/simulate`, `POST /quotes`, `GET /quotes/{id}/replay`, `POST /orders/redeem`, `POST /orders/{id}/cancel`, `POST /orders/{id}/returns`. Interactive docs: `http://localhost:8000/docs`.

## Tests

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest
```

By default the integration tests start a real PostgreSQL 16 via the `pgserver` package and use an in-process fakeredis server shared by two app replicas, so no Docker is needed. To run against real services instead (for example the compose ones), set `TEST_DATABASE_URL=postgresql+asyncpg://promo:promo@localhost:5432/promo` and `TEST_REDIS_URL=redis://localhost:6379/0` (the tests truncate the tables).

| File | Covers |
|---|---|
| `tests/test_golden_pack.py` | 40 hand-computed carts, 10 adversarial for greedy pricing, 1,000-run tie-break stability, node-budget fallback |
| `tests/test_properties.py` | Hypothesis, 500 examples each: exact-sum split, determinism, monotonicity, brute-force optimality oracle |
| `tests/test_concurrency.py` | 200 concurrent redemptions over 2 replicas (exactly 1 winner), publish mid-traffic with no mixed versions, 200 replays |
| `tests/test_returns_replay.py` | $10.00 over 3×$10.00 refunds 666 for the 334-discounted line, partial quantities, replay immutability, cancel, simulation, validation |

## Load test and invariants

With the stack running (500 rules, 30-line carts, 200 RPS, exits non-zero if p95 >= 50 ms or any invariant fails):

```bash
python -m harness.load_test --base-url http://localhost:8000 --rps 200 --duration 20 --output results.jsonl
python -m harness.invariant_checker results.jsonl --base-url http://localhost:8000 --replay-sample 50
```

`load_test` also re-quotes a sample for determinism, replays a sample, and races 50 concurrent redemptions of a once-per-30-days promo. Pass `--base-url` several times to bypass the gateway and round-robin across replicas.

## What was verified

Run on one Linux machine without Docker: `pytest` (all suites above, zero warnings), and the load test against two uvicorn replicas on real PostgreSQL 16 with a Redis-protocol server (fakeredis TCP) and no Nginx. Result at 200 RPS over 20 s (4,000 requests): 0 errors, p50 7.5–7.9 ms, p95 26–33 ms, p99 58–60 ms, 0 invariant violations, replay parity on sampled quotes, and exactly one claim in the 50-way race. The `Dockerfile`, `docker-compose.yml` and `nginx.conf` were written but not executed in this environment, and nothing was measured through Nginx or against a real Redis server.

## Known limitations

* Semantics the brief leaves open are fixed in DESIGN.md section 3 (stackable meaning, BXGY "cheapest eligible" rule, order-rule stacking, rule-level include/exclude near thresholds).
* The search is proven optimal unless the node budget (100,000 by default) runs out. Then the best solution found so far is returned and flagged in `trace.search.budget_exhausted`. On 2,000 random 500-rule/30-line carts the budget was never hit. Bundle/BXGY variants per rule are capped (64 buy splits, 256 bundle combinations), which could only matter for a SKU that appears at many different prices in one cart.
* Pricing runs on the event loop. A heavy cart delays other requests on that replica by its solve time.
* The visit count is fixed at quote time; two concurrent redemptions can both qualify for the same nth-visit promo unless it also has `once_per_30_days`.
* No authentication, rate limiting, migrations tool or metrics endpoint.

## With another week

* Run and tune the full compose stack (Nginx keep-alive, pool sizes) and add the load test to CI.
* Move solving to a process pool and decompose the search into independent components (rules touching disjoint SKUs) to cut budget exhaustion further.
* Alembic migrations, Prometheus metrics (solve time, nodes, budget hits, cache version), structured logs with quote ids.
* Re-check the visit count under a lock at redeem time, and add per-customer redemption limits beyond 30 days.
* Rule authoring checks (shadowed or unreachable rules, conflicting exclusivity groups) at `POST /rulesets`, and a time-range simulation that streams its results.
