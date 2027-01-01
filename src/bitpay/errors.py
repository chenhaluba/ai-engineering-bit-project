"""Typed business errors. `code` is stable and is what a tool returns to its caller."""
from __future__ import annotations


class DomainError(Exception):
    code = "DOMAIN_ERROR"

    def __init__(self, message: str, **details: object):
        super().__init__(message)
        self.message = message
        self.details = details

    def as_dict(self) -> dict[str, object]:
        return {"error": self.code, "message": self.message, "details": self.details}


class InvalidInput(DomainError):
    code = "INVALID_INPUT"


class Forbidden(DomainError):
    code = "FORBIDDEN"


class NotFound(DomainError):
    code = "NOT_FOUND"


class InsufficientFunds(DomainError):
    code = "INSUFFICIENT_FUNDS"


class LimitExceeded(DomainError):
    code = "LIMIT_EXCEEDED"


class StaleVersion(DomainError):
    code = "STALE_VERSION"


class WrongState(DomainError):
    code = "WRONG_STATE"


class AwaitingHuman(DomainError):
    code = "AWAITING_HUMAN"


class IdempotencyConflict(DomainError):
    code = "IDEMPOTENCY_CONFLICT"


class NeedsInformation(DomainError):
    code = "NEEDS_INFORMATION"


class NotEligible(DomainError):
    code = "NOT_ELIGIBLE"


class SourceMissing(DomainError):
    """A product term has no valid, consistent document behind it."""
    code = "SOURCE_MISSING"


class Unavailable(DomainError):
    """A supporting system (graph, metrics, model) did not answer."""
    code = "UNAVAILABLE"
