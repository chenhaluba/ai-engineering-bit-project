"""Shared life cycle of every money operation: creation, versioned transitions, holds and the uniform answer."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime, timedelta
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from . import journal, ledger
from .errors import AwaitingHuman, Forbidden, IdempotencyConflict, InvalidInput, StaleVersion, WrongState
from .identity import ADMIN, CUSTOMER, FRAUD_REVIEWER, REP, Principal

BIT_P2P = "BIT_P2P"
LEGACY = "LEGACY_SERVICE_LAB"
CONFIRMATION_LIFETIME = timedelta(minutes=30)
HOLD_LIFETIME = timedelta(hours=24)

FINAL_STATES = frozenset({"POSTED", "REJECTED", "CANCELLED", "EXPIRED", "BLOCKED", "DECLINED"})
#: A charge that left for the gateway may not expire: its outcome must be found first.
EXPIRING_STATES = ("AWAITING_CONFIRMATION", "PENDING_RECIPIENT", "REVIEW_REQUIRED")

NEXT_ACTION = {
    "AWAITING_CONFIRMATION": "OWNER_CONFIRMATION", "PENDING_RECIPIENT": "RECIPIENT_APPROVAL", "REVIEW_REQUIRED": "FRAUD_REVIEW",
    "PENDING_GATEWAY": "GATEWAY_RESULT", "GATEWAY_CONFIRMED": "COMPLETE_POSTING", "RECONCILIATION_REQUIRED": "RECONCILE_GATEWAY",
}
NO_ACTION = "NONE"


def scoped_key(principal: Principal, kind: str, idempotency_key: str) -> str:
    """Keys are scoped to the caller, so one user cannot collide with (or read) another user's operation."""
    if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key.strip()) <= 120:
        raise InvalidInput("נדרש מפתח ייחודי לבקשה")

    return f"{principal.user_id}:{kind}:{idempotency_key.strip()}"


def fingerprint(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()


def find_by_key(conn: psycopg.Connection, key: str, request_fingerprint: str) -> dict | None:
    """Serialise callers of one key, then return the operation it already created."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
    row = conn.execute("SELECT * FROM operations WHERE idempotency_key = %s", (key,)).fetchone()

    if row is not None and row["request_fingerprint"] != request_fingerprint:
        raise IdempotencyConflict("אותו מפתח שימש לבקשה אחרת", operation_id=row["operation_id"])

    return row


def create(conn: psycopg.Connection, principal: Principal, at: datetime, **columns: object) -> dict:
    """Insert an operation and its first audit row. The first event follows the first decision: an unconfirmed draft concerns only its owner."""
    fields = {"operation_id": f"OP-{uuid4().hex}", "pricing_profile": BIT_P2P, "status": "AWAITING_CONFIRMATION", "created_at": at,
              "updated_at": at, "correlation_id": principal.correlation_id, "request_fingerprint": "", **columns}
    names = ", ".join(fields)
    places = ", ".join(f"%({name})s" for name in fields)
    row = conn.execute(f"INSERT INTO operations ({names}) VALUES ({places}) RETURNING *", fields).fetchone()
    journal.audit(conn, principal, at, "CREATE", ("OPERATION", row["operation_id"]), operation_type=row["operation_type"],
                  amount_agorot=row["amount_agorot"], status=row["status"])

    return row


def lock(conn: psycopg.Connection, operation_id: str, operation_type: str) -> dict:
    """Wallets first (sorted), then the operation. Returns the row as it is after the locks are held."""
    parties = conn.execute("SELECT customer_id, counterparty_customer_id FROM operations WHERE operation_id = %s AND operation_type = %s",
                           (operation_id, operation_type)).fetchone()

    if parties is None:
        raise Forbidden("אין הרשאה לפעולה הזאת")

    ledger.lock_wallets(conn, parties["customer_id"], parties["counterparty_customer_id"])

    return conn.execute("SELECT * FROM operations WHERE operation_id = %s FOR UPDATE", (operation_id,)).fetchone()


def transition(conn: psycopg.Connection, principal: Principal, at: datetime, operation: dict, status: str,
               reason: str | None = None) -> dict:
    """Move to a new status exactly once; a final state never changes again."""
    if operation["status"] in FINAL_STATES:
        raise WrongState("הפעולה כבר הסתיימה", status=operation["status"])

    row = conn.execute("""UPDATE operations SET status = %s, status_reason = %s, row_version = row_version + 1, updated_at = %s
                          WHERE operation_id = %s AND row_version = %s RETURNING *""",
                       (status, reason, at, operation["operation_id"], operation["row_version"])).fetchone()

    if row is None:
        raise StaleVersion("הפעולה השתנתה בינתיים")

    if status in FINAL_STATES:
        _release_hold(conn, operation["operation_id"], at, status)
        closed = conn.execute("""UPDATE fraud_reviews SET review_status = 'CLOSED_UNRESOLVED', resolved_at = %s, row_version = row_version + 1
                                 WHERE operation_id = %s AND review_status = 'OPEN' RETURNING *""", (at, operation["operation_id"])).fetchall()

        for review in closed:
            journal.publish_entity(conn, principal, at, ("FRAUD_REVIEW", review["review_id"], review["row_version"]), {**review, "customer_id": row["customer_id"]})

    journal.audit(conn, principal, at, status, ("OPERATION", row["operation_id"]), reason=reason, row_version=row["row_version"])
    journal.publish_operation(conn, row["operation_id"], principal, at)

    return row


def mark_posted(conn: psycopg.Connection, principal: Principal, at: datetime, operation: dict, lines: Sequence[ledger.Line]) -> dict:
    """Ledger lines, hold consumption, status, audit and event in the caller's single transaction."""
    if operation["status"] in FINAL_STATES:
        raise WrongState("הפעולה כבר הסתיימה", status=operation["status"])

    conn.execute("UPDATE wallet_holds SET status = 'CONSUMED', closed_at = %s WHERE operation_id = %s AND status = 'ACTIVE'",
                 (at, operation["operation_id"]))
    ledger_transaction_id = ledger.post(conn, operation["operation_id"], list(lines), at)
    row = conn.execute("""UPDATE operations SET status = 'POSTED', status_reason = NULL, posted_at = %s, updated_at = %s,
                            ledger_transaction_id = %s, row_version = row_version + 1
                          WHERE operation_id = %s AND row_version = %s RETURNING *""",
                       (at, at, ledger_transaction_id, operation["operation_id"], operation["row_version"])).fetchone()

    if row is None:
        raise StaleVersion("הפעולה השתנתה בינתיים")

    journal.audit(conn, principal, at, "POSTED", ("OPERATION", row["operation_id"]), ledger_transaction_id=ledger_transaction_id)
    journal.publish_operation(conn, row["operation_id"], principal, at)

    return row


def place_hold(conn: psycopg.Connection, operation: dict, at: datetime) -> datetime:
    """Reserve the amount once. The expiry set here is never extended by a later review."""
    expires_at = at + HOLD_LIFETIME
    conn.execute("""INSERT INTO wallet_holds (hold_id, operation_id, wallet_id, held_amount_agorot, status, held_at, expires_at)
                    VALUES (%s, %s, %s, %s, 'ACTIVE', %s, %s)""",
                 (f"HOLD-{operation['operation_id']}", operation["operation_id"], ledger.wallet_of(operation["customer_id"]),
                  operation["amount_agorot"], at, expires_at))
    conn.execute("UPDATE operations SET expires_at = %s WHERE operation_id = %s", (expires_at, operation["operation_id"]))

    return expires_at


def _release_hold(conn: psycopg.Connection, operation_id: str, at: datetime, reason: str) -> None:
    conn.execute("""UPDATE wallet_holds SET status = 'RELEASED', closed_at = %s, release_reason = %s
                    WHERE operation_id = %s AND status = 'ACTIVE'""", (at, reason, operation_id))


def expire_if_due(conn: psycopg.Connection, operation: dict, at: datetime) -> dict:
    due = operation["status"] in EXPIRING_STATES and operation["expires_at"] is not None and operation["expires_at"] <= at

    return transition(conn, journal.SYSTEM, at, operation, "EXPIRED", "EXPIRED") if due else operation


def require_version(operation: dict, expected_row_version: int) -> None:
    if operation["row_version"] != expected_row_version:
        raise StaleVersion("הגרסה שאושרה אינה הגרסה הנוכחית", current_row_version=operation["row_version"])


def require_state(operation: dict, *statuses: str) -> None:
    if operation["status"] not in statuses:
        error = AwaitingHuman if operation["status"] == "REVIEW_REQUIRED" else WrongState
        raise error("המצב הנוכחי אינו מאפשר את הפעולה", status=operation["status"], next_action=NEXT_ACTION.get(operation["status"], NO_ACTION))


def record_approval(conn: psycopg.Connection, principal: Principal, at: datetime, subject: tuple[str, str, int], kind: str,
                    shown_terms: dict, decision: str = "APPROVED", reason: str | None = None) -> str:
    """Identity, subject version, the terms that were shown, and the time. The actor is always the authenticated caller."""
    approval_id = f"APR-{uuid4().hex}"
    conn.execute("""INSERT INTO approvals (approval_id, subject_type, subject_id, subject_version, approval_kind, actor_user_id, decision, reason,
                      shown_terms, decided_at, correlation_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                 (approval_id, *subject, kind, principal.user_id, decision, reason, Jsonb(journal.jsonable(shown_terms)), at, principal.correlation_id))

    return approval_id


def has_approval(conn: psycopg.Connection, operation: dict, kind: str) -> bool:
    row = conn.execute("""SELECT 1 FROM approvals WHERE subject_type = 'OPERATION' AND subject_id = %s AND approval_kind = %s AND decision = 'APPROVED'
                            AND subject_version = %s""", (operation["operation_id"], kind, operation["operation_version"])).fetchone()

    return row is not None


def authorize_view(conn: psycopg.Connection, principal: Principal, operation_id: str) -> dict:
    """A party to the operation, a representative of a party's branch, a reviewer with a case, or the manager."""
    row = conn.execute("""SELECT o.*, c.branch_id AS owner_branch, p.branch_id AS counterparty_branch,
                            EXISTS (SELECT 1 FROM fraud_reviews r WHERE r.operation_id = o.operation_id) AS has_review
                          FROM operations o JOIN customers c ON c.customer_id = o.customer_id
                          LEFT JOIN customers p ON p.customer_id = o.counterparty_customer_id WHERE o.operation_id = %s""", (operation_id,)).fetchone()
    visible_to_recipient = row is not None and row["status"] != "AWAITING_CONFIRMATION"
    allowed = row is not None and (
        principal.role == ADMIN
        or (principal.role == CUSTOMER and (principal.customer_id == row["customer_id"]
                                            or (principal.customer_id == row["counterparty_customer_id"] and visible_to_recipient)))
        or (principal.role == REP and (principal.branch_id == row["owner_branch"] or (principal.branch_id == row["counterparty_branch"] and visible_to_recipient)))
        or (principal.role == FRAUD_REVIEWER and row["has_review"]))

    if not allowed:
        raise Forbidden("אין הרשאה לפעולה הזאת")

    return row


def describe(operation: dict, **extra: object) -> dict:
    """The uniform tool answer: identity, state, version, who acts next and until when."""
    finished = operation["status"] in FINAL_STATES

    return journal.jsonable({
        "operation_id": operation["operation_id"], "operation_type": operation["operation_type"], "status": operation["status"],
        "row_version": operation["row_version"], "next_action": NO_ACTION if finished else NEXT_ACTION[operation["status"]],
        "expires_at": None if finished else operation["expires_at"], "correlation_id": operation["correlation_id"],
        "amount_agorot": operation["amount_agorot"], "currency": operation["currency"], "customer_id": operation["customer_id"],
        "counterparty_customer_id": operation["counterparty_customer_id"], "status_reason": operation["status_reason"],
        "ledger_transaction_id": operation["ledger_transaction_id"], "posted_at": operation["posted_at"],
        "money_moved": operation["status"] == "POSTED", **extra})
