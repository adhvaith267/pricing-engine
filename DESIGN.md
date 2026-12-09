# Design: Promotion and Pricing Engine

## 1. Components

```
                    ┌──────────────────────┐
                    │  Client (till / app) │
                    └──────────┬───────────┘
                               │ HTTP
                    ┌──────────▼───────────┐
                    │  Nginx gateway :8000 │  round robin
                    └──────────┬───────────┘
                ┌──────────────┴──────────────┐
   ┌────────────▼────────────┐   ┌────────────▼────────────┐
   │ App replica 1           │   │ App replica 2           │  FastAPI, one event loop
   │ rule cache (in memory)  │   │ rule cache (in memory)  │
   │ pricing workers x 4     │   │ pricing workers x 4     │  solver processes
   └──┬───────────▲──────────┘   └──────────▲───────────┬──┘
      │           │                         │           │
      │           └────────────┬────────────┘           │
      │                        │ "new version" message  │
      │               ┌────────┴────────┐               │
      │               │     Redis 7     │               │
      │               │ (pub/sub only)  │               │
      │               └─────────────────┘               │
      │ SQL                                         SQL │
   ┌──▼─────────────────────────────────────────────────▼──┐
   │            PostgreSQL 16 (source of truth)            │
   │ ruleset_versions · quotes · orders · redemption_claims│
   │ customer_visits                                       │
   └───────────────────────────────────────────────────────┘
```

| Component | Job |
|---|---|
| Nginx | Single entry point. Spreads requests over the replicas and skips a replica that fails. |
| App replica | Reads customer state, hands the cart to a pricing worker, and writes quotes, orders and claims to Postgres. |
| Pricing workers | Separate processes that run the solver, so a slow cart never blocks the replica's event loop. Each keeps its own compiled copy of recent rulesets, keyed by version and content hash. |
| Rule cache (in each replica) | The active ruleset, compiled and indexed by SKU and category. Swapped in one assignment on publish. |
| Redis | Tells every replica "version N was published" so they reload at once. Holds no data that matters. |
| PostgreSQL | Stores everything durable: rule versions, quotes (for replay), orders, claims, visits. |

**The three flows:**
1. **Quote** (`POST /quotes`): the app reads its rule cache (no DB read for rules) and looks up the customer's claims and visit count if the rules need them. A pricing worker runs the solver. The app then saves the quote and returns the price with its trace.
2. **Publish** (`POST /rulesets/{v}/publish`): one Postgres transaction marks version v active. Redis then tells all replicas, and each loads v from Postgres and swaps its cache. If the Redis message is lost, each replica also checks Postgres every 2 s.
3. **Redeem** (`POST /orders/redeem`): one Postgres transaction locks the customer and promo, checks existing claims, re-prices without any promo already used in the last 30 days, and writes the order and claim.

## 2. Schema

Postgres: `ruleset_versions(version PK, rules_json JSONB, is_active, activation_seq, created_at, published_at)` with a partial unique index so at most one row is active. `quotes(quote_id PK, ruleset_version FK, customer_id, cart_snapshot_json, customer_context_json, result_json, final_total_cents, parent_quote_id)`. `orders(order_id PK, quote_id, original_quote_id, status, repriced, returned_json)`. `redemption_claims(id, customer_id, rule_id, order_id FK, redeemed_at, released_at)` with `UNIQUE(order_id, rule_id)` and an index on `(customer_id, rule_id, redeemed_at)`. `customer_visits(customer_id, order_id UNIQUE, visited_at, cancelled)`.
Redis: key `active_ruleset_version` (current version number), channel `ruleset_updates` (`{"version","seq"}`).

## 3. Solver (`app/domain/solver.py`)

**Money.** Everything is an `int` number of cents. Order-level discounts are spread with the largest-remainder method (ties go to the highest line index: 1000 over 3×1000 gives 333/333/334). Each quote line stores `unit_price, quantity, allocated_discount, net_paid`; a return refunds `net_paid` (666 for the 334-discounted line). Multi-unit lines split `net_paid` evenly per unit so partial returns sum exactly.

**Latency.** (1) At compile time rules are indexed by SKU and category, so a cart only looks at rules sharing a SKU/category (plus the few order-level rules); the other ~400 of 500 rules cost nothing. (2) Identical units (same sku, category, price) from any lines are collapsed into one group, so the search state is a small vector of remaining counts, not unit permutations. (3) Unit rules (item/category percent/fixed) are not branched per unit: for a given set of active rules each unit takes its best non-stackable discount plus any stackable ones, which is exact. Branching is only over bundle/BXGY applications and over which rule of each exclusivity group is active. (4) Branch-and-bound: a node is cut when `savings so far + optimistic remaining + order-rule bound < best`. The optimistic bound gives each remaining unit its best possible per-unit saving (bundle savings are credited proportionally to price, so no unit's share exceeds its price). (5) A memo table drops states reached before with equal or better savings; dominated candidates (a bundle or group member that never beats the always-on rules) are removed up front. (6) A hard budget of 100,000 search nodes (`SEARCH_NODE_BUDGET`) returns the best solution found so far and sets `trace.search.budget_exhausted`; the budget is a node count, not a clock, so results stay deterministic. On the 500-rule/30-line benchmark the solver takes p50 1.9 ms, p95 8.3 ms, p99 21 ms per cart and never hit the budget across 2,000 carts, so those results are proven optimal. (7) The solve runs in worker processes (`app/services/pricer.py`), so the event loop keeps serving other requests during a slow solve. With 2 replicas × 4 workers, end-to-end p95 is about 30 ms at 200 RPS.

**Objective and ties.** Lowest final total, then fewer applied rules, then the highest sorted tuple of `(priority, -rule_id)`. Output does not depend on rule order in the request.

**Semantics chosen where the brief is open.** A non-stackable rule consumes its units; a stackable unit rule consumes nothing and adds to other discounts on the same unit (capped at the unit price, computed on the original price). BXGY discounts the cheapest eligible units still unconsumed (among equal prices, units that can't serve as buy units go first, so they don't use up buy units); if buy and get sets overlap, the discounted unit cannot be pricier than a buy unit that is also get-eligible. Order rules are computed on the post-item subtotal; at most one non-stackable order rule applies, stackable ones combine. When a threshold could be missed because item discounts lower the subtotal, ungrouped item rules become include/exclude choices (rule granularity, not per unit).

**Trace.** `applied` lists each rule with unit ids and exact cents. `rejected` lists every candidate considered with one reason: `worse_total`, `exclusive_with:<id>`, `insufficient_units`, `threshold_not_met`, `already_redeemed_30d`, `visit_count_mismatch` (and `customer_required` for once-per-30-days rules on anonymous carts).

## 4. Consistency model

* **Reads.** `CompiledRuleSet` is immutable. A request reads `cache.active` once, so it sees exactly one version. Publish swaps the pointer with one assignment; there is no lock and no window with mixed rules. Swaps only move forward in `activation_seq`, so a delayed pub/sub message cannot roll a replica back.
* **Publish.** One Postgres transaction (guarded by an advisory lock) clears the old active row, sets the new one and assigns the next `activation_seq`. After commit the publisher updates the local cache, sets the Redis key and publishes. Other replicas reload from Postgres on the message.
* **Replay.** Each quote stores its cart, the resolved customer context (visit count and the claim set that was visible) and the result. Replay re-prices with the original version, loaded immutably from `ruleset_versions`, and returns 409 if the result is not identical.
* **Once per 30 days.** `POST /quotes` only reads claims. `POST /orders/redeem` runs in one transaction that takes `pg_advisory_xact_lock(hash(customer|rule_id))` for every once-per-30-days rule that could apply (sorted order, so no deadlocks), reads active claims newer than 30 days, re-prices with those rules excluded, and inserts claims, order and visit. Concurrent redemptions for the same customer and promo are serialised by the lock; exactly one sees no claim. Losers get HTTP 200 with a re-priced, persisted quote whose trace has `already_redeemed_30d`. `UNIQUE(order_id, rule_id)` and the `order_id` primary key make retries idempotent. Cancel sets `released_at`, which frees the promo.
* **Workers.** Pricing is pure, so a worker returns exactly what inline pricing would (tested on the golden pack and 500-rule carts). A worker's ruleset cache is keyed by version and content hash, so it can never price with stale rules.

## 5. Failure modes

| Failure | Behaviour |
|---|---|
| Redis down or a pub/sub message lost | Publish still commits (response has `redis_notified:false`). Every replica polls Postgres every 2 s; the subscriber reconnects and re-syncs. Worst case staleness is one poll interval. |
| Postgres down | Quotes that need customer state or persistence fail with 500; `/health` reports `db:error`. Nothing serves a half-written ruleset. |
| Adversarial cart | Node budget caps the work; best-so-far is returned and flagged. |
| Replica restarts | Starts its pricing workers and loads the active ruleset from Postgres before serving. |
| Pricing worker crashes (OOM kill, segfault) | The pool is replaced and the request retried once. A second failure returns 500. |
| No ruleset published | `POST /quotes` returns 503. |
| Postgres crash right after a quote | Quote inserts don't wait for the WAL flush, so up to about 200 ms of quotes can be lost. Redeeming one returns 404 and the client re-quotes. Claims, orders and visits commit synchronously, so the once-per-30-days guarantee is unaffected. |
| Order abandoned after quoting | Nothing to clean up: quoting never reserves a claim. A claim exists only after a successful redeem, and `POST /orders/{id}/cancel` releases it. |
| Nginx reuses a keep-alive connection the app is closing | Seen as a rare 502 on POST (not retryable). Fixed by keeping uvicorn's keep-alive timeout (65 s) above Nginx's upstream keep-alive timeout (30 s). |
| A replica is slow or dies | Nginx marks it failed after 2 errors for 2 s and retries GETs on another replica. It does not retry POSTs; tills send an `order_id` and retry redeem themselves, which is idempotent. |

## 6. Deliberate scope cuts

No auth, rate limiting, or migrations tool (schema created with `create_all` under an advisory lock). Bundle/BXGY variant enumeration is capped (a few variants per rule), which matters only when one SKU appears at many prices. The visit count is resolved when the quote is made and reused at redeem, so two concurrent "3rd visit" orders can both receive the nth-visit promo unless it is also marked once-per-30-days. Equal-price BXGY ties use a fixed preference rather than a branch. Simulation is spread over the pricing workers and is capped at 5,000 quotes per call.
