"""In-memory compiled rulesets with an atomic pointer swap, plus publish/sync orchestration.

Read path: ``cache.active`` is a single attribute read of an immutable object, so a request sees
exactly one ruleset version from start to finish and never touches Postgres for rules.
Write path: ``publish`` commits to Postgres, then notifies Redis; every replica swaps
``cache._active`` to the new object in one assignment.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import OrderedDict

from redis.asyncio import Redis
from sqlalchemy import func, select, text, update

from app.db.models import RuleSetVersion
from app.db.session import Database
from app.domain.matcher import CompiledRuleSet, compile_ruleset
from app.domain.schemas import RuleSetDefinition
from app.observability import metrics
from app.services.errors import ServiceError

log = logging.getLogger("promo.cache")

ACTIVE_KEY = "active_ruleset_version"
CHANNEL = "ruleset_updates"
PUBLISH_LOCK_KEY = 727_002
HISTORY_LIMIT = 64


class RuleSetCache:
    """Holds the active compiled ruleset and an LRU of immutable historical versions."""

    def __init__(self) -> None:
        self._active: CompiledRuleSet | None = None
        self._history: OrderedDict[int, CompiledRuleSet] = OrderedDict()

    @property
    def active(self) -> CompiledRuleSet | None:
        return self._active

    def swap(self, new: CompiledRuleSet) -> bool:
        """Atomically replace the active pointer if ``new`` is a strictly newer activation."""
        self.remember(new)
        if self._active is None or new.seq > self._active.seq:
            self._active = new  # single reference assignment: readers see old or new, never a mix
            metrics.ACTIVE_RULESET_VERSION.set(new.version)
            log.info("active ruleset swapped", extra={"fields": {"version": new.version, "activation_seq": new.seq}})
            return True
        return False

    def remember(self, compiled: CompiledRuleSet) -> None:
        self._history[compiled.version] = compiled
        self._history.move_to_end(compiled.version)
        while len(self._history) > HISTORY_LIMIT:
            self._history.popitem(last=False)

    def lookup(self, version: int) -> CompiledRuleSet | None:
        hit = self._history.get(version)
        if hit is not None:
            self._history.move_to_end(version)
        return hit


class RuleSetManager:
    """Creates, publishes and synchronises ruleset versions across replicas."""

    def __init__(self, db: Database, redis: Redis, cache: RuleSetCache) -> None:
        self.db, self.redis, self.cache = db, redis, cache
        self._tasks: list[asyncio.Task[None]] = []

    # -- writes ---------------------------------------------------------------------------

    async def create(self, definition: RuleSetDefinition) -> int:
        compile_ruleset(0, 0, definition)  # fail fast if the ruleset cannot be compiled
        async with self.db.session() as s, s.begin():
            row = RuleSetVersion(name=definition.name, rules_json=definition.model_dump(mode="json"))
            s.add(row)
            await s.flush()
            return row.version

    async def publish(self, version: int) -> dict[str, int | bool]:
        async with self.db.session() as s, s.begin():
            await s.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": PUBLISH_LOCK_KEY})
            row = await s.get(RuleSetVersion, version)
            if row is None:
                raise ServiceError(404, f"ruleset version {version} not found")
            seq = (await s.scalar(select(func.coalesce(func.max(RuleSetVersion.activation_seq), 0)))) + 1
            await s.execute(update(RuleSetVersion).where(RuleSetVersion.is_active).values(is_active=False))
            await s.execute(
                update(RuleSetVersion)
                .where(RuleSetVersion.version == version)
                .values(is_active=True, activation_seq=seq, published_at=func.now())
            )
            rules = row.rules_json
        compiled = compile_ruleset(version, seq, RuleSetDefinition.model_validate(rules))
        self.cache.swap(compiled)
        notified = True
        try:
            await self.redis.set(ACTIVE_KEY, str(version))
            await self.redis.publish(CHANNEL, json.dumps({"version": version, "seq": seq}))
        except Exception:
            notified = False
            log.warning("redis notification failed; replicas will converge via polling", exc_info=True)
        metrics.RULESET_PUBLISHES.inc()
        log.info(
            "ruleset published",
            extra={"fields": {"version": version, "activation_seq": seq, "redis_notified": notified}},
        )
        return {"version": version, "activation_seq": seq, "redis_notified": notified}

    # -- reads ----------------------------------------------------------------------------

    async def refresh_active(self) -> bool:
        """Load the active version from Postgres if it is newer than ours. Off the request path."""
        async with self.db.session() as s:
            head = (
                await s.execute(
                    select(RuleSetVersion.version, RuleSetVersion.activation_seq).where(RuleSetVersion.is_active)
                )
            ).first()
            if head is None or head.activation_seq is None:
                return False
            current = self.cache.active
            if current is not None and current.seq >= head.activation_seq:
                return False
            row = await s.get(RuleSetVersion, head.version)
        if row is None:
            return False
        compiled = compile_ruleset(row.version, head.activation_seq, RuleSetDefinition.model_validate(row.rules_json))
        return self.cache.swap(compiled)

    async def get_compiled(self, version: int) -> CompiledRuleSet:
        """Immutable historical ruleset (used by replay, redeem and simulate)."""
        hit = self.cache.lookup(version)
        if hit is not None:
            return hit
        async with self.db.session() as s:
            row = await s.get(RuleSetVersion, version)
        if row is None:
            raise ServiceError(404, f"ruleset version {version} not found")
        compiled = compile_ruleset(
            row.version, row.activation_seq or 0, RuleSetDefinition.model_validate(row.rules_json)
        )
        self.cache.remember(compiled)
        return compiled

    # -- background sync ------------------------------------------------------------------

    def start(self, poll_interval_s: float) -> None:
        self._tasks = [
            asyncio.create_task(self._listen(), name="ruleset-pubsub"),
            asyncio.create_task(self._poll(poll_interval_s), name="ruleset-poll"),
        ]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._tasks = []

    async def _listen(self) -> None:
        """Pub/sub fast path with reconnect; the poller covers any gap."""
        while True:
            try:
                pubsub = self.redis.pubsub()
                await pubsub.subscribe(CHANNEL)
                try:
                    await self.refresh_active()  # catch up on anything missed while disconnected
                    while True:
                        msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                        if msg is not None:
                            await self.refresh_active()
                finally:
                    with contextlib.suppress(Exception):
                        await pubsub.aclose()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("ruleset pubsub error; retrying", exc_info=True)
                await asyncio.sleep(1.0)

    async def _poll(self, interval_s: float) -> None:
        while True:
            await asyncio.sleep(interval_s)
            try:
                await self.refresh_active()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("ruleset poll failed", exc_info=True)
