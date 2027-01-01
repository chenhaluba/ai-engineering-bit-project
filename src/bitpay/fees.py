"""Monthly recipient-fee invoices. An invoice sums the original accruals; collection never recalculates a rate."""
from __future__ import annotations

from datetime import datetime, time
from uuid import uuid4

import psycopg

from . import cards, clock, journal, ledger, operations
from .clock import ISRAEL
from .db import Database
from .errors import Forbidden, InsufficientFunds, InvalidInput, NeedsInformation
from .identity import ADMIN, CUSTOMER, Principal

FEE_COLLECTION = "FEE_COLLECTION"
CARD, BALANCE = "CARD", "BALANCE"
INVOICED_VERSION, COLLECTED_VERSION = 2, 3  # an accrual is created as version 1 and moves through these states once


def due_time(business_month: str, day: int, local_time: time) -> datetime:
    """The collection time in the month AFTER the business month, in Israel time."""
    year, month = (int(part) for part in business_month.split("-"))
    year, month = (year + 1, 1) if month == 12 else (year, month + 1)

    return datetime(year, month, day, local_time.hour, local_time.minute, tzinfo=ISRAEL)


class FeeService:
    def __init__(self, db: Database, gateway: cards.CardGateway):
        self.db = db
        self.gateway = gateway

    # -------------------------------------------------------------- authorization
    def authorize_collection(self, principal: Principal, method: str, card_id: str | None = None) -> dict:
        """The owner chooses how monthly fees are collected. It can be changed; it is never assumed."""
        principal.require(CUSTOMER)

        if method not in (CARD, BALANCE) or (method == CARD) != (card_id is not None):
            raise InvalidInput("יש לבחור CARD עם כרטיס, או BALANCE")

        with self.db.transaction() as conn:
            at = clock.now(conn)

            if card_id is not None:
                cards.locked_card(conn, card_id, principal.customer_id)

            approval_id = operations.record_approval(conn, principal, at, ("FEE_AUTHORIZATION", principal.customer_id, 1), "OWNER", {"method": method, "card_id": card_id})
            conn.execute("""INSERT INTO fee_collection_authorizations VALUES (%s, %s, %s, %s, %s) ON CONFLICT (customer_id) DO UPDATE
                            SET collection_method = EXCLUDED.collection_method, card_id = EXCLUDED.card_id, approval_id = EXCLUDED.approval_id, authorized_at = EXCLUDED.authorized_at""",
                         (principal.customer_id, method, card_id, approval_id, at))

        return {"status": "AUTHORIZED", "collection_method": method, "card_id": card_id, "approval_reference": approval_id}

    # -------------------------------------------------------------- invoices
    def create_invoices(self, principal: Principal, business_month: str) -> list[dict]:
        """One invoice per customer and month with the accruals of that month. Repeating it changes nothing."""
        principal.require(ADMIN)

        with self.db.transaction() as conn:
            at = clock.now(conn)
            policy_row = conn.execute("SELECT collection_day, collection_local_time FROM fee_policies ORDER BY effective_from LIMIT 1").fetchone()
            due_at = due_time(business_month, policy_row["collection_day"], policy_row["collection_local_time"])

            if business_month >= clock.israel_month(at):
                raise InvalidInput("החודש עדיין לא הסתיים", business_month=business_month)

            owing = conn.execute("""SELECT recipient_customer_id, sum(fee_agorot)::bigint AS total FROM fee_accruals
                                    WHERE business_month = %s AND status = 'ACCRUED' GROUP BY 1 ORDER BY 1""", (business_month,)).fetchall()

            for debtor in owing:
                self._create_invoice(conn, principal, (debtor["recipient_customer_id"], business_month, debtor["total"], due_at), at)

            return conn.execute("SELECT * FROM fee_invoices WHERE business_month = %s ORDER BY customer_id", (business_month,)).fetchall()

    @staticmethod
    def _create_invoice(conn: psycopg.Connection, principal: Principal, terms: tuple[str, str, int, datetime], at: datetime) -> None:
        customer_id, business_month, total, due_at = terms
        invoice_id = f"INV-{customer_id}-{business_month}"
        row = conn.execute("""INSERT INTO fee_invoices (fee_invoice_id, customer_id, business_month, due_at, invoice_total_agorot, status)
                              VALUES (%s, %s, %s, %s, %s, 'OUTSTANDING') RETURNING *""", (invoice_id, customer_id, business_month, due_at, total)).fetchone()
        accruals = conn.execute("""UPDATE fee_accruals SET status = 'INVOICED', fee_invoice_id = %s
                                   WHERE recipient_customer_id = %s AND business_month = %s AND status = 'ACCRUED' RETURNING *""",
                                (invoice_id, customer_id, business_month)).fetchall()
        journal.audit(conn, principal, at, "INVOICE_CREATED", ("FEE_INVOICE", invoice_id), total_agorot=total)
        journal.publish_entity(conn, principal, at, ("FEE_INVOICE", invoice_id, 1), row)
        FeeService._publish_accruals(conn, principal, accruals, INVOICED_VERSION, at)

    @staticmethod
    def _publish_accruals(conn: psycopg.Connection, principal: Principal, accruals: list[dict], version: int, at: datetime) -> None:
        for accrual in accruals:
            journal.publish_entity(conn, principal, at, ("FEE_ACCRUAL", accrual["fee_accrual_id"], version), {**accrual, "customer_id": accrual["recipient_customer_id"]})

    # -------------------------------------------------------------- collection
    def collect_due(self, principal: Principal) -> list[dict]:
        principal.require(ADMIN)
        invoices = self.db.fetch("""SELECT fee_invoice_id FROM fee_invoices, exercise_clock WHERE status <> 'PAID' AND due_at <= instant ORDER BY fee_invoice_id""")

        return [self.collect(principal, invoice["fee_invoice_id"]) for invoice in invoices]

    def collect(self, principal: Principal, fee_invoice_id: str) -> dict:
        """One collection operation per invoice. A failure leaves the debt open and the balance untouched."""
        principal.require(ADMIN)

        try:
            step = self._start(principal, fee_invoice_id)
        except (InsufficientFunds, NeedsInformation) as refusal:
            self._fail(principal, fee_invoice_id, refusal.code)
            step = None

        if step is not None:
            operation, charge = step
            answer = self.gateway.find(charge["gateway_idempotency_key"]) or cards.call_gateway(self.gateway, charge, operation["amount_agorot"])
            self._finish_card(principal, fee_invoice_id, operation["operation_id"], answer)

        return self.db.fetch("SELECT * FROM fee_invoices WHERE fee_invoice_id = %s", (fee_invoice_id,))[0]

    def _start(self, principal: Principal, fee_invoice_id: str) -> tuple[dict, dict] | None:
        """Collect from the balance now, or reserve card credit and return the charge to send."""
        with self.db.transaction() as conn:
            invoice, at = self._locked_invoice(conn, fee_invoice_id)
            step = None

            if invoice["status"] == "RECONCILIATION_REQUIRED":
                operation = conn.execute("SELECT * FROM operations WHERE operation_id = %s", (invoice["collection_operation_id"],)).fetchone()
                step = (operation, cards.load_charge(conn, operation["operation_id"]))
            elif invoice["status"] == "OUTSTANDING":
                consent = conn.execute("SELECT * FROM fee_collection_authorizations WHERE customer_id = %s", (invoice["customer_id"],)).fetchone()

                if consent is None:
                    raise NeedsInformation("הלקוח לא הרשה גביית עמלה חודשית")

                operation = self._new_attempt(conn, principal, invoice, consent["collection_method"], at)

                if consent["collection_method"] == BALANCE:
                    self._pay(conn, principal, operation, ledger.wallet_of(invoice["customer_id"]), at)
                else:
                    cards.hold_credit(conn, cards.locked_card(conn, consent["card_id"], invoice["customer_id"]), operation)
                    operation = operations.transition(conn, principal, at, operation, cards.SENT)
                    step = (operation, cards.load_charge(conn, operation["operation_id"]))
                    # Until the answer is stored, the charge may have happened: a crash here must lead to a lookup.
                    conn.execute("UPDATE fee_invoices SET status = 'RECONCILIATION_REQUIRED' WHERE fee_invoice_id = %s", (fee_invoice_id,))

        return step

    @staticmethod
    def _locked_invoice(conn: psycopg.Connection, fee_invoice_id: str) -> tuple[dict, datetime]:
        found = conn.execute("SELECT customer_id FROM fee_invoices WHERE fee_invoice_id = %s", (fee_invoice_id,)).fetchone()

        if found is None:
            raise Forbidden("החשבון אינו קיים")

        ledger.lock_wallets(conn, found["customer_id"])
        invoice = conn.execute("SELECT * FROM fee_invoices WHERE fee_invoice_id = %s FOR UPDATE", (fee_invoice_id,)).fetchone()
        at = clock.now(conn)

        if invoice["due_at"] > at:
            raise InvalidInput("מועד הגבייה טרם הגיע", due_at=journal.utc_text(invoice["due_at"]))

        return invoice, at

    @staticmethod
    def _new_attempt(conn: psycopg.Connection, principal: Principal, invoice: dict, method: str, at: datetime) -> dict:
        attempt = invoice["attempt_count"] + 1
        total = invoice["invoice_total_agorot"]

        if method == BALANCE and total > ledger.available(conn, invoice["customer_id"], at):
            raise InsufficientFunds("אין יתרה זמינה לגביית העמלה")

        operation = operations.create(conn, principal, at, operation_id=f"OP-FEE-{invoice['fee_invoice_id']}-{attempt}", operation_type=FEE_COLLECTION,
                                      customer_id=invoice["customer_id"], amount_agorot=total, idempotency_key=f"fee:{invoice['fee_invoice_id']}:{attempt}")
        conn.execute("""UPDATE fee_invoices SET attempt_count = %s, collection_method = %s, collection_operation_id = %s, row_version = row_version + 1
                        WHERE fee_invoice_id = %s""", (attempt, method, operation["operation_id"], invoice["fee_invoice_id"]))

        return operation

    @staticmethod
    def _pay(conn: psycopg.Connection, principal: Principal, operation: dict, source_account: str, at: datetime) -> None:
        """Revenue against the wallet or the card clearing account. A card payment never passes through the wallet."""
        total = operation["amount_agorot"]
        operations.mark_posted(conn, principal, at, operation, [(source_account, "FEE_DEBIT", -total), (ledger.SYS_FEE_REVENUE, "FEE_REVENUE", total)])
        row = conn.execute("""UPDATE fee_invoices SET status = 'PAID', paid_at = %s, failure_reason = NULL, row_version = row_version + 1
                              WHERE collection_operation_id = %s RETURNING *""", (at, operation["operation_id"])).fetchone()
        accruals = conn.execute("UPDATE fee_accruals SET status = 'COLLECTED' WHERE fee_invoice_id = %s RETURNING *", (row["fee_invoice_id"],)).fetchall()
        journal.publish_entity(conn, principal, at, ("FEE_INVOICE", row["fee_invoice_id"], row["row_version"]), row)
        FeeService._publish_accruals(conn, principal, accruals, COLLECTED_VERSION, at)

    def _finish_card(self, principal: Principal, fee_invoice_id: str, operation_id: str, answer: dict | None) -> None:
        with self.db.transaction() as conn:
            operation = operations.lock(conn, operation_id, FEE_COLLECTION)
            at = clock.now(conn)
            waiting = operation["status"] in (cards.SENT, cards.UNKNOWN)

            if waiting and answer is None and operation["status"] == cards.SENT:
                operations.transition(conn, principal, at, operation, cards.UNKNOWN, "GATEWAY_OUTCOME_UNKNOWN")
            elif waiting and answer is not None:
                cards.store_answer(conn, operation_id, answer, at)
                confirmed = answer["outcome"] == "CONFIRMED"
                cards.settle_credit(conn, operation, used=confirmed)

                if confirmed:
                    self._pay(conn, principal, operation, ledger.SYS_CARD_CLEARING, at)
                else:
                    operations.transition(conn, principal, at, operation, "DECLINED", "CARD_DECLINED")
                    conn.execute("""UPDATE fee_invoices SET status = 'OUTSTANDING', failure_reason = 'CARD_DECLINED', row_version = row_version + 1
                                    WHERE fee_invoice_id = %s""", (fee_invoice_id,))

    def _fail(self, principal: Principal, fee_invoice_id: str, reason: str) -> None:
        with self.db.transaction() as conn:
            row = conn.execute("""UPDATE fee_invoices SET failure_reason = %s, row_version = row_version + 1 WHERE fee_invoice_id = %s AND status = 'OUTSTANDING'
                                  RETURNING *""", (reason, fee_invoice_id)).fetchone()

            if row is not None:
                at = clock.now(conn)
                journal.audit(conn, principal, at, "COLLECTION_FAILED", ("FEE_INVOICE", fee_invoice_id), reason=reason)
                journal.publish_entity(conn, principal, at, ("FEE_INVOICE", fee_invoice_id, row["row_version"]), row)
