# Submission: Problem 1, Promotion and Pricing Engine with best-price stacking

* Repository: https://github.com/adhvaith267/pricing-engine
* Start: `docker compose up --build -d`, then `curl localhost:8000/health`
* Verify: `pip install httpx && python -m harness.load_test` (prints PASS or FAILED), and `pip install -e ".[dev]" && pytest`
* Docs: [DESIGN.md](DESIGN.md) (architecture, data model, consistency, failure modes, scope cuts) and [README.md](README.md) (how to run, measured results, known limits, next week)

## Requirements checklist

| Requirement | Where | Evidence |
|---|---|---|
| Rules in JSON: item/category % and fixed, BXGY (cheapest free), bundle price, order spend threshold, Nth visit in month, once per customer per 30 days | `app/domain/schemas.py`, `app/domain/matcher.py` | `tests/test_golden_pack.py` covers every type |
| Each unit used by at most one non-stackable promo; exclusivity groups; priorities | `app/domain/solver.py` | golden pack, `test_properties.py` |
| Lowest valid total, deterministic, clear tie-breaks | solver: lowest total, then fewer rules, then priority, then rule id | `test_tie_breaking_is_stable_across_1000_runs`, `test_rule_order_in_request_does_not_change_the_result` |
| Trace of applied and rejected rules with reasons, units, savings, version | `trace` in every quote | golden pack, invariant checker |
| Greedy is wrong: optimal search, not greedy | branch-and-bound + memo + node budget (DESIGN section 3) | 10 adversarial golden carts; `test_solver_matches_brute_force_optimum` (Hypothesis oracle) |
| Pricing never reads rules from the DB; rules indexed by SKU and category | `RuleSetCache`, `CompiledRuleSet` index | DESIGN sections 1 and 3 |
| Versioned rulesets, atomic publish across replicas, version recorded on each quote | `app/services/cache.py` | `test_publish_mid_traffic_has_no_mixed_version_quotes`, `test_stale_publish_message_cannot_roll_back_a_replica`, load test mid-load publish |
| `GET /quotes/{id}/replay` matches | `PricingService.replay` | `test_replay_is_immutable_across_new_ruleset_versions`, 200 replays in the load test and pytest |
| Order discount spread, exact sum, partial-return refund | `app/domain/money.py` (largest remainder, ties to last line) | `test_largest_remainder_*` (Hypothesis), `test_split_ten_dollars_and_refund_exact_net_paid` (333/333/334, refund 666) |
| Once per 30 days under concurrent redemption at two branches | `redemption_service.py`: advisory lock per (customer, rule) inside the redeem transaction | `test_200_concurrent_redemptions_exactly_one_winner` (2 replicas), 200-way race in the load test |
| Where a claim is reserved, and what happens on abandonment | Quote is read-only. The claim is written only at redeem, and cancel releases it | `test_quote_alone_never_claims`, `test_cancel_releases_claim_so_promo_is_available_again` |
| p95 < 50 ms, 30-line carts, 500 rules, 200 RPS | Docker stack behind Nginx | At submission: p95 30–37 ms warm, 46–47 ms on a new database. Now: 26–27 ms (README "What was verified") |
| Level 3: rule simulation ("last week under this draft") | `POST /rulesets/simulate` | `test_simulation_is_read_only_and_reports_deltas` |
| Level 3: property-based tests for the exact-sum spread | `tests/test_properties.py` | Hypothesis, 500 examples |

## Definition of done

| Item | Status |
|---|---|
| 40 golden carts correct, including at least 8 where greedy is wrong | Done (40 carts, 10 adversarial) |
| Same cart priced 1,000 times gives the same total and trace | Done |
| Publish mid-load, no mixed-version quotes, 200 old quotes replay with matching totals | Done (pytest and `harness.load_test`) |
| Line-level discounts sum exactly to the total discount on every quote | Done (invariant checker on every load-test response) |
| 200 concurrent redemptions, one customer, two replicas, exactly one succeeds | Done |
| Load script reports p95 < 50 ms | Done: 30–37 ms on a warm stack. The first run on a new database gives 46–47 ms, which passes with little margin; the profile and planned fix are in README "Known limitations" |

## Rules compliance

* Harness (data generator, mock data, load script, invariant checker) is in `harness/`, separate from `app/`.
* Postgres 16 and Redis 7 use the official open-source Docker images; Nginx is `nginx:1.27-alpine`.
* `docker compose up` starts everything: postgres, redis, 4 app replicas, and the gateway.

## Open issues at submission time (all resolved after submission, see below)

* The cold-database p95 was 46–47 ms against about 32 ms warm.
* Under load, p99 was 64–86 ms because slow solves blocked the event loop.
* The Nth-visit count was fixed at quote time (see DESIGN section 6).

## Changes after the 12:00 submission

The emailed zip corresponds to commit `81ff5b1`. Later commits on `main`:

| Commit | Change | Result |
|---|---|---|
| Process-pool pricing | The solver runs in worker processes (`PRICING_WORKERS`); the compose default is 2 replicas × 4 workers. Workers crash-recover, and their ruleset caches are keyed by content hash | p95 26–27 ms, p99 39–44 ms, and no cold-database penalty |
| BXGY tie fix | Hypothesis found a cart (buy 1 C get 1 of {C, A}; cart C, C, A, A) where the engine discounted a C and blocked a second application. Equal-price get units that can't be bought are now discounted first | Brute-force oracles pass 3,000–5,000 examples each |
| Nth visit at redeem | Per-customer visit lock and recount at redeem | 40 concurrent "3rd visit" orders: exactly 1 discounted (new test, fails on the old code) |
| Production readiness | Alembic migrations with a one-shot `migrate` service and a startup schema check; API keys with client and admin roles; Prometheus `/metrics`; JSON logs with request ids; Nginx per-key rate limits; rule authoring warnings (`POST /rulesets/validate`); non-root container | 99 tests pass; the load test passes through the gateway with auth |
