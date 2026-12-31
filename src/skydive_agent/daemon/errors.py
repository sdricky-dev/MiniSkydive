"""Daemon error model with PRD-20 five-key errors, exit codes and HTTP statuses."""
from __future__ import annotations

from typing import Any


class DaemonError(Exception):
    _EXIT: dict[str, int] = {
        "VALIDATION_ERROR": 2,
        "USAGE_ERROR": 2,
        "CONFIG_INVALID": 2,
        "NOT_FOUND": 1,
        "EXECUTION_FAILED": 1,
        "QUEUE_FULL": 1,
        "QUOTA_EXCEEDED": 1,
        "CONFLICT": 3,
        "LOCKED": 3,
        "NEEDS_CONFIRM": 3,
        "APPROVAL_REQUIRED": 4,
        "UNAUTHORIZED": 5,
        "PERMISSION_DENIED": 5,
        "DAEMON_UNAVAILABLE": 6,
        "DB_CORRUPT": 1,
        "POLICY_BLOCKED": 1,
        "PARTIAL_SUCCESS": 7,
    }
    _HTTP: dict[str, int] = {
        "VALIDATION_ERROR": 400,
        "USAGE_ERROR": 400,
        "CONFIG_INVALID": 400,
        "NOT_FOUND": 404,
        "EXECUTION_FAILED": 500,
        "QUEUE_FULL": 429,
        "QUOTA_EXCEEDED": 429,
        "CONFLICT": 409,
        "LOCKED": 423,
        "NEEDS_CONFIRM": 409,
        "APPROVAL_REQUIRED": 409,
        "UNAUTHORIZED": 401,
        "PERMISSION_DENIED": 403,
        "DAEMON_UNAVAILABLE": 503,
        "DB_CORRUPT": 500,
        "POLICY_BLOCKED": 403,
        "PARTIAL_SUCCESS": 200,
    }

    def __init__(
        self,
        code: str,
        message: str,
        *,
        field: str | None = None,
        hint: str | None = None,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field
        self.hint = hint
        self._http_status = http_status

    @property
    def exit_code(self) -> int:
        return self._EXIT.get(self.code, 1)

    @property
    def http_status(self) -> int:
        return self._http_status if self._http_status is not None else self._HTTP.get(self.code, 400)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "path": None,
            "field": self.field,
            "hint": self.hint,
        }
