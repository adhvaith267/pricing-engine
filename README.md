# Promotion and Pricing Engine

Best-price promotion stacking over versioned rulesets. Python 3.12, FastAPI, SQLAlchemy 2 (async) + asyncpg, PostgreSQL 16, Redis 7, Nginx. See [DESIGN.md](DESIGN.md) for the architecture and trade-offs.

## Run it

```bash
docker compose up --build        # postgres, redis, 4 x app, nginx gateway on http://localhost:8000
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

With the stack running (500 rules, 30-line carts, 200 RPS open loop, exits non-zero if p95 >= 50 ms or any invariant fails):

```bash
pip install httpx    # only dependency the harness needs on the host
python -m harness.load_test --base-url http://localhost:8000 --rps 200 --duration 20 --output results.jsonl
python -m harness.invariant_checker results.jsonl --base-url http://localhost:8000 --replay-sample 50
```

One `load_test` run does all of this:
1. Creates two 500-rule versions and publishes v1. v2 renames every rule id.
2. Sends 5 s of unmeasured warm-up at the target rate, then 20 s measured at 200 RPS, and publishes v2 halfway through.
3. Checks every response: line discounts sum exactly to the total discount, totals are within bounds, and trace savings sum correctly.
4. Checks that no quote's trace contains rule ids from a version other than the one it records.
5. Re-quotes 20 carts on different replicas and compares the traces.
6. Replays 200 old quotes, from both versions.
7. Races 200 concurrent redemptions of a once-per-30-days promo by one customer. Exactly one must win.

Harness code (`harness/`) is separate from the app: `data_generator.py` (rule builders, random carts, the 40-cart golden pack), `invariant_checker.py`, `load_test.py`.

## What was verified (Ubuntu, 12 cores, 16 GB, Docker compose stack, load from the host through Nginx)

* `pytest`: 85 passed, 0 warnings, about 8 s.
* `harness.load_test` on a warm stack: 4,000/4,000 OK, p50 9.5–10 ms, **p95 30–37 ms**, p99 64–86 ms. Every run had 0 invariant violations, 0 mixed-version quotes (about 2,000 quotes under each version), 200/200 replays matching, and exactly 1 winner of the 200-way race.
* First run on a freshly created database: **p95 46–47 ms**, which passes but with little margin. See "Known limitations".
* Before tuning, the p95 was 88–150 ms with 2 replicas, and 58–63 ms with 4. These changes brought it under 50 ms:
  1. 4 app replicas instead of 2. Pricing is CPU-bound on one event loop per replica, so requests queued behind slow solves.
  2. Quote inserts commit with `SET LOCAL synchronous_commit = off`. Quotes are previews; redemptions and claims stay fully synchronous.
  3. CPython GC tuning at startup: `gc.freeze()` plus a gen-0 threshold of 50,000. This removed 70–85 ms collection pauses.
  4. The DB pool is opened at startup, Postgres `shared_buffers` is 512 MB, and Nginx access logging is off.
  5. Bug fix: a rare 502 occurred when Nginx reused an upstream keep-alive connection that uvicorn was closing. Uvicorn's keep-alive timeout is now 65 s and Nginx's upstream keep-alive timeout is 30 s.
* Profile, measured in-process per 30-line cart against 500 rules: request parsing 0.03 ms, pricing p50 1.9 ms, p95 8.3 ms, p99 21 ms, result serialisation 0.05 ms. In Postgres (`pg_stat_statements`): quote INSERT 0.34 ms mean, claim and visit lookups 0.02 ms each. The remaining latency comes from HTTP/Nginx hops and from queueing behind slow solves on the event loop.

## Known limitations

* Semantics the brief leaves open are fixed in DESIGN.md section 3 (stackable meaning, BXGY "cheapest eligible" rule, order-rule stacking, rule-level include/exclude near thresholds).
* The search is proven optimal unless the node budget (100,000 by default) runs out. Then the best solution found so far is returned and flagged in `trace.search.budget_exhausted`. On 2,000 random 500-rule/30-line carts the budget was never hit. Bundle/BXGY variants per rule are capped (64 buy splits, 256 bundle combinations), which could only matter for a SKU that appears at many different prices in one cart.
* Pricing runs on the event loop. A heavy cart (p99 solve 21 ms) delays other requests on that replica, which causes the p99 of 64–86 ms.
* **Cold-database p95 (open issue, not finished in the time box):** the first load run against a newly created database has p95 46–47 ms, against about 32 ms afterwards. Restarting only the app containers, or only Postgres with its data kept, gives the fast number, so the cost is tied to an empty database rather than cold processes. Query execution times are identical in both cases. The leading hypothesis is frequent autovacuum ANALYZE on the small, fast-growing `quotes` table (default trigger 50 rows + 10%), which invalidates cached plans on all 80 pooled connections. The planned fix is per-table autovacuum settings for the append-only `quotes` table. This was not verified.
* Quote rows are committed asynchronously. A Postgres crash can lose the last fraction of a second of quotes; redeeming a lost quote returns 404 and the client re-quotes. Orders, claims and visits are never committed asynchronously.
* Latency numbers come from one 12-core laptop. On smaller machines, scale `app` replicas up (`docker compose up --scale app=N`).
* The visit count is fixed at quote time; two concurrent redemptions can both qualify for the same nth-visit promo unless it also has `once_per_30_days`.
* No authentication, rate limiting, migrations tool or metrics endpoint.

## With another week

* Confirm and fix the cold-database p95 (autovacuum tuning on `quotes`), add the load test to CI, and test on smaller hosts.
* Move solving to a process pool and decompose the search into independent components (rules touching disjoint SKUs) to cut budget exhaustion further.
* Alembic migrations, Prometheus metrics (solve time, nodes, budget hits, cache version), structured logs with quote ids.
* Re-check the visit count under a lock at redeem time, and add per-customer redemption limits beyond 30 days.
* Rule authoring checks (shadowed or unreachable rules, conflicting exclusivity groups) at `POST /rulesets`, and a time-range simulation that streams its results.
