"""Simulated deposits: how much may be locked, opening against an accepted offer, and a single redemption."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import psycopg

from . import clock, journal, ledger, operations, policy
from .db import Database
from .errors import Forbidden, InsufficientFunds, InvalidInput, NeedsInformation, NotEligible, WrongState
from .identity import ADMIN, CUSTOMER, Principal
from .money import deposit_interest, format_ils

DEPOSIT_OPEN, DEPOSIT_REDEMPTION = "DEPOSIT_OPEN", "DEPOSIT_REDEMPTION"
LIQUIDITY_QUESTIONS = {
    "allow_locked_deposit": "האם נוח לך לנעול חלק מהכסף לתקופה קצובה?",
    "minimum_liquid_balance_agorot": "איזה סכום חייב להישאר זמין בארנק?",
    "max_lock_days": "לכמה ימים לכל היותר אפשר לנעול?",
    "known_upcoming_obligation_agorot": "האם יש הוצאה ידועה בתקופה הקרובה, ובאיזה סכום?",
}


def product(conn: psycopg.Connection, deposit_product_id: str, at: datetime) -> dict:
    """Catalog validity is checked on the opening date, both ends included."""
    row = conn.execute("""SELECT * FROM deposit_products WHERE deposit_product_id = %s AND active AND %s BETWEEN valid_from AND valid_to""",
                       (deposit_product_id, clock.israel_day(at))).fetchone()

    if row is None:
        raise NotEligible("הפיקדון אינו מוצע במועד הזה", product_id=deposit_product_id)

    return row


def _reserved_obligation(conn: psycopg.Connection, preference: dict, matures_at: datetime) -> int:
    """A known expense due by maturity. If it is already held or paid by a linked operation it is not deducted again."""
    amount = preference["known_upcoming_obligation_agorot"]
    due_at = preference["known_obligation_due_at"]
    after_maturity = due_at is not None and due_at > matures_at
    linked = conn.execute("SELECT status FROM operations WHERE operation_id = %s", (preference["obligation_operation_id"],)).fetchone()
    covered = linked is not None and linked["status"] in ("POSTED", "PENDING_RECIPIENT", "REVIEW_REQUIRED")

    return 0 if after_maturity or covered else amount


def liquidity(conn: psycopg.Connection, customer_id: str, terms: dict, at: datetime) -> dict:
    """The principal this customer may lock, with every figure that led to it."""
    preference = conn.execute("SELECT * FROM liquidity_preferences WHERE customer_id = %s ORDER BY preference_version DESC LIMIT 1", (customer_id,)).fetchone()
    missing = [name for name in LIQUIDITY_QUESTIONS if preference is None or preference[name] is None]

    if missing:
        raise NeedsInformation("חסר מידע על נזילות; יש לשאול את הלקוח לפני הצעה", questions=[LIQUIDITY_QUESTIONS[name] for name in missing])

    if not preference["allow_locked_deposit"]:
        raise NotEligible("הלקוח הצהיר שאינו מעוניין לנעול כסף")

    if terms["term_days"] > preference["max_lock_days"]:
        raise NotEligible("תקופת הפיקדון ארוכה מהתקופה שהלקוח הסכים לה", max_lock_days=preference["max_lock_days"])

    spendable = ledger.available(conn, customer_id, at)
    obligation = _reserved_obligation(conn, preference, at + timedelta(days=terms["term_days"]))
    allowed = min(max(0, spendable - preference["minimum_liquid_balance_agorot"] - obligation), terms["max_principal_agorot"])

    return {"wallet_available_agorot": spendable, "liquidity_floor_agorot": preference["minimum_liquid_balance_agorot"], "known_obligation_agorot": obligation,
            "allowed_principal_agorot": allowed, "preference_version": preference["preference_version"]}


def calculate(conn: psycopg.Connection, customer_id: str, terms: dict, principal_agorot: int, at: datetime) -> dict:
    room = liquidity(conn, customer_id, terms, at)

    if not terms["min_principal_agorot"] <= principal_agorot <= terms["max_principal_agorot"]:
        raise InvalidInput(f"הקרן במוצר הזה היא בין {format_ils(terms['min_principal_agorot'])} ל־{format_ils(terms['max_principal_agorot'])}")

    if principal_agorot > room["allowed_principal_agorot"]:
        raise InsufficientFunds(f"אחרי שמירת הנזילות אפשר להפקיד עד {format_ils(room['allowed_principal_agorot'])}", maximum_agorot=room["allowed_principal_agorot"])

    interest = deposit_interest(principal_agorot, terms["annual_rate_bps"], terms["term_days"])
    policy.check_capacity(conn, customer_id, interest, at)  # the principal is already inside the capacity; only the interest is new

    return {**room, "principal_agorot": principal_agorot, "annual_rate_bps": terms["annual_rate_bps"], "term_days": terms["term_days"],
            "expected_interest_agorot": interest, "redemption_total_agorot": principal_agorot + interest}


class DepositService:
    def __init__(self, db: Database):
        self.db = db

    def open_from_offer(self, conn: psycopg.Connection, principal: Principal, offer: dict, at: datetime) -> dict:
        """Called inside the acceptance transaction, with the wallet locked and both approvals recorded."""
        terms = product(conn, offer["product_id"], at)

        if terms["product_version"] != offer["terms_version"]:
            raise NotEligible("תנאי הפיקדון השתנו; נדרשת הצעה חדשה")

        figures = calculate(conn, offer["customer_id"], terms, offer["principal_agorot"], at)
        customer_id, amount = offer["customer_id"], offer["principal_agorot"]
        operation = operations.create(conn, principal, at, operation_id=f"OP-DEP-{offer['offer_id']}-{offer['offer_version']}", operation_type=DEPOSIT_OPEN,
                                      customer_id=customer_id, amount_agorot=amount, idempotency_key=f"deposit:{offer['offer_id']}:{offer['offer_version']}")
        operation = operations.mark_posted(conn, principal, at, operation, [(ledger.wallet_of(customer_id), "DEPOSIT_DEBIT", -amount),
                                                                            (ledger.deposit_account_of(customer_id), "DEPOSIT_PRINCIPAL", amount)])
        opened_at = at.astimezone(timezone.utc)
        row = conn.execute("""INSERT INTO deposit_positions (deposit_position_id, customer_id, deposit_product_id, product_version, principal_agorot, annual_rate_bps, term_days,
                                maturity_interest_agorot, opened_at, matures_at, status, source_offer_id, source_offer_version, opening_operation_id)
                              VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'OPEN', %s, %s, %s) RETURNING *""",
                           (f"DPS-{uuid4().hex}", customer_id, terms["deposit_product_id"], terms["product_version"], amount, terms["annual_rate_bps"], terms["term_days"],
                            figures["expected_interest_agorot"], opened_at, opened_at + timedelta(days=terms["term_days"]), offer["offer_id"], offer["offer_version"],
                            operation["operation_id"])).fetchone()
        journal.publish_entity(conn, principal, at, ("DEPOSIT", row["deposit_position_id"], 1), row)

        return operations.describe(operation, deposit=journal.jsonable(row))

    def redeem(self, principal: Principal, deposit_position_id: str) -> dict:
        """The owner's request and the scheduled job share one operation id, so the deposit pays out once."""
        principal.require(CUSTOMER, ADMIN)

        with self.db.transaction() as conn:
            position = self._owned(conn, principal, deposit_position_id)
            ledger.lock_wallets(conn, position["customer_id"])
            position = conn.execute("SELECT * FROM deposit_positions WHERE deposit_position_id = %s FOR UPDATE", (deposit_position_id,)).fetchone()
            at = clock.now(conn)

            if position["status"] == "OPEN":
                if position["matures_at"] > at:
                    raise WrongState("הפיקדון טרם הבשיל ואין פדיון מוקדם", matures_at=journal.utc_text(position["matures_at"]))

                position = self._pay_out(conn, principal, position, at)

            operation = conn.execute("SELECT * FROM operations WHERE operation_id = %s", (position["maturity_operation_id"],)).fetchone()

            return operations.describe(operation, principal_agorot=position["principal_agorot"], interest_agorot=position["maturity_interest_agorot"],
                                       deposit_position_id=deposit_position_id)

    @staticmethod
    def _pay_out(conn: psycopg.Connection, principal: Principal, position: dict, at: datetime) -> dict:
        customer_id, amount, interest = position["customer_id"], position["principal_agorot"], position["maturity_interest_agorot"]
        operation = operations.create(conn, principal, at, operation_id=f"OP-REDEEM-{position['deposit_position_id']}", operation_type=DEPOSIT_REDEMPTION,
                                      customer_id=customer_id, amount_agorot=amount, idempotency_key=f"redeem:{position['deposit_position_id']}")
        lines = [(ledger.deposit_account_of(customer_id), "DEPOSIT_RELEASE", -amount), (ledger.wallet_of(customer_id), "DEPOSIT_RETURN", amount)]

        if interest:
            lines += [(ledger.SYS_INTEREST, "INTEREST_FUNDING", -interest), (ledger.wallet_of(customer_id), "INTEREST_CREDIT", interest)]

        operations.mark_posted(conn, principal, at, operation, lines)
        row = conn.execute("""UPDATE deposit_positions SET status = 'MATURED', closed_at = %s, maturity_operation_id = %s, row_version = row_version + 1
                              WHERE deposit_position_id = %s RETURNING *""", (at, operation["operation_id"], position["deposit_position_id"])).fetchone()
        journal.publish_entity(conn, principal, at, ("DEPOSIT", row["deposit_position_id"], row["row_version"]), row)

        return row

    def mature_due(self, principal: Principal) -> list[dict]:
        principal.require(ADMIN)
        due = self.db.fetch("""SELECT deposit_position_id FROM deposit_positions, exercise_clock WHERE status = 'OPEN' AND matures_at <= instant ORDER BY matures_at""")

        return [self.redeem(principal, position["deposit_position_id"]) for position in due]

    @staticmethod
    def _owned(conn: psycopg.Connection, principal: Principal, deposit_position_id: str) -> dict:
        row = conn.execute("SELECT * FROM deposit_positions WHERE deposit_position_id = %s", (deposit_position_id,)).fetchone()

        if row is None or (principal.role == CUSTOMER and row["customer_id"] != principal.customer_id):
            raise Forbidden("אין הרשאה לפיקדון הזה")

        return row
