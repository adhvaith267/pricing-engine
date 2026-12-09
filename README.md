# Promotion and Pricing Engine

Best-price promotion stacking over versioned rulesets. Python 3.12, FastAPI, SQLAlchemy 2 (async) + asyncpg, PostgreSQL 16, Redis 7, Nginx. See [DESIGN.md](DESIGN.md) for the architecture and trade-offs.

## Changes after the submission

The version emailed at 12:00 on 9 December 2026 is commit `81ff5b1`. Changes since then:

| Change | Why | Result |
|---|---|---|
| Pricing moved into worker processes (`app/services/pricer.py`, `PRICING_WORKERS`). Compose now runs 2 replicas × 4 workers instead of 4 replicas | On a single event loop, every request queued behind a slow cart: p99 was 64–117 ms, and p95 was 46–47 ms on the first run against a new database | p95 about 30 ms and p99 about 50–60 ms on every run, the first run included |
| Buy-X-get-Y fix (`_bxgy_cand` in `app/domain/matcher.py`) | Bug found by the Hypothesis brute-force check: rule "buy 1 C, get 1 of {C, A} at 50%", cart C, C, A, A. The engine discounted a C, leaving no C to buy for a second application, so it charged 350 instead of 300. The submitted code has this bug | Among equal-price items, the ones that can't count as the "buy" item are made free first. The brute-force checks pass 3,000–5,000 random examples each |
| Pure pricing moved to `app/domain/pricing.py` | So the worker processes import only domain code | No behaviour change |

Other features were added after the submission and then removed, to keep the code to what the brief asks for. They were API keys, rate limits, Prometheus metrics, JSON logs, rule authoring checks, Alembic migrations, and an Nth-visit lock at redeem. They are still in the commit history (`6e31619`, `9b18100`), reverted in `33f8593`.

## Run it

```bash
docker compose up --build        # postgres, redis, 2 x app (4 pricing workers each), nginx gateway on http://localhost:8000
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
| `tests/test_pricer.py` | Worker-process pricing identical to inline (golden pack, 500-rule carts, bulk), no stale worker cache, recovery after a worker is killed |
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

* `pytest`: 89 passed, 0 warnings, about 11 s.
* `harness.load_test` with the default 2 replicas × 4 workers, three runs on a freshly built stack (the first on an empty database): 4,000/4,000 OK, p50 12–13 ms, **p95 29.8–31.1 ms**, p99 49–54 ms. Every run had 0 invariant violations, 0 mixed-version quotes (about 2,000 per version), 200/200 replays matching, and exactly 1 winner of the 200-way race. `harness.invariant_checker` found 0 violations in 4,000 responses.
* Results depend on what else is running. During one set of runs, another program on the machine kept 6 cores at 100% and p95 rose to 65–140 ms. The numbers above were measured with the machine otherwise idle.
* Layouts compared earlier (p95 / p99):

  | Layout | p95 | p99 |
  |---|---|---|
  | 4 replicas, pricing on the event loop (submitted version) | 30–37 ms, 46–47 ms first run | 64–117 ms |
  | 4 replicas × 1 worker | 29–33 ms | 52–58 ms |
  | 4 replicas × 2 workers | 26 ms | 40 ms |
  | **2 replicas × 4 workers (default)** | 26–31 ms | 39–54 ms |

* Changes that brought p95 under 50 ms, in order of effect:
  1. Pricing in worker processes, so the event loop never waits for a slow cart.
  2. Quote inserts commit with `SET LOCAL synchronous_commit = off`. Quotes are previews; redemptions and claims stay fully synchronous.
  3. CPython GC tuning at startup: `gc.freeze()` plus a gen-0 threshold of 50,000. This removed 70–85 ms collection pauses.
  4. The DB pool is opened at startup, Postgres `shared_buffers` is 512 MB, and Nginx access logging is off.
  5. Bug fix: a rare 502 occurred when Nginx reused an upstream keep-alive connection that uvicorn was closing. Uvicorn's keep-alive timeout is now 65 s and Nginx's upstream keep-alive timeout is 30 s.
* Profile, measured in-process per 30-line cart against 500 rules: request parsing 0.03 ms, pricing p50 1.9 ms, p95 8.3 ms, p99 21 ms, result serialisation 0.05 ms. In Postgres (`pg_stat_statements`): quote INSERT 0.34 ms mean, claim and visit lookups 0.02 ms each.

## Known limitations

* Semantics the brief leaves open are fixed in DESIGN.md section 3 (stackable meaning, BXGY "cheapest eligible" rule, order-rule stacking, rule-level include/exclude near thresholds).
* The search is proven optimal unless the node budget (100,000 by default) runs out. Then the best solution found so far is returned and flagged in `trace.search.budget_exhausted`. On 2,000 random 500-rule/30-line carts the budget was never hit. Bundle/BXGY variants per rule are capped (64 buy splits, 256 bundle combinations), which could only matter for a SKU that appears at many different prices in one cart.
* Each pricing worker compiles a ruleset the first time it sees it, so right after a publish each worker pays about 2 ms once.
* Quote rows are committed asynchronously. A Postgres crash can lose the last fraction of a second of quotes; redeeming a lost quote returns 404 and the client re-quotes. Orders, claims and visits are never committed asynchronously.
* Latency numbers come from one 12-core laptop. On smaller machines, lower `PRICING_WORKERS` so replicas × workers is about the number of CPU cores.
* The visit count is fixed at quote time; two concurrent redemptions can both qualify for the same nth-visit promo unless it also has `once_per_30_days`.
* No authentication, rate limiting, migrations tool or metrics endpoint.

## With another week

* Add the load test to CI and test on smaller hosts.
* Decompose the search into independent components (rules touching disjoint SKUs) to cut budget exhaustion further, and branch over equal-price BXGY ties instead of using a fixed preference.
* Alembic migrations, Prometheus metrics (solve time, nodes, budget hits, cache version), structured logs with quote ids.
* Re-check the visit count under a lock at redeem time, and add per-customer redemption limits beyond 30 days.
* Rule authoring checks (shadowed or unreachable rules, conflicting exclusivity groups) at `POST /rulesets`, and a time-range simulation that streams its results.
