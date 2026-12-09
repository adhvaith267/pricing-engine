"""API-key authentication with two roles.

* ``client``: tills, the ordering app and auditors. Can quote, replay, redeem, cancel and return.
* ``admin``: marketing tooling. Everything a client can do, plus create, validate, simulate and
  publish rulesets.

Keys are sent in the ``X-API-Key`` header and configured with ``CLIENT_API_KEYS`` / ``ADMIN_API_KEYS``
(comma-separated, so keys can be rotated by deploying old and new together). Comparison is
constant-time.
"""

from __future__ import annotations

import hmac
from enum import StrEnum

from fastapi import Request

from app.services.errors import ServiceError

API_KEY_HEADER = "x-api-key"


class Role(StrEnum):
    CLIENT = "client"
    ADMIN = "admin"


def parse_keys(raw: str) -> tuple[str, ...]:
    return tuple(k.strip() for k in raw.split(",") if k.strip())


def _matches(candidate: str, keys: tuple[str, ...]) -> bool:
    # Check every key so the time taken doesn't reveal which (or whether any) key matched early.
    found = False
    for key in keys:
        found |= hmac.compare_digest(candidate.encode(), key.encode())
    return found


def role_for(candidate: str | None, admin_keys: tuple[str, ...], client_keys: tuple[str, ...]) -> Role | None:
    if not candidate:
        return None
    if _matches(candidate, admin_keys):
        return Role.ADMIN
    if _matches(candidate, client_keys):
        return Role.CLIENT
    return None


def require(role: Role):  # noqa: ANN201 (FastAPI dependency factory)
    async def dependency(request: Request) -> Role:
        settings = request.app.state.container.settings
        got = role_for(
            request.headers.get(API_KEY_HEADER),
            parse_keys(settings.admin_api_keys),
            parse_keys(settings.client_api_keys),
        )
        if got is None:
            raise ServiceError(401, "missing or invalid API key")
        if role is Role.ADMIN and got is not Role.ADMIN:
            raise ServiceError(403, "this endpoint needs an admin API key")
        return got

    return dependency
