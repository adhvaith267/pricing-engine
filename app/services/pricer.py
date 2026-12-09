"""Runs pricing either inline or in a pool of worker processes.

Why a pool: pricing is CPU-bound (p50 about 2 ms, p99 about 20 ms for a 30-line cart against 500
rules). Inline, a slow cart blocks the replica's event loop, so every other request on that replica
waits. In a pool, the event loop only does I/O and the solve runs on another core.

Worker processes keep their own LRU of compiled rulesets keyed by ``CompiledRuleSet.key``. The main
process does not know which worker will take a task, so it sends only the key first. A worker that
has never seen the key answers ``MISS`` and the task is resent with the pickled definition. That
costs one extra round trip per worker per ruleset version.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import multiprocessing
import pickle
from collections import OrderedDict
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool

from app.domain.matcher import CompiledRuleSet, compile_ruleset
from app.domain.pricing import price_cart
from app.domain.schemas import Cart, PriceResult, PricingContext, RuleSetDefinition
from app.observability import metrics

log = logging.getLogger("promo.pricer")

MISS = "__ruleset_miss__"
WORKER_CACHE_LIMIT = 16

# --------------------------------------------------------------------------- worker side

_worker_rulesets: OrderedDict[str, CompiledRuleSet] = OrderedDict()


def _worker_init() -> None:
    # Same GC tuning as the main process (see app.main): fewer, cheaper collections.
    gc.collect()
    gc.freeze()
    gc.set_threshold(50_000, 20, 100)


def _worker_ruleset(key: str, version: int, seq: int, definition: bytes | None) -> CompiledRuleSet | None:
    compiled = _worker_rulesets.get(key)
    if compiled is not None:
        _worker_rulesets.move_to_end(key)
        return compiled
    if definition is None:
        return None
    compiled = compile_ruleset(version, seq, pickle.loads(definition))  # noqa: S301 (trusted: our own process)
    _worker_rulesets[key] = compiled
    while len(_worker_rulesets) > WORKER_CACHE_LIMIT:
        _worker_rulesets.popitem(last=False)
    return compiled


def _worker_price_batch(
    key: str,
    version: int,
    seq: int,
    definition: bytes | None,
    items: Sequence[tuple[Cart, PricingContext]],
    budget: int,
) -> list[PriceResult] | str:
    compiled = _worker_ruleset(key, version, seq, definition)
    if compiled is None:
        return MISS
    return [price_cart(compiled, cart, ctx, budget) for cart, ctx in items]


def _worker_ping() -> bool:
    return True


# --------------------------------------------------------------------------- main side


class Pricer:
    """``workers == 0`` prices inline on the event loop (used by tests and small deployments)."""

    def __init__(self, workers: int, node_budget: int) -> None:
        self.workers = workers
        self.node_budget = node_budget
        self._pool: ProcessPoolExecutor | None = None
        self._definitions: OrderedDict[str, bytes] = OrderedDict()

    async def start(self) -> None:
        if self.workers <= 0:
            return
        self._pool = self._new_pool()
        # Spawn every worker now so the first requests don't pay for process start-up and imports.
        loop = asyncio.get_running_loop()
        await asyncio.gather(*[loop.run_in_executor(self._pool, _worker_ping) for _ in range(self.workers * 2)])

    def _new_pool(self) -> ProcessPoolExecutor:
        # "spawn", not "fork": the main process has threads (asyncpg, the executor's own), and forking
        # a threaded process can deadlock.
        return ProcessPoolExecutor(
            max_workers=self.workers,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_worker_init,
        )

    async def stop(self) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=True, cancel_futures=True)
            self._pool = None

    async def price(self, compiled: CompiledRuleSet, cart: Cart, ctx: PricingContext) -> PriceResult:
        if self._pool is None:
            return self._observe(price_cart(compiled, cart, ctx, self.node_budget))
        (result,) = await self._run(compiled, [(cart, ctx)])
        return self._observe(result)

    async def price_many(
        self, compiled: CompiledRuleSet, items: Sequence[tuple[Cart, PricingContext]], chunk: int = 100
    ) -> list[PriceResult]:
        """Bulk pricing for simulation. Spread over the pool in chunks; inline runs in a thread."""
        if self._pool is None:
            return await asyncio.to_thread(lambda: [price_cart(compiled, c, x, self.node_budget) for c, x in items])
        parts = [items[i : i + chunk] for i in range(0, len(items), chunk)]
        results = await asyncio.gather(*[self._run(compiled, part) for part in parts])
        return [r for part in results for r in part]

    async def _run(self, compiled: CompiledRuleSet, items: Sequence[tuple[Cart, PricingContext]]) -> list[PriceResult]:
        for attempt in (1, 2):
            try:
                return await self._submit(compiled, items)
            except BrokenProcessPool:
                # A worker died (OOM kill, segfault). Replace the pool once; a second failure is real.
                if attempt == 2:
                    raise
                log.error("pricing worker pool broken; restarting it")
                metrics.PRICING_POOL_RESTARTS.inc()
                old, self._pool = self._pool, self._new_pool()
                if old is not None:
                    old.shutdown(wait=False, cancel_futures=True)
        raise AssertionError("unreachable")

    async def _submit(
        self, compiled: CompiledRuleSet, items: Sequence[tuple[Cart, PricingContext]]
    ) -> list[PriceResult]:
        loop = asyncio.get_running_loop()
        args = (compiled.key, compiled.version, compiled.seq)
        out = await loop.run_in_executor(self._pool, _worker_price_batch, *args, None, items, self.node_budget)
        if out == MISS:
            out = await loop.run_in_executor(
                self._pool, _worker_price_batch, *args, self._definition(compiled), items, self.node_budget
            )
        assert isinstance(out, list)
        return out

    def _definition(self, compiled: CompiledRuleSet) -> bytes:
        blob = self._definitions.get(compiled.key)
        if blob is None:
            blob = pickle.dumps(RuleSetDefinition(rules=compiled.rules), protocol=pickle.HIGHEST_PROTOCOL)
            self._definitions[compiled.key] = blob
            while len(self._definitions) > WORKER_CACHE_LIMIT:
                self._definitions.popitem(last=False)
        self._definitions.move_to_end(compiled.key)
        return blob

    @staticmethod
    def _observe(result: PriceResult) -> PriceResult:
        metrics.SEARCH_NODES.observe(result.trace.search.nodes_explored)
        if result.trace.search.budget_exhausted:
            metrics.SEARCH_BUDGET_EXHAUSTED.inc()
        return result
