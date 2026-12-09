"""Pure ASGI middleware (no BaseHTTPMiddleware overhead): request id, latency metrics, slow/error logs."""

from __future__ import annotations

import logging
import re
import time
import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.observability import metrics
from app.observability.logging import request_id_var

log = logging.getLogger("promo.http")

_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp, slow_request_ms: float) -> None:
        self.app = app
        self.slow_s = slow_request_ms / 1000

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = dict(scope["headers"]).get(b"x-request-id", b"").decode("latin-1")
        rid = incoming if _VALID_REQUEST_ID.match(incoming) else uuid.uuid4().hex
        token = request_id_var.set(rid)
        status = 500
        started = time.perf_counter()

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [*message.get("headers", []), (b"x-request-id", rid.encode())]
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            status = 500
            log.exception("unhandled error", extra={"fields": {"method": scope["method"], "path": scope["path"]}})
            raise
        finally:
            elapsed = time.perf_counter() - started
            route = scope.get("route")
            # The route template ("/quotes/{quote_id}/replay"), never the raw path, keeps label cardinality bounded.
            label = getattr(route, "path", "unmatched")
            metrics.HTTP_REQUESTS.labels(scope["method"], label, str(status)).inc()
            metrics.HTTP_LATENCY.labels(scope["method"], label).observe(elapsed)
            if elapsed >= self.slow_s or status >= 500:
                log.warning(
                    "slow or failed request",
                    extra={
                        "fields": {
                            "method": scope["method"],
                            "route": label,
                            "status": status,
                            "duration_ms": round(elapsed * 1000, 1),
                        }
                    },
                )
            request_id_var.reset(token)
