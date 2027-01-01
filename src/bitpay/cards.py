"""Simulated card charges. The external charge and our ledger are two steps with a stored state between them, never one
atomic transaction: an unknown outcome keeps credit and wallet capacity reserved until the same charge is looked up."""
from __future__ import annotations

from datetime import datetime
from typing import Protocol
from uuid import uuid4

import psycopg

from . import clock, ledger, operations, policy
from .db import Database
from .errors import Forbidden, InsufficientFunds, StaleVersion
from .identity import ADMIN, CUSTOMER, Principal
from .money import format_ils, require_positive_agorot

CARD_FUNDING = "CARD_FUNDING"
AWAITING, SENT, CONFIRMED, UNKNOWN = "AWAITING_CONFIRMATION", "PENDING_GATEWAY", "GATEWAY_CONFIRMED", "RECONCILIATION_REQUIRED"


class GatewayTimeout(Exception):
    """No answer arrived. The charge may or may not have happened."""


class CardGateway(Protocol):
    def charge(self, key: str, card_token: str, amount_agorot: int) -> dict: ...

    def find(self, key: str) -> dict | None: ...


class SimulatedGateway:
    """Stands for an external processor: it commits its own record and repeats the first answer for a known key.

    `script` holds the next outcomes: CONFIRM, DECLINE, LOSE_REPLY (charged, but no answer) or LOSE_REQUEST (never charged).
    """

    def __init__(self, db: Database, script: list[str] | None = None):
        self.db = db
        self.script = script if script is not None else []

    def charge(self, key: str, card_token: str, amount_agorot: int) -> dict:
        step = self.script.pop(0) if self.script else "CONFIRM"

        if step == "LOSE_REQUEST":
            raise GatewayTimeout(key)

        outcome = "DECLINED" if step == "DECLINE" else "CONFIRMED"

        with self.db.transaction() as conn:
            conn.execute("""INSERT INTO simulated_gateway_charges (gateway_idempotency_key, card_token, amount_agorot, outcome, gateway_reference, charged_at)
                            VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""", (key, card_token, amount_agorot, outcome, f"GW-{uuid4().hex[:16]}", clock.now(conn)))

        if step == "LOSE_REPLY":
            raise GatewayTimeout(key)

        return self.find(key)

    def find(self, key: str) -> dict | None:
        rows = self.db.fetch("SELECT outcome, gateway_reference, amount_agorot FROM simulated_gateway_charges WHERE gateway_idempotency_key = %s", (key,))

        return rows[0] if rows else None


def free_credit(card: dict) -> int:
    return card["credit_limit_agorot"] - card["used_credit_agorot"] - card["held_credit_agorot"]


def locked_card(conn: psycopg.Connection, card_id: str, customer_id: str) -> dict:
    card = conn.execute("SELECT * FROM cards WHERE card_id = %s FOR UPDATE", (card_id,)).fetchone()

    if card is None or card["customer_id"] != customer_id or card["status"] != "ACTIVE":
        raise Forbidden("הכרטיס אינו זמין ללקוח הזה")

    return card


def hold_credit(conn: psycopg.Connection, card: dict, operation: dict) -> None:
    """Reserve the credit before the external call and remember the one key this charge will always use."""
    amount = operation["amount_agorot"]

    if amount > free_credit(card):
        raise InsufficientFunds(f"המסגרת הפנויה בכרטיס היא {format_ils(free_credit(card))}", maximum_agorot=free_credit(card))

    conn.execute("UPDATE cards SET held_credit_agorot = held_credit_agorot + %s, row_version = row_version + 1 WHERE card_id = %s", (amount, card["card_id"]))
    conn.execute("""INSERT INTO card_charges (operation_id, card_id, credit_state, gateway_idempotency_key) VALUES (%s, %s, 'HELD', %s)
                    ON CONFLICT (operation_id) DO UPDATE SET card_id = EXCLUDED.card_id, credit_state = 'HELD'""",
                 (operation["operation_id"], card["card_id"], f"GWK-{operation['operation_id']}"))


def settle_credit(conn: psycopg.Connection, operation: dict, used: bool) -> None:
    """Turn the held credit into used or free credit exactly once."""
    charge = conn.execute("UPDATE card_charges SET credit_state = %s WHERE operation_id = %s AND credit_state = 'HELD' RETURNING card_id",
                          ("USED" if used else "RELEASED", operation["operation_id"])).fetchone()

    if charge is not None:
        conn.execute("""UPDATE cards SET held_credit_agorot = held_credit_agorot - %s, used_credit_agorot = used_credit_agorot + %s, row_version = row_version + 1
                        WHERE card_id = %s""", (operation["amount_agorot"], operation["amount_agorot"] if used else 0, charge["card_id"]))


def call_gateway(gateway: CardGateway, charge: dict, amount_agorot: int) -> dict | None:
    """The answer, or None when it is unknown. Called outside any database transaction."""
    try:
        answer = gateway.charge(charge["gateway_idempotency_key"], charge["card_token"], amount_agorot)
    except GatewayTimeout:
        answer = None

    return answer


def load_charge(conn: psycopg.Connection, operation_id: str) -> dict | None:
    return conn.execute("SELECT h.*, c.card_token FROM card_charges h JOIN cards c USING (card_id) WHERE operation_id = %s", (operation_id,)).fetchone()


def store_answer(conn: psycopg.Connection, operation_id: str, answer: dict, at: datetime) -> None:
    conn.execute("""UPDATE card_charges SET gateway_status = %s, gateway_reference = %s, gateway_confirmed_at = %s WHERE operation_id = %s""",
                 (answer["outcome"], answer["gateway_reference"], at if answer["outcome"] == "CONFIRMED" else None, operation_id))


class CardFundingService:
    def __init__(self, db: Database, gateway: CardGateway):
        self.db = db
        self.gateway = gateway

    def prepare(self, principal: Principal, card_id: str, amount_agorot: int, idempotency_key: str) -> dict:
        principal.require(CUSTOMER)
        require_positive_agorot(amount_agorot)

        with self.db.transaction() as conn:
            key, request = operations.scoped_key(principal, CARD_FUNDING, idempotency_key), operations.fingerprint(card_id, amount_agorot)
            operation = operations.find_by_key(conn, key, request)

            if operation is None:
                locked_card(conn, card_id, principal.customer_id)
                at = clock.now(conn)
                operation = operations.create(conn, principal, at, operation_type=CARD_FUNDING, customer_id=principal.customer_id, amount_agorot=amount_agorot,
                                              expires_at=at + operations.CONFIRMATION_LIFETIME, idempotency_key=key, request_fingerprint=request)
                conn.execute("INSERT INTO card_charges (operation_id, card_id, gateway_idempotency_key) VALUES (%s, %s, %s)",
                             (operation["operation_id"], card_id, f"GWK-{operation['operation_id']}"))

            return self.view(conn, operation)

    def confirm(self, principal: Principal, operation_id: str, expected_row_version: int, approved_amount_agorot: int) -> dict:
        """Owner approval and reservations, then the external charge, then the wallet credit."""
        send = False

        with self.db.transaction() as conn:
            at, operation = self._open(conn, principal, operation_id)

            if operation["status"] == AWAITING:
                operations.require_version(operation, expected_row_version)
                operation = self._reserve(conn, principal, operation, approved_amount_agorot, at)
                send = True
            elif not operations.has_approval(conn, operation, "OWNER") and operation["status"] != "EXPIRED":
                operations.require_state(operation, AWAITING)

            charge = load_charge(conn, operation_id)

        if send:
            self._record(principal, operation_id, call_gateway(self.gateway, charge, operation["amount_agorot"]))

        return self._complete(principal, operation_id)

    @staticmethod
    def _reserve(conn: psycopg.Connection, principal: Principal, operation: dict, approved_amount: int, at: datetime) -> dict:
        if approved_amount != operation["amount_agorot"]:
            raise StaleVersion("הסכום שאושר שונה מסכום הטעינה", amount_agorot=operation["amount_agorot"])

        policy.check_capacity(conn, operation["customer_id"], operation["amount_agorot"], at, operation["operation_id"])
        card = locked_card(conn, load_charge(conn, operation["operation_id"])["card_id"], operation["customer_id"])
        hold_credit(conn, card, operation)
        operations.record_approval(conn, principal, at, ("OPERATION", operation["operation_id"], operation["operation_version"]), "OWNER",
                                   {"amount_agorot": operation["amount_agorot"], "card_id": card["card_id"], "fee_agorot": 0})

        return operations.transition(conn, principal, at, operation, SENT)

    def _record(self, principal: Principal, operation_id: str, answer: dict | None) -> None:
        """Store what the gateway said. This commits before the ledger posting, so a crash between them can be resumed."""
        with self.db.transaction() as conn:
            operation = operations.lock(conn, operation_id, CARD_FUNDING)
            at = clock.now(conn)

            if operation["status"] in (SENT, UNKNOWN):
                if answer is None:
                    if operation["status"] == SENT:
                        operations.transition(conn, principal, at, operation, UNKNOWN, "GATEWAY_OUTCOME_UNKNOWN")
                else:
                    store_answer(conn, operation_id, answer, at)
                    declined = answer["outcome"] == "DECLINED"

                    if declined:
                        settle_credit(conn, operation, used=False)

                    operations.transition(conn, principal, at, operation, "DECLINED" if declined else CONFIRMED, "CARD_DECLINED" if declined else None)

    def _complete(self, principal: Principal, operation_id: str) -> dict:
        """Credit the wallet once for a confirmed charge. Repeating this after a crash is safe."""
        with self.db.transaction() as conn:
            operation = operations.lock(conn, operation_id, CARD_FUNDING)

            if operation["status"] == CONFIRMED:
                amount = operation["amount_agorot"]
                settle_credit(conn, operation, used=True)
                operation = operations.mark_posted(conn, principal, clock.now(conn), operation, [
                    (ledger.SYS_CARD_FUNDING, "CARD_FUNDING_DEBIT", -amount), (ledger.wallet_of(operation["customer_id"]), "CARD_FUNDING_CREDIT", amount)])

            return self.view(conn, operation)

    def reconcile(self, principal: Principal, operation_id: str) -> dict:
        """Look the charge up by its original key. Only a charge the gateway never received is sent, again under that key."""
        principal.require(CUSTOMER, ADMIN)

        with self.db.transaction() as conn:
            operation = operations.authorize_view(conn, principal, operation_id)
            charge = load_charge(conn, operation_id)
            unresolved = operation["operation_type"] == CARD_FUNDING and operation["status"] in (SENT, UNKNOWN)

        if unresolved:
            key = charge["gateway_idempotency_key"]
            answer = self.gateway.find(key) or call_gateway(self.gateway, charge, operation["amount_agorot"])
            self._record(principal, operation_id, answer)

        return self._complete(principal, operation_id)

    @staticmethod
    def _open(conn: psycopg.Connection, principal: Principal, operation_id: str) -> tuple[datetime, dict]:
        principal.require(CUSTOMER)
        operation = operations.lock(conn, operation_id, CARD_FUNDING)

        if operation["customer_id"] != principal.customer_id:
            raise Forbidden("אין הרשאה לפעולה הזאת")

        at = clock.now(conn)

        return at, operations.expire_if_due(conn, operation, at)

    @staticmethod
    def view(conn: psycopg.Connection, operation: dict) -> dict:
        charge = load_charge(conn, operation["operation_id"])
        card = conn.execute("SELECT * FROM cards WHERE card_id = %s", (charge["card_id"],)).fetchone()

        return operations.describe(operation, card_id=card["card_id"], card_free_credit_agorot=free_credit(card), fee_agorot=0, gateway_status=charge["gateway_status"],
                                   receipt=charge["gateway_reference"])
