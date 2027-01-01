"""Transfers between customers. Money moves only after the recipient approved the amount and the exact fee quote."""
from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import psycopg

from . import clock, journal, ledger, operations, policy, risk
from .db import Database
from .errors import DomainError, Forbidden, InsufficientFunds, InvalidInput, StaleVersion, WrongState
from .identity import CUSTOMER, Principal
from .money import format_ils, require_positive_agorot

TRANSFER = "TRANSFER"
AWAITING, PENDING, IN_REVIEW = "AWAITING_CONFIRMATION", "PENDING_RECIPIENT", "REVIEW_REQUIRED"


class TransferService:
    def __init__(self, db: Database, risk_service: risk.RiskService):
        self.db = db
        self.risk = risk_service

    # -------------------------------------------------------------- sender
    def prepare(self, principal: Principal, recipient_id: str, amount_agorot: int, idempotency_key: str) -> dict:
        """A draft with its terms. Nothing is reserved until the sender confirms."""
        principal.require(CUSTOMER)

        with self.db.transaction() as conn:
            operation = self.create_draft(conn, principal, (principal.customer_id, recipient_id, amount_agorot), idempotency_key)

            return self.view(conn, principal, operation)

    def create_draft(self, conn: psycopg.Connection, principal: Principal, terms: tuple[str, str, int], idempotency_key: str,
                     payment_request_id: str | None = None) -> dict:
        sender, recipient, amount = terms
        require_positive_agorot(amount)
        self.require_other_active_customer(conn, sender, recipient)
        key, request = operations.scoped_key(principal, TRANSFER, idempotency_key), operations.fingerprint(*terms, payment_request_id)
        operation = operations.find_by_key(conn, key, request)

        if operation is None:
            at = clock.now(conn)
            operation = operations.create(conn, principal, at, operation_type=TRANSFER, customer_id=sender, counterparty_customer_id=recipient,
                                          amount_agorot=amount, expires_at=at + operations.CONFIRMATION_LIFETIME, idempotency_key=key,
                                          request_fingerprint=request)
            conn.execute("INSERT INTO transfer_details (operation_id, payment_request_id) VALUES (%s, %s)", (operation["operation_id"], payment_request_id))

        return operation

    @staticmethod
    def require_other_active_customer(conn: psycopg.Connection, sender: str, recipient: str | None) -> None:
        if not recipient or not isinstance(recipient, str):
            raise InvalidInput("חסר מקבל להעברה")

        if recipient == sender:
            raise InvalidInput("אי אפשר להעביר כסף לעצמך")

        known = conn.execute("SELECT 1 FROM customers JOIN wallets USING (customer_id) WHERE customer_id = %s AND account_status = 'ACTIVE'", (recipient,)).fetchone()

        if known is None:
            raise InvalidInput("המקבל אינו לקוח פעיל")

    def confirm(self, principal: Principal, operation_id: str, expected_row_version: int, approved_amount_agorot: int) -> dict:
        """Sender approval: checks, first risk assessment, then the hold."""
        principal.require(CUSTOMER)

        with self.db.transaction() as conn:
            at, operation = self._open(conn, operation_id)
            self._require_party(principal, operation, "customer_id")
            already_confirmed = operations.has_approval(conn, operation, "SENDER")

            if operation["status"] == AWAITING and not already_confirmed:
                operations.require_version(operation, expected_row_version)
                operation = self._confirm(conn, principal, operation, approved_amount_agorot, at)
            elif not already_confirmed and operation["status"] != "EXPIRED":
                operations.require_state(operation, AWAITING)

            return self.view(conn, principal, operation)

    def _confirm(self, conn: psycopg.Connection, principal: Principal, operation: dict, approved_amount: int, at: datetime) -> dict:
        if approved_amount != operation["amount_agorot"]:
            raise StaleVersion("הסכום שאושר שונה מסכום הפעולה", amount_agorot=operation["amount_agorot"])

        sender, recipient, amount = operation["customer_id"], operation["counterparty_customer_id"], operation["amount_agorot"]
        limit_version = policy.check_transfer(conn, sender, recipient, amount, at, operation["operation_id"])
        require_funds(conn, operation, at)
        operations.record_approval(conn, principal, at, ("OPERATION", operation["operation_id"], operation["operation_version"]), "SENDER",
                                   {"amount_agorot": amount, "currency": operation["currency"], "recipient_id": recipient, "sender_fee_agorot": 0})
        verdict = self.risk.assess(conn, principal, operation, risk.INITIATION, at)

        if verdict.decision == risk.BLOCK:
            operation = operations.transition(conn, principal, at, operation, "BLOCKED", "FRAUD_BLOCK")
        else:
            operations.place_hold(conn, operation, at)
            conn.execute("UPDATE transfer_details SET activity_limit_version = %s WHERE operation_id = %s", (limit_version, operation["operation_id"]))
            self._quote(conn, operation, at)
            waiting_for_review = verdict.decision == risk.REVIEW
            operation = operations.transition(conn, principal, at, operation, IN_REVIEW if waiting_for_review else PENDING,
                                              ",".join(verdict.reason_codes) if waiting_for_review else None)

        return self.close_request(conn, operation)

    def cancel(self, principal: Principal, operation_id: str) -> dict:
        return self._end(principal, operation_id, "customer_id", ("CANCELLED", "SENDER_CANCELLED"))

    # -------------------------------------------------------------- recipient
    def reject(self, principal: Principal, operation_id: str) -> dict:
        return self._end(principal, operation_id, "counterparty_customer_id", ("REJECTED", "RECIPIENT_REJECTED"))

    def _end(self, principal: Principal, operation_id: str, party: str, outcome: tuple[str, str]) -> dict:
        principal.require(CUSTOMER)
        status, reason = outcome

        with self.db.transaction() as conn:
            at, operation = self._open(conn, operation_id)
            self._require_party(principal, operation, party)

            if operation["status"] not in (status, "EXPIRED"):
                operations.require_state(operation, *((AWAITING, PENDING, IN_REVIEW) if party == "customer_id" else (PENDING, IN_REVIEW)))

                if party == "counterparty_customer_id":
                    operations.record_approval(conn, principal, at, ("OPERATION", operation_id, operation["operation_version"]), "RECIPIENT",
                                               {"amount_agorot": operation["amount_agorot"]}, "REJECTED")

                operation = self.close_request(conn, operations.transition(conn, principal, at, operation, status, reason))

            return self.view(conn, principal, operation)

    def approve_incoming(self, principal: Principal, operation_id: str, fee_quote_version: int, approved_amount_agorot: int) -> dict:
        """Recipient approval of amount and fee quote. A changed cost is re-quoted and waits for a new approval."""
        principal.require(CUSTOMER)

        with self.db.transaction() as conn:
            at, operation = self._open(conn, operation_id)
            self._require_party(principal, operation, "counterparty_customer_id")
            details = self._details(conn, operation_id)
            replay = (operation["status"] in ("POSTED", IN_REVIEW) and details["recipient_approved_fee_quote_version"] == fee_quote_version)

            if operation["status"] != "EXPIRED" and not replay:
                operations.require_state(operation, PENDING)
                operation = self._approve(conn, principal, operation, (details, fee_quote_version, approved_amount_agorot), at)

            return self.view(conn, principal, operation)

    def _approve(self, conn: psycopg.Connection, principal: Principal, operation: dict, approval: tuple[dict, int, int], at: datetime) -> dict:
        details, fee_quote_version, approved_amount = approval

        if fee_quote_version != details["fee_quote_version"]:
            raise StaleVersion("הצעת העמלה שאושרה אינה העדכנית", fee_quote_version=details["fee_quote_version"])

        if approved_amount != operation["amount_agorot"]:
            raise StaleVersion("הסכום שאושר שונה מסכום ההעברה", amount_agorot=operation["amount_agorot"])

        if self._quote_changed(conn, operation, details, at):
            operation = self._requote(conn, principal, operation, at)
        else:
            self._record_recipient_approval(conn, principal, operation, details, at)
            operation = self._check_risk_and_post(conn, principal, operation, at)

        return operation

    @staticmethod
    def _record_recipient_approval(conn: psycopg.Connection, principal: Principal, operation: dict, details: dict, at: datetime) -> None:
        operations.record_approval(conn, principal, at, ("OPERATION", operation["operation_id"], operation["operation_version"]), "RECIPIENT",
                                   {"amount_agorot": operation["amount_agorot"], "sender_id": operation["customer_id"],
                                    **{name: details[name] for name in ("fee_quote_version", "fee_policy_version", "quote_fee_agorot", "quote_taxable_agorot")}})
        conn.execute("UPDATE transfer_details SET recipient_approved_fee_quote_version = fee_quote_version WHERE operation_id = %s", (operation["operation_id"],))

    def _check_risk_and_post(self, conn: psycopg.Connection, principal: Principal, operation: dict, at: datetime) -> dict:
        verdict = self.risk.assess(conn, principal, operation, risk.PRE_COMMIT, at)

        if verdict.decision == risk.BLOCK:
            operation = self.close_request(conn, operations.transition(conn, principal, at, operation, "BLOCKED", "FRAUD_BLOCK"))
        elif verdict.decision == risk.REVIEW:
            operation = operations.transition(conn, principal, at, operation, IN_REVIEW, ",".join(verdict.reason_codes))
        else:
            operation = self._post(conn, principal, operation, at)

        return operation

    # -------------------------------------------------------------- reviewer
    def apply_review(self, principal: Principal, review: dict, decision: str, reason: str) -> dict:
        """A reviewer lifts or keeps the risk stop. Customer approvals are checked again and never replaced."""
        with self.db.transaction() as conn:
            at, operation = self._open(conn, review["operation_id"])

            if operation["status"] != "EXPIRED":
                operations.require_state(operation, IN_REVIEW)
                risk.require_review_version(operation, review)
                self.risk.resolve(conn, principal, review, (decision, reason), at)
                operation = self._after_review(conn, principal, operation, decision, at)

            return self.view(conn, principal, operation)

    def _after_review(self, conn: psycopg.Connection, principal: Principal, operation: dict, decision: str, at: datetime) -> dict:
        details = self._details(conn, operation["operation_id"])
        recipient_agreed = details["recipient_approved_fee_quote_version"] == details["fee_quote_version"]

        if decision == risk.BLOCK:
            operation = self.close_request(conn, operations.transition(conn, principal, at, operation, "BLOCKED", "REVIEWER_BLOCK"))
        elif not recipient_agreed:
            operation = operations.transition(conn, principal, at, operation, PENDING)
        elif self._quote_changed(conn, operation, details, at):
            operation = self._requote(conn, principal, operation, at)
        else:
            operation = self._post(conn, principal, operation, at)

        return operation

    # -------------------------------------------------------------- posting
    def _post(self, conn: psycopg.Connection, principal: Principal, operation: dict, at: datetime) -> dict:
        """Final check against the present state, then everything in one transaction."""
        sender, recipient, amount = operation["customer_id"], operation["counterparty_customer_id"], operation["amount_agorot"]

        try:
            policy.check_transfer(conn, sender, recipient, amount, at, operation["operation_id"])
            require_funds(conn, operation, at)
        except DomainError as refusal:  # nothing was written since the check began; the refusal itself must be stored
            closed = operations.transition(conn, principal, at, operation, "REJECTED", refusal.code)
        else:
            closed = self._move_money(conn, principal, operation, at)

        return self.close_request(conn, closed)

    def _move_money(self, conn: psycopg.Connection, principal: Principal, operation: dict, at: datetime) -> dict:
        sender, recipient, amount = operation["customer_id"], operation["counterparty_customer_id"], operation["amount_agorot"]
        quote = policy.quote_fee(conn, recipient, amount, at)
        posted = operations.mark_posted(conn, principal, at, operation, [(ledger.wallet_of(sender), "PRINCIPAL_DEBIT", -amount),
                                                                         (ledger.wallet_of(recipient), "PRINCIPAL_CREDIT", amount)])
        policy.count_posted_transfer(conn, sender, recipient, amount, at)
        self._accrue(conn, principal, posted, quote, at)

        return posted

    @staticmethod
    def _accrue(conn: psycopg.Connection, principal: Principal, operation: dict, quote: policy.FeeQuote, at: datetime) -> None:
        """One accrual per posted transfer, also when the fee is zero. It is a debt, not a deduction from the credit."""
        row = conn.execute("""INSERT INTO fee_accruals (fee_accrual_id, recipient_customer_id, source_operation_id, fee_policy_version, business_year, business_month,
                                received_amount_agorot, received_before_agorot, taxable_agorot, applied_rate, fee_agorot, accrued_at, status)
                              VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *""",
                           (f"ACC-{operation['operation_id']}", operation["counterparty_customer_id"], operation["operation_id"], quote.policy_version,
                            quote.business_year, clock.israel_month(at), operation["amount_agorot"], quote.received_before_agorot, quote.taxable_agorot,
                            quote.rate, quote.fee_agorot, at, "ACCRUED" if quote.fee_agorot else "NO_FEE")).fetchone()
        journal.publish_entity(conn, principal, at, ("FEE_ACCRUAL", row["fee_accrual_id"], 1), {**row, "customer_id": row["recipient_customer_id"]})

    # -------------------------------------------------------------- quotes
    def _quote_changed(self, conn: psycopg.Connection, operation: dict, details: dict, at: datetime) -> bool:
        return not policy.quote_fee(conn, operation["counterparty_customer_id"], operation["amount_agorot"], at).same_cost(details)

    @staticmethod
    def _quote(conn: psycopg.Connection, operation: dict, at: datetime) -> None:
        quote = policy.quote_fee(conn, operation["counterparty_customer_id"], operation["amount_agorot"], at)
        conn.execute("""UPDATE transfer_details SET fee_quote_version = fee_quote_version + 1, fee_policy_version = %s, quoted_at = %s, quote_business_year = %s,
                          quote_received_before_agorot = %s, quote_taxable_agorot = %s, quote_fee_agorot = %s WHERE operation_id = %s""",
                     (quote.policy_version, at, quote.business_year, quote.received_before_agorot, quote.taxable_agorot, quote.fee_agorot, operation["operation_id"]))

    def _requote(self, conn: psycopg.Connection, principal: Principal, operation: dict, at: datetime) -> dict:
        self._quote(conn, operation, at)

        return operations.transition(conn, principal, at, operation, PENDING, "FEE_QUOTE_CHANGED")

    # -------------------------------------------------------------- shared
    def _open(self, conn: psycopg.Connection, operation_id: str) -> tuple[datetime, dict]:
        operation = operations.lock(conn, operation_id, TRANSFER)
        at = clock.now(conn)
        current = operations.expire_if_due(conn, operation, at)

        return at, self.close_request(conn, current)

    @staticmethod
    def _require_party(principal: Principal, operation: dict, party: str) -> None:
        if principal.customer_id != operation[party]:
            raise Forbidden("אין הרשאה לפעולה הזאת")

    @staticmethod
    def close_request(conn: psycopg.Connection, operation: dict) -> dict:
        """A linked payment request is paid only by a posted transfer."""
        if operation["status"] in operations.FINAL_STATES:
            conn.execute("""UPDATE payment_requests SET status = %s, row_version = row_version + 1
                            WHERE transfer_operation_id = %s AND status = 'AWAITING_TRANSFER'""",
                         ("PAID" if operation["status"] == "POSTED" else "NOT_COMPLETED", operation["operation_id"]))

        return operation

    @staticmethod
    def _details(conn: psycopg.Connection, operation_id: str) -> dict:
        return conn.execute("""SELECT d.*, f.recipient_fee_rate, f.verification_status AS fee_policy_status FROM transfer_details d
                               LEFT JOIN fee_policies f USING (fee_policy_version) WHERE operation_id = %s""", (operation_id,)).fetchone()

    def show(self, principal: Principal, operation_id: str) -> dict:
        with self.db.transaction() as conn:
            return self.view(conn, principal, operations.authorize_view(conn, principal, operation_id))

    def view(self, conn: psycopg.Connection, principal: Principal, operation: dict) -> dict:
        """Each side sees its own terms only: the sender's funding gap, or the recipient's fee quote."""
        details = self._details(conn, operation["operation_id"])
        extra: dict[str, object] = {"sender_fee_agorot": 0, "payment_request_id": details["payment_request_id"]}

        if principal.customer_id == operation["counterparty_customer_id"] or principal.role != CUSTOMER:
            extra |= {"fee_quote_version": details["fee_quote_version"], "fee_policy_version": details["fee_policy_version"],
                      "recipient_fee_rate": details["recipient_fee_rate"], "recipient_fee_agorot": details["quote_fee_agorot"],
                      "taxable_agorot": details["quote_taxable_agorot"], "fee_policy_status": details["fee_policy_status"],
                      "credit_agorot": operation["amount_agorot"]}

        if principal.customer_id == operation["customer_id"] and operation["status"] == AWAITING:
            at = clock.now(conn)
            wallet = ledger.available(conn, operation["customer_id"], at)
            extra |= {"required_total_agorot": operation["amount_agorot"], "wallet_available_agorot": wallet,
                      "funding_gap_agorot": max(0, operation["amount_agorot"] - wallet), "sending_room_agorot": policy.sending_room(conn, operation["customer_id"], at)}

        return operations.describe(operation, **extra)


def require_funds(conn: psycopg.Connection, operation: dict, at: datetime) -> None:
    """Booked balance less the holds of OTHER operations: an operation's own hold is not deducted again."""
    spendable = ledger.available(conn, operation["customer_id"], at, operation["operation_id"])

    if operation["amount_agorot"] > spendable:
        raise InsufficientFunds(f"היתרה הזמינה היא {format_ils(spendable)}", maximum_agorot=max(0, spendable),
                                gap_agorot=operation["amount_agorot"] - spendable, possible_sources=["CARD", "MATURED_DEPOSIT"])


class PaymentRequestService:
    """A request reserves and charges nothing. Approval by the payer creates the payer's own transfer."""

    def __init__(self, db: Database, transfers: TransferService):
        self.db = db
        self.transfers = transfers

    def request(self, principal: Principal, payer_id: str, amount_agorot: int, idempotency_key: str, note: str = "") -> dict:
        principal.require(CUSTOMER)
        require_positive_agorot(amount_agorot)

        with self.db.transaction() as conn:
            TransferService.require_other_active_customer(conn, principal.customer_id, payer_id)
            key = operations.scoped_key(principal, "PAYMENT_REQUEST", idempotency_key)
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
            row = conn.execute("SELECT * FROM payment_requests WHERE idempotency_key = %s", (key,)).fetchone()

            if row is None:
                at = clock.now(conn)
                row = conn.execute("""INSERT INTO payment_requests (payment_request_id, requester_customer_id, payer_customer_id, amount_agorot, note, status,
                                        created_at, expires_at, correlation_id, idempotency_key)
                                      VALUES (%s, %s, %s, %s, %s, 'PENDING_PAYER', %s, %s, %s, %s) RETURNING *""",
                                   (f"PRQ-{uuid4().hex}", principal.customer_id, payer_id, amount_agorot, note[:200], at, at + operations.HOLD_LIFETIME,
                                    principal.correlation_id, key)).fetchone()
                journal.audit(conn, principal, at, "REQUEST", ("PAYMENT_REQUEST", row["payment_request_id"]), amount_agorot=amount_agorot)
            elif (row["payer_customer_id"], row["amount_agorot"]) != (payer_id, amount_agorot):
                raise operations.IdempotencyConflict("אותו מפתח שימש לבקשה אחרת")

            return self._view(row)

    def approve(self, principal: Principal, payment_request_id: str, approved_amount_agorot: int) -> dict:
        """The payer agrees: a draft transfer is created and confirmed as the payer. The requester must still approve the credit."""
        with self.db.transaction() as conn:
            row, at = self._locked(conn, principal, payment_request_id)

            if row["status"] == "PENDING_PAYER":
                if approved_amount_agorot != row["amount_agorot"]:
                    raise StaleVersion("הסכום שאושר שונה מסכום הבקשה", amount_agorot=row["amount_agorot"])

                operations.record_approval(conn, principal, at, ("PAYMENT_REQUEST", payment_request_id, 1), "PAYER", {"amount_agorot": row["amount_agorot"]})
                draft = self.transfers.create_draft(conn, principal, (principal.customer_id, row["requester_customer_id"], row["amount_agorot"]),
                                                    payment_request_id, payment_request_id)
                row = self._set(conn, row, "AWAITING_TRANSFER", draft["operation_id"])

            if row["transfer_operation_id"] is None:
                raise WrongState("בקשת התשלום אינה פתוחה", status=row["status"])

            operation = conn.execute("SELECT * FROM operations WHERE operation_id = %s", (row["transfer_operation_id"],)).fetchone()

        # A separate transaction: when funds are missing the draft stays, and the payer can fund it and confirm again.
        return self.transfers.confirm(principal, operation["operation_id"], operation["row_version"], row["amount_agorot"])

    def reject(self, principal: Principal, payment_request_id: str) -> dict:
        with self.db.transaction() as conn:
            row, at = self._locked(conn, principal, payment_request_id)

            if row["status"] == "PENDING_PAYER":
                operations.record_approval(conn, principal, at, ("PAYMENT_REQUEST", payment_request_id, 1), "PAYER", {"amount_agorot": row["amount_agorot"]}, "REJECTED")
                row = self._set(conn, row, "REJECTED")
            elif row["status"] not in ("REJECTED", "EXPIRED"):
                raise WrongState("הבקשה כבר אושרה; אפשר לבטל את ההעברה עצמה", status=row["status"])

            return self._view(row)

    def pending(self, principal: Principal) -> list[dict]:
        principal.require(CUSTOMER)

        with self.db.transaction() as conn:
            rows = conn.execute("""SELECT * FROM payment_requests WHERE payer_customer_id = %s AND status = 'PENDING_PAYER' AND expires_at > %s
                                   ORDER BY created_at""", (principal.customer_id, clock.now(conn))).fetchall()

        return [self._view(row) for row in rows]

    def _locked(self, conn: psycopg.Connection, principal: Principal, payment_request_id: str) -> tuple[dict, datetime]:
        principal.require(CUSTOMER)
        row = conn.execute("SELECT * FROM payment_requests WHERE payment_request_id = %s FOR UPDATE", (payment_request_id,)).fetchone()

        if row is None or row["payer_customer_id"] != principal.customer_id:
            raise Forbidden("אין הרשאה לבקשה הזאת")

        at = clock.now(conn)
        overdue = row["status"] == "PENDING_PAYER" and row["expires_at"] <= at

        return (self._set(conn, row, "EXPIRED") if overdue else row), at

    @staticmethod
    def _set(conn: psycopg.Connection, row: dict, status: str, operation_id: str | None = None) -> dict:
        return conn.execute("""UPDATE payment_requests SET status = %s, transfer_operation_id = coalesce(%s, transfer_operation_id), row_version = row_version + 1
                               WHERE payment_request_id = %s RETURNING *""", (status, operation_id, row["payment_request_id"])).fetchone()

    @staticmethod
    def _view(row: dict) -> dict:
        next_action = {"PENDING_PAYER": "PAYER_APPROVAL", "AWAITING_TRANSFER": "RECIPIENT_APPROVAL"}.get(row["status"], operations.NO_ACTION)

        return journal.jsonable({"operation_id": row["payment_request_id"], "operation_type": "PAYMENT_REQUEST", "next_action": next_action, "money_moved": row["status"] == "PAID",
                                 **{name: row[name] for name in ("status", "row_version", "expires_at", "correlation_id", "amount_agorot", "requester_customer_id",
                                                                 "payer_customer_id", "transfer_operation_id", "note")}})
