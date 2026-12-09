"""Prometheus metrics. Each replica exposes its own ``GET /metrics``; Prometheus scrapes every replica.

Pricing worker processes never touch these objects. The main process records search stats from the
result each worker returns.
"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

LATENCY_BUCKETS = (0.002, 0.005, 0.01, 0.02, 0.03, 0.05, 0.075, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)

HTTP_REQUESTS = Counter("promo_http_requests_total", "HTTP requests", ["method", "route", "status"])
HTTP_LATENCY = Histogram(
    "promo_http_request_duration_seconds", "HTTP request latency", ["method", "route"], buckets=LATENCY_BUCKETS
)
SEARCH_NODES = Histogram(
    "promo_search_nodes",
    "Branch-and-bound nodes explored per priced cart",
    buckets=(1, 10, 100, 1_000, 5_000, 10_000, 25_000, 50_000, 100_000),
)
SEARCH_BUDGET_EXHAUSTED = Counter(
    "promo_search_budget_exhausted_total", "Priced carts where the node budget ran out (best-so-far returned)"
)
PRICING_POOL_RESTARTS = Counter("promo_pricing_pool_restarts_total", "Pricing worker pool restarts after a crash")
ACTIVE_RULESET_VERSION = Gauge("promo_active_ruleset_version", "Ruleset version this replica is pricing with")
RULESET_PUBLISHES = Counter("promo_ruleset_publishes_total", "Ruleset versions published through this replica")
REDEMPTIONS = Counter("promo_redemptions_total", "Order redemptions by outcome", ["outcome"])
