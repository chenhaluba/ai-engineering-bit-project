"""Simulated withdrawals. The fraud model does not cover them, so every one waits for an authorised reviewer."""
from __future__ import annotations

from datetime import datetime

import psycopg

from . import clock, ledger, operations, risk
from .db import Database
from .errors import DomainError, Forbidden, StaleVersion
from .identity import CUSTOMER, Principal
from .money import require_positive_agorot
from .transfers import require_funds

WITHDRAWAL = "WITHDRAWAL"
AWAITING, IN_REVIEW = "AWAITING_CONFIRMATION", "REVIEW_REQUIRED"


class WithdrawalService:
    def __init__(self, db: Database, risk_service: risk.RiskService):
        self.db = db
        self.risk = risk_service

    def prepare(self, principal: Principal, amount_agorot: int, idempotency_key: str) -> dict:
        principal.require(CUSTOMER)
        require_positive_agorot(amount_agorot)

        with self.db.transaction() as conn:
            key, request = operations.scoped_key(principal, WITHDRAWAL, idempotency_key), operations.fingerprint(amount_agorot)
            operation = operations.find_by_key(conn, key, request)

            if operation is None:
                at = clock.now(conn)
                operation = operations.create(conn, principal, at, operation_type=WITHDRAWAL, customer_id=principal.customer_id, amount_agorot=amount_agorot,
                                              expires_at=at + operations.CONFIRMATION_LIFETIME, idempotency_key=key, request_fingerprint=request)

            return self.view(conn, operation)

    def confirm(self, principal: Principal, operation_id: str, expected_row_version: int, approved_amount_agorot: int) -> dict:
        """Owner approval: reserve the amount and open a human review. Nothing is charged here."""
        with self.db.transaction() as conn:
            at, operation = self._open(conn, principal, operation_id)
            confirmed = operations.has_approval(conn, operation, "OWNER")

            if operation["status"] != "EXPIRED" and not confirmed:
                operations.require_state(operation, AWAITING)
                operations.require_version(operation, expected_row_version)

                if approved_amount_agorot != operation["amount_agorot"]:
                    raise StaleVersion("הסכום שאושר שונה מסכום המשיכה", amount_agorot=operation["amount_agorot"])

                require_funds(conn, operation, at)
                operations.record_approval(conn, principal, at, ("OPERATION", operation_id, operation["operation_version"]), "OWNER",
                                           {"amount_agorot": operation["amount_agorot"], "currency": operation["currency"], "fee_agorot": 0,
                                            "destination": ledger.SYS_WITHDRAWAL})
                operations.place_hold(conn, operation, at)
                verdict = self.risk.assess(conn, principal, operation, risk.INITIATION, at)
                operation = operations.transition(conn, principal, at, operation, IN_REVIEW, ",".join(verdict.reason_codes))

            return self.view(conn, operation)

    def cancel(self, principal: Principal, operation_id: str) -> dict:
        with self.db.transaction() as conn:
            at, operation = self._open(conn, principal, operation_id)

            if operation["status"] not in ("CANCELLED", "EXPIRED"):
                operations.require_state(operation, AWAITING, IN_REVIEW)
                operation = operations.transition(conn, principal, at, operation, "CANCELLED", "OWNER_CANCELLED")

            return self.view(conn, operation)

    def apply_review(self, principal: Principal, review: dict, decision: str, reason: str) -> dict:
        with self.db.transaction() as conn:
            operation = operations.lock(conn, review["operation_id"], WITHDRAWAL)
            at = clock.now(conn)
            operation = operations.expire_if_due(conn, operation, at)

            if operation["status"] != "EXPIRED":
                operations.require_state(operation, IN_REVIEW)
                risk.require_review_version(operation, review)
                self.risk.resolve(conn, principal, review, (decision, reason), at)
                operation = self._after_review(conn, principal, operation, decision, at)

            return self.view(conn, operation)

    @staticmethod
    def _after_review(conn: psycopg.Connection, principal: Principal, operation: dict, decision: str, at: datetime) -> dict:
        refusal = "REVIEWER_BLOCK" if decision == risk.BLOCK else None
        status = "BLOCKED" if refusal else "REJECTED"

        if refusal is None and not operations.has_approval(conn, operation, "OWNER"):
            refusal = "OWNER_APPROVAL_MISSING"

        if refusal is None:
            try:
                require_funds(conn, operation, at)
            except DomainError as error:
                refusal = error.code

        if refusal:
            operation = operations.transition(conn, principal, at, operation, status, refusal)
        else:
            amount = operation["amount_agorot"]
            operation = operations.mark_posted(conn, principal, at, operation, [(ledger.wallet_of(operation["customer_id"]), "WITHDRAWAL_DEBIT", -amount),
                                                                                (ledger.SYS_WITHDRAWAL, "WITHDRAWAL_CREDIT", amount)])

        return operation

    @staticmethod
    def _open(conn: psycopg.Connection, principal: Principal, operation_id: str) -> tuple[datetime, dict]:
        principal.require(CUSTOMER)
        operation = operations.lock(conn, operation_id, WITHDRAWAL)

        if operation["customer_id"] != principal.customer_id:
            raise Forbidden("אין הרשאה לפעולה הזאת")

        at = clock.now(conn)

        return at, operations.expire_if_due(conn, operation, at)

    @staticmethod
    def view(conn: psycopg.Connection, operation: dict) -> dict:
        at = clock.now(conn)
        spendable = ledger.available(conn, operation["customer_id"], at, operation["operation_id"])
        waiting = operation["status"] not in operations.FINAL_STATES

        return operations.describe(operation, fee_agorot=0, destination=ledger.SYS_WITHDRAWAL, receipt=operation["ledger_transaction_id"],
                                   available_after_agorot=spendable - operation["amount_agorot"] if waiting else spendable)
