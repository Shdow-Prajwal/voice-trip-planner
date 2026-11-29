"""Error taxonomy.

Every failure the voice agent can hit is one of these, with a code it can branch
on and a sentence it can speak verbatim. No stack traces ever reach the agent.
"""

from __future__ import annotations

from typing import Any


class ToolError(Exception):
    """Base class for all speakable, structured failures."""

    code = "ToolError"
    http_status = 400

    def __init__(self, message: str, *, hint: str | None = None, **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.details = details

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.hint:
            payload["hint"] = self.hint
        if self.details:
            payload["details"] = self.details
        return payload


class InvalidInput(ToolError):
    code = "InvalidInput"
    http_status = 422


class NotFound(ToolError):
    code = "NotFound"
    http_status = 404


class NoResults(ToolError):
    code = "NoResults"
    http_status = 200


class InvalidState(ToolError):
    code = "InvalidState"
    http_status = 409


class Conflict(ToolError):
    code = "Conflict"
    http_status = 409


class OverBudget(ToolError):
    code = "OverBudget"
    http_status = 200


class QuoteExpired(ToolError):
    code = "QuoteExpired"
    http_status = 409


class HoldExpired(ToolError):
    code = "HoldExpired"
    http_status = 409


class NotAvailable(ToolError):
    code = "NotAvailable"
    http_status = 409


class AlreadyFinal(ToolError):
    code = "AlreadyFinal"
    http_status = 409


class IdempotencyConflict(ToolError):
    code = "IdempotencyConflict"
    http_status = 409


class NotApproved(ToolError):
    """A money-moving action without a valid, matching spoken confirmation."""

    code = "NotApproved"
    http_status = 403


class Unauthorized(ToolError):
    """Missing or invalid bearer token, or a trip the caller does not own."""

    code = "Unauthorized"
    http_status = 401


class LedgerError(ToolError):
    """An accounting invariant would be violated. This is a bug, never user error."""

    code = "LedgerError"
    http_status = 500


class ProviderTimeout(ToolError):
    code = "ProviderTimeout"
    http_status = 504
