"""Read-only answers: balances, history, funding sources and plain explanations of one operation's real state."""
from __future__ import annotations

from datetime import datetime

import psycopg

from . import cards, clock, journal, ledger, operations, policy, risk
from .db import Database
from .identity import ADMIN, CUSTOMER, FRAUD_REVIEWER, Principal, authorize_customer
from .money import format_ils, require_positive_agorot
from .names import TYPE_NAMES, reasons

MAX_ROWS = 200
STATE_TEXT = {
    "AWAITING_CONFIRMATION": "טיוטה שממתינה לאישור היוזם. שום סכום לא נשמר ולא הועבר.", "PENDING_RECIPIENT": "הסכום שמור אצל השולח וממתין לאישור המקבל. הכסף עדיין לא הועבר.",
    "REVIEW_REQUIRED": "הסכום שמור וממתין להחלטת בודק מורשה. הכסף עדיין לא הועבר.", "PENDING_GATEWAY": "החיוב נשלח לחברת הכרטיס ועדיין אין תשובה. הארנק לא זוכה.",
    "GATEWAY_CONFIRMED": "החיוב בכרטיס אושר והזיכוי בארנק עדיין לא נרשם.", "RECONCILIATION_REQUIRED": "תוצאת החיוב בכרטיס אינה ידועה. המסגרת שמורה והארנק לא זוכה עד לבירור.",
    "POSTED": "הפעולה הושלמה ונרשמה בספר התנועות.", "REJECTED": "הפעולה נדחתה. לא הועבר כסף והסכום השמור שוחרר.", "CANCELLED": "הפעולה בוטלה. לא הועבר כסף והסכום השמור שוחרר.",
    "EXPIRED": "תוקף הפעולה פג. לא הועבר כסף והסכום השמור שוחרר.", "BLOCKED": "הפעולה נחסמה בבדיקת סיכון. לא הועבר כסף והסכום השמור שוחרר.",
    "DECLINED": "חברת הכרטיס סירבה לחיוב. הארנק לא זוכה והמסגרת שוחררה.",
}


class QueryService:
    def __init__(self, db: Database):
        self.db = db

    def balance(self, principal: Principal, customer_id: str | None = None) -> dict:
        with self.db.transaction() as conn:
            customer = authorize_customer(conn, principal, customer_id)["customer_id"]
            at = clock.now(conn)
            booked, held = ledger.account_balance(conn, ledger.wallet_of(customer)), ledger.held(conn, customer, at)
            deposits = conn.execute("""SELECT coalesce(sum(principal_agorot), 0)::bigint AS principal, coalesce(sum(maturity_interest_agorot), 0)::bigint AS interest
                                       FROM deposit_positions WHERE customer_id = %s AND status = 'OPEN'""", (customer,)).fetchone()
            owed = conn.execute("""SELECT coalesce(sum(fee_agorot), 0)::bigint AS owed FROM fee_accruals WHERE recipient_customer_id = %s AND status IN ('ACCRUED', 'INVOICED')""",
                                (customer,)).fetchone()["owed"]

        return {"status": "OK", "customer_id": customer, "currency": "ILS", "booked_agorot": booked, "held_agorot": held, "available_agorot": booked - held,
                "deposit_principal_agorot": deposits["principal"], "expected_interest_agorot": deposits["interest"], "accrued_fee_debt_agorot": owed,
                "as_of": journal.utc_text(at), "source": "OPERATIONAL_LEDGER"}

    def room(self, principal: Principal, customer_id: str | None = None) -> dict:
        """What is left in every activity limit, shown only to the customer and authorised staff."""
        with self.db.transaction() as conn:
            customer = authorize_customer(conn, principal, customer_id)["customer_id"]
            at = clock.now(conn)
            left = {**policy.sending_room(conn, customer, at), **policy.receiving_room(conn, customer, at)}
            version = policy.activity_limits(conn, at)["activity_limit_version"]

        return {"status": "OK", "customer_id": customer, "activity_limit_version": version, "as_of": journal.utc_text(at), **{f"{name}_left_agorot": amount for name, amount in left.items()}}

    def transactions(self, principal: Principal, customer_id: str | None = None, limit: int = 50) -> list[dict]:
        """Completed movements and unfinished or refused attempts, each operation once, newest first."""
        with self.db.transaction() as conn:
            customer = authorize_customer(conn, principal, customer_id)["customer_id"]
            rows = conn.execute("""SELECT o.operation_id, o.operation_type, o.status, o.status_reason, o.amount_agorot, o.customer_id, o.counterparty_customer_id, o.created_at,
                                     o.posted_at, o.ledger_transaction_id, o.pricing_profile,
                                     (SELECT coalesce(sum(e.amount_agorot), 0)::bigint FROM ledger_entries e
                                       WHERE e.ledger_transaction_id = o.ledger_transaction_id AND e.account_id = %(wallet)s) AS wallet_change_agorot
                                   FROM operations o
                                   WHERE o.customer_id = %(customer)s OR (o.counterparty_customer_id = %(customer)s AND o.status <> 'AWAITING_CONFIRMATION')
                                   ORDER BY coalesce(o.posted_at, o.created_at) DESC, o.operation_id LIMIT %(limit)s""",
                                {"wallet": ledger.wallet_of(customer), "customer": customer, "limit": max(1, min(limit, MAX_ROWS))}).fetchall()

        return journal.jsonable([{**row, "type_name": TYPE_NAMES[row["operation_type"]], "money_moved": row["status"] == "POSTED",
                                  "direction": "OUT" if row["wallet_change_agorot"] < 0 else "IN" if row["wallet_change_agorot"] > 0 else "NONE"} for row in rows])

    def funding_sources(self, principal: Principal, amount_agorot: int) -> dict:
        """Each source once. An open deposit is listed as locked money, and is never added to what can be spent."""
        principal.require(CUSTOMER)
        require_positive_agorot(amount_agorot)

        with self.db.transaction() as conn:
            at = clock.now(conn)
            wallet = ledger.available(conn, principal.customer_id, at)
            own_cards = conn.execute("SELECT * FROM cards WHERE customer_id = %s AND status = 'ACTIVE' ORDER BY card_id", (principal.customer_id,)).fetchall()
            held_deposits = conn.execute("SELECT * FROM deposit_positions WHERE customer_id = %s AND status = 'OPEN' ORDER BY matures_at", (principal.customer_id,)).fetchall()

        gap = max(0, amount_agorot - wallet)
        sources = [{"source": "WALLET", "available_agorot": wallet, "covers_amount": gap == 0}]
        sources += [{"source": "CARD", "card_id": card["card_id"], "available_agorot": cards.free_credit(card), "charge_needed_agorot": gap} for card in own_cards]
        sources += [_deposit_source(position, at) for position in held_deposits]

        return {"status": "OK", "amount_agorot": amount_agorot, "funding_gap_agorot": gap, "sources": journal.jsonable(sources), "as_of": journal.utc_text(at),
                "note": "בחירת מקור מחייבת אישור מפורש של הסכום. טעינה או פדיון אינם מאשרים את ההעברה עצמה."}

    def deposits(self, principal: Principal, customer_id: str | None = None) -> list[dict]:
        """Every deposit once, with interest that is still expected kept apart from interest that was paid."""
        with self.db.transaction() as conn:
            customer = authorize_customer(conn, principal, customer_id)["customer_id"]
            at = clock.now(conn)
            rows = conn.execute("SELECT * FROM deposit_positions WHERE customer_id = %s ORDER BY matures_at", (customer,)).fetchall()

        return journal.jsonable([{**row, "redeemable": row["status"] == "OPEN" and row["matures_at"] <= at, "expected_interest_agorot": row["maturity_interest_agorot"] * (row["status"] == "OPEN"),
                                  "paid_interest_agorot": row["maturity_interest_agorot"] * (row["status"] == "MATURED")} for row in rows])

    def pending_incoming(self, principal: Principal) -> list[str]:
        principal.require(CUSTOMER)
        rows = self.db.fetch("""SELECT operation_id FROM operations, exercise_clock WHERE counterparty_customer_id = %s AND operation_type = 'TRANSFER'
                                AND status = 'PENDING_RECIPIENT' AND expires_at > instant ORDER BY created_at""", (principal.customer_id,))

        return [row["operation_id"] for row in rows]

    def status(self, principal: Principal, operation_id: str) -> dict:
        """The stored state now, with its risk decision for those who may see it."""
        with self.db.transaction() as conn:
            operation = operations.authorize_view(conn, principal, operation_id)
            overdue = operation["status"] in operations.EXPIRING_STATES and operation["expires_at"] <= clock.now(conn)
            shown = {**operation, "status": "EXPIRED"} if overdue else operation
            extra = self._details(conn, principal, operation)

        return operations.describe(shown, explanation=explain(shown, principal), **extra)

    @staticmethod
    def _details(conn: psycopg.Connection, principal: Principal, operation: dict) -> dict:
        extra: dict[str, object] = {"type_name": TYPE_NAMES[operation["operation_type"]]}

        if principal.role in (FRAUD_REVIEWER, ADMIN):
            extra["risk"] = journal.jsonable(risk.latest_assessment(conn, operation["operation_id"]))

        if principal.customer_id is None or principal.customer_id == operation["counterparty_customer_id"]:
            accrual = conn.execute("SELECT fee_agorot, status, fee_policy_version, fee_invoice_id FROM fee_accruals WHERE source_operation_id = %s", (operation["operation_id"],)).fetchone()
            extra["fee_accrual"] = journal.jsonable(accrual)

        return extra


def _deposit_source(position: dict, at: datetime) -> dict:
    matured = position["matures_at"] <= at
    total = position["principal_agorot"] + position["maturity_interest_agorot"]

    return {"source": "MATURED_DEPOSIT" if matured else "LOCKED_DEPOSIT", "deposit_position_id": position["deposit_position_id"], "available_agorot": total if matured else 0,
            "principal_agorot": position["principal_agorot"], "matures_at": position["matures_at"]}


def explain(operation: dict, principal: Principal) -> str:
    """A sentence from the stored row only. A waiting or refused operation is never told as money that moved."""
    name, amount = TYPE_NAMES[operation["operation_type"]], format_ils(operation["amount_agorot"])
    other = operation["counterparty_customer_id"] if principal.customer_id == operation["customer_id"] else operation["customer_id"]
    parties = f" מול {other}" if operation["counterparty_customer_id"] else ""
    reason = f" סיבה: {reasons(operation['status_reason'].split(','))}." if operation["status_reason"] else ""

    return f"{name} על סך {amount}{parties}. {STATE_TEXT[operation['status']]}{reason}"
