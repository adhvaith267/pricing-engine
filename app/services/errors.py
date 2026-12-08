"""Service-level errors mapped to HTTP responses by the API layer."""

from __future__ import annotations


class ServiceError(Exception):
    def __init__(self, status_code: int, detail: str | dict) -> None:
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail
