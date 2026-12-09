# Promotion and Pricing Engine

Best-price promotion stacking over versioned rulesets. Python 3.12, FastAPI, SQLAlchemy 2 (async) + asyncpg, Alembic, PostgreSQL 16, Redis 7, Nginx, Prometheus client. See [DESIGN.md](DESIGN.md) for the architecture and trade-offs.

## Changes after the submission

The version emailed at 12:00 on 9 December 2026 is commit `81ff5b1`. Everything below was added afterwards, in commits `b57a2bb`, `9b18100`, `6e31619` and `06b6f16`.

### Bugs found and how they were fixed

| Bug | How it was found | Cause | Fix | Proof |
|---|---|---|---|---|
| Not the best price for some buy-X-get-Y carts. Rule "buy 1 C, get 1 of {C, A} at 50% off", cart C, C, A, A (all 100): the engine gave 350; the best is 300. | The Hypothesis brute-force check (`test_bxgy_solver_is_at_least_as_good_as_strict_brute_force`) found the cart. The submitted code fails it too. | When several eligible items had the same lowest price, the engine discounted whichever came first in the cart. It discounted the second C, so no C was left to buy for a second application. | Among equal-price items, discount the ones that can't count as the "buy" item first (`_bxgy_cand` in `app/domain/matcher.py`). | The brute-force checks pass 3,000–5,000 random examples each. |
| Two orders placed at the same time could both get an "Nth visit" offer (for example "10% off your 3rd visit this month"). | Known limitation in the submitted README. | The visit count was taken when the quote was made and reused at redeem, with no lock. Concurrent redemptions all saw "2 visits so far". | Redeem now takes a per-customer visit lock and recounts visits inside its transaction, then re-prices (`app/services/redemption_service.py`, `app/services/customer_state.py`). A visit count supplied by the client is still used as given. | `test_concurrent_orders_cannot_both_be_the_nth_visit`: 40 concurrent orders, exactly 1 discounted. It fails on the submitted code. |
| Slow outliers: p99 64–117 ms, and p95 46–47 ms on the first run against a new database. | Load test. | Pricing ran on each replica's single event loop, so every request queued behind a slow cart. | Pricing runs in worker processes (`app/services/pricer.py`), 2 replicas × 4 workers by default. | p95 26–27 ms and p99 39–44 ms, first run included. |
| A wrong comment in `nginx.conf` said failed POSTs are retried on another replica. | Review. | Nginx never retries POSTs. If it did, a redeem sent without an `order_id` could create two orders. | Comment corrected. Tills should send an `order_id` and retry redeem themselves; redeem is idempotent per `order_id`. | Documentation only, no behaviour change. |

### Features added

* **Worker processes for pricing** (`PRICING_WORKERS`). Results are identical to inline pricing. A crashed worker is replaced automatically, and each worker caches rulesets by version and content hash.
* **Database migrations (Alembic).** A one-shot `migrate` service runs before the replicas, and a replica refuses to start if the schema is out of date. A test fails if the models and migrations drift apart.
* **API keys** in the `X-API-Key` header, with client and admin roles (see [Run it](#run-it) and [Configuration](#configuration)).
* **Monitoring.** Prometheus `/metrics` on each replica (hidden by the gateway), JSON logs with a request id on every line, and a JSON body on errors.
* **Rate limits in Nginx:** 500 requests/s per key, 5/s for rule changes, 429 above that.
* **Rule authoring checks.** `POST /rulesets` and the new `POST /rulesets/validate` warn about rules that can never apply, single-rule exclusivity groups, priority ties, zero thresholds, and free bundles or items.
* **Container hardening:** the app runs as a non-root user.

### What changes for anyone running it

* Every endpoint except `/health` needs an `X-API-Key` header. Compose sets `dev-admin-key` and `dev-client-key` for local use; set real keys with `ADMIN_API_KEYS` and `CLIENT_API_KEYS`. The load test sends `dev-admin-key` by default (`--api-key` to change it).
* Start the app with `uvicorn app.main:create_app --factory`; the Dockerfile already does this.
* Schema changes go through Alembic (see [Operating it](#operating-it)).

## Run it

```bash
docker compose up --build -d     # postgres, redis, migrate (one-shot), 2 x app (4 pricing workers each), nginx on :8000
curl localhost:8000/health       # replica id, active ruleset version, db/redis status
```

`migrate` runs `alembic upgrade head` and exits; the replicas start only after it succeeds. Compose ships dev API keys (`dev-admin-key`, `dev-client-key`). Set real ones through the environment: `ADMIN_API_KEYS=... CLIENT_API_KEYS=... docker compose up -d`.

Try it:

```bash
ADMIN='X-API-Key: dev-admin-key'; TILL='X-API-Key: dev-client-key'; JSON='content-type: application/json'

# 1. check, create and publish a ruleset (marketing, admin key)
RULES='{"name":"demo","rules":[
  {"id":"bundle","type":"BUNDLE_PRICE","required_items":{"shirt":1,"hat":1},"bundle_price_cents":3000},
  {"id":"s35","type":"ITEM_PERCENT","target_skus":["shirt"],"percent_bps":3500},
  {"id":"h35","type":"ITEM_PERCENT","target_skus":["hat"],"percent_bps":3500}]}'
curl -s localhost:8000/rulesets/validate -H "$ADMIN" -H "$JSON" -d "$RULES"   # warnings, saves nothing
curl -s localhost:8000/rulesets -H "$ADMIN" -H "$JSON" -d "$RULES"            # -> {"version": 1, "warnings": [...]}
curl -s -X POST localhost:8000/rulesets/1/publish -H "$ADMIN"

# 2. quote at a till (client key). The bundle saves 1000 and the item discounts save 1400, so the item discounts win.
curl -s localhost:8000/quotes -H "$TILL" -H "$JSON" -d '{
  "lines":[{"line_id":"1","sku":"shirt","unit_price_cents":2000,"quantity":1},
           {"line_id":"2","sku":"hat","unit_price_cents":2000,"quantity":1}],
  "customer":{"customer_id":"alice"}}'

# 3. replay, redeem, return
curl -s localhost:8000/quotes/<quote_id>/replay -H "$TILL"
curl -s localhost:8000/orders/redeem -H "$TILL" -H "$JSON" -d '{"quote_id":"<quote_id>","order_id":"branch4-000123"}'
curl -s localhost:8000/orders/<order_id>/returns -H "$TILL" -H "$JSON" -d '{"items":[{"line_id":"1"}]}'
```

| Endpoint | Key | Purpose |
|---|---|---|
| `GET /health` | none | Liveness/readiness: replica id, active version, db and redis status |
| `GET /metrics` | none, internal only | Prometheus metrics per replica. Nginx returns 404 for it |
| `POST /rulesets/validate` | admin | Schema check plus authoring warnings. Saves nothing |
| `POST /rulesets` | admin | Store a new immutable version and return its warnings |
| `POST /rulesets/{version}/publish` | admin | Make a version active on every replica |
| `POST /rulesets/simulate` | admin | Re-price stored quotes under a draft ruleset. Writes nothing |
| `POST /quotes` | client | Price a cart. Read-only apart from storing the quote |
| `GET /quotes/{id}/replay` | client | Re-price a stored quote under its own version; 409 if it doesn't match |
| `POST /orders/redeem` | client | Place an order, enforce once-per-30-days and Nth visit. Idempotent per `order_id` |
| `POST /orders/{id}/cancel` | client | Release the order's claims and visit |
| `POST /orders/{id}/returns` | client | Exact-cent refund for returned units |

Admin keys can also call client endpoints. Every response carries `X-Request-ID`; send your own (letters, digits, `.`, `_`, `-`, up to 64 chars) to correlate with till logs. Interactive docs: `http://localhost:8000/docs`.

## Configuration

All settings are environment variables (`app/config.py`).

| Variable | Default | Notes |
|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://promo:promo@localhost:5432/promo` | |
| `REDIS_URL` | `redis://localhost:6379/0` | Only used for publish notifications |
| `ADMIN_API_KEYS`, `CLIENT_API_KEYS` | empty | Comma-separated so you can rotate keys. The app refuses to start without an admin key |
| `PRICING_WORKERS` | `0` (compose: `4`) | Solver processes per replica; `0` prices on the event loop. Aim for replicas × workers ≈ CPU cores |
| `SEARCH_NODE_BUDGET` | `100000` | Hard cap on search nodes per cart (deterministic, not time-based) |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW` | `20`, `20` | Per replica |
| `QUOTE_ASYNC_COMMIT` | `true` | Quote inserts skip the WAL flush wait. Orders and claims are always synchronous |
| `GC_TUNING` | `true` | `gc.freeze()` and a higher gen-0 threshold at startup |
| `LOG_LEVEL`, `JSON_LOGS`, `SLOW_REQUEST_MS` | `INFO`, `true`, `250` | Requests slower than the threshold, and all 5xx, are logged |
| `APP_REPLICAS` (compose only) | `2` | |

## Operating it

* **Schema changes:** edit `app/db/models.py`, then run `alembic revision --autogenerate -m "..."` with `DATABASE_URL` set, and review the file it writes. Deploy order: `alembic upgrade head`, then the new replicas. A replica refuses to start if the database is not at the revision its code expects. `tests/test_migrations.py` fails if the models and migrations drift apart. A database created before migrations existed (by the old `create_all`) needs `alembic stamp 0001` once.
* **Metrics:** scrape every replica's `/metrics` on the internal network. Useful series: `promo_http_request_duration_seconds` (by route template), `promo_search_nodes`, `promo_search_budget_exhausted_total`, `promo_pricing_pool_restarts_total`, `promo_active_ruleset_version` (alert if replicas disagree for more than a few seconds), `promo_redemptions_total{outcome}`.
* **Logs:** JSON lines on stdout with `request_id`. Logged events: replica ready, ruleset published, active ruleset swapped, order placed (order, quote and version ids, total), slow or failed requests with stack traces.
* **Rate limits** (`nginx.conf`): 500 requests/s per API key on pricing and order endpoints (burst 1,000), and 5 requests/s on `/rulesets` (burst 20). Excess requests get 429. The limits apply per gateway instance.
* **Scaling:** add replicas (`APP_REPLICAS`) or workers (`PRICING_WORKERS`). Replicas share nothing except Postgres and Redis.

## Tests

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest
```

By default the integration tests start a real PostgreSQL 16 via the `pgserver` package, build the schema with the real Alembic migrations, and run two app replicas against an in-process fakeredis server, so no Docker is needed. To use real services instead, set `TEST_DATABASE_URL` and `TEST_REDIS_URL`. The tests truncate the tables.

| File | Covers |
|---|---|
| `tests/test_golden_pack.py` | 40 hand-computed carts, 10 adversarial for greedy pricing, 1,000-run tie-break stability, node-budget fallback |
| `tests/test_properties.py` | Hypothesis, 500 examples each: exact-sum split, determinism, monotonicity, brute-force optimality oracles |
| `tests/test_concurrency.py` | 200 concurrent redemptions over 2 replicas (exactly 1 winner), 40 concurrent "3rd visit" orders (exactly 1 discounted), publish mid-traffic with no mixed versions, 200 replays |
| `tests/test_returns_replay.py` | $10.00 over 3×$10.00 refunds 666 for the 334-discounted line, partial quantities, replay immutability, cancel, simulation, validation |
| `tests/test_pricer.py` | Process-pool pricing identical to inline (golden pack, 500-rule carts, bulk), no stale worker cache, recovery after a worker is killed |
| `tests/test_api.py` | Key roles (401/403), request ids, metric labels, authoring warnings, startup refusal without an admin key |
| `tests/test_migrations.py` | No drift between models and migrations; replicas reject an out-of-date schema |

## Load test and invariants

With the stack running (500 rules, 30-line carts, 200 RPS open loop). The script exits non-zero if p95 is 50 ms or more, or if any invariant fails:

```bash
pip install httpx    # the only dependency the harness needs on the host
python -m harness.load_test --base-url http://localhost:8000 --output results.jsonl     # uses dev-admin-key by default (--api-key)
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

* `pytest`: 99 passed, 0 warnings, about 11 s.
* `harness.load_test` with the default 2 replicas × 4 workers: 4,000/4,000 OK, p50 11–12 ms, **p95 26–27 ms**, **p99 39–44 ms**. The first run on a brand-new database is no slower. Every run had 0 invariant violations, 0 mixed-version quotes (about 2,000 per version), 200/200 replays matching, and exactly 1 winner of the 200-way race.
* Layouts compared (p95 / p99, cold run and two warm runs):

  | Layout | p95 | p99 |
  |---|---|---|
  | 4 replicas, inline pricing (submitted version) | 30–37 ms warm, 46–47 ms cold | 64–117 ms |
  | 4 replicas × 1 worker | 29–33 ms | 52–58 ms |
  | 4 replicas × 2 workers | 26 ms | 40 ms |
  | **2 replicas × 4 workers (default)** | **26 ms** | **39–42 ms** |

* What brought latency down, in order: the solve moved off the event loop into worker processes (fixes queueing behind slow carts; the cold-database penalty disappeared with it); quote inserts with `synchronous_commit = off`; GC tuning (removed 70–85 ms pauses); DB pool warm-up, 512 MB `shared_buffers`, no Nginx access log; and a keep-alive timeout fix for a rare 502.
* Profile per 30-line cart against 500 rules: parsing 0.03 ms, pricing p50 1.9 ms / p95 8.3 ms / p99 21 ms, serialisation 0.05 ms, quote INSERT 0.34 ms mean (`pg_stat_statements`).
* Checked by hand through the gateway: `/metrics` returns 404, no key gets 401, a client key publishing gets 403, a burst of 40 admin calls gets 21 × 200 and 19 × 429, and `X-Request-ID` is echoed back.

## Known limitations

* Semantics the brief leaves open are fixed in DESIGN.md section 3 (meaning of stackable, BXGY "cheapest eligible" rule, order-rule stacking, rule-level include/exclude near thresholds).
* The search is proven optimal unless the node budget runs out. Then it returns the best solution found so far and sets `trace.search.budget_exhausted`; this never happened on 2,000 random 500-rule/30-line carts. Bundle/BXGY variants per rule are capped (64 buy splits, 256 bundle combinations), which only matters for a SKU that appears at many different prices in one cart. When equal-price units tie for the free BXGY slot, the engine prefers units that can't be bought; it doesn't branch over every tie.
* Each pricing worker compiles a ruleset the first time it sees it, so right after a publish each worker pays about 2 ms once.
* Quote rows are committed asynchronously. A Postgres crash can lose the last fraction of a second of quotes; redeeming a lost quote returns 404 and the client re-quotes.
* A visit count supplied by the client (`customer.visit_count`) is trusted. Only counts the engine computed itself are rechecked at redeem.
* API keys are static, live in environment variables and are not tied to a branch. Rate limits are per gateway instance, not global.
* The dominance check only compares unit rules of the same type (for example two `ITEM_PERCENT` rules), not across types.
* Latency numbers come from one 12-core laptop.

## With another week

* Decompose the search into independent components (rules touching disjoint SKUs) to make budget exhaustion even less likely, and branch over equal-price BXGY ties.
* Per-branch API keys stored hashed in Postgres with rotation and audit, or OIDC for marketing users. Global rate limits in Redis.
* Partition `quotes` by month and add a retention policy (audit needs months, not forever). Stream simulation results for large date ranges.
* Load test in CI against the compose stack, with the p95 budget as a gate. Dashboards and alerts for the metrics above.
* Per-customer redemption limits beyond 30 days (for example 3 per quarter), and cross-type dominance checks.
