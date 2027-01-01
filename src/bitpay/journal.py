"""Audit rows and outbox events. Both are written in the caller's transaction, so they exist exactly when the change does."""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from .identity import Principal

SCHEMA_VERSION = "1"
OPERATIONS_TOPIC = "payment-operations"
ENTITIES_TOPIC = "business-entities"
SYSTEM = Principal("SYSTEM", "ADMIN", correlation_id="COR-SYSTEM")


def utc_text(instant: datetime | None) -> str | None:
    return None if instant is None else instant.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def jsonable(content: object) -> object:
    """Dates to UTC text and decimals to exact text; money is already an int."""
    if isinstance(content, dict):
        converted: object = {str(name): jsonable(part) for name, part in content.items()}
    elif isinstance(content, (list, tuple)):
        converted = [jsonable(part) for part in content]
    elif isinstance(content, datetime):
        converted = utc_text(content)
    elif content is None or isinstance(content, (str, int, float, bool)):
        converted = content
    else:
        converted = str(content)

    return converted


def audit(conn: psycopg.Connection, principal: Principal, at: datetime, action: str, subject: tuple[str, str], **details: object) -> None:
    conn.execute("""INSERT INTO audit_log (occurred_at, actor_user_id, actor_role, action, subject_type, subject_id, details, correlation_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                 (at, principal.user_id, principal.role, action, *subject, Jsonb(jsonable(details)), principal.correlation_id))


def _publish(conn: psycopg.Connection, topic: str, key: str, event: dict) -> str:
    conn.execute("INSERT INTO outbox (event_id, topic, message_key, event) VALUES (%s, %s, %s, %s)",
                 (event["event_id"], topic, key, Jsonb(jsonable(event))))

    return event["event_id"]


def publish_operation(conn: psycopg.Connection, operation_id: str, principal: Principal, at: datetime) -> str:
    """The full state of an operation at its current row version, including its ledger lines once posted."""
    row = conn.execute("SELECT * FROM operations WHERE operation_id = %s", (operation_id,)).fetchone()
    lines = conn.execute("""SELECT line_no, account_id, entry_kind, amount_agorot FROM ledger_entries
                            WHERE ledger_transaction_id = %s ORDER BY line_no""", (row["ledger_transaction_id"],)).fetchall()
    hold = conn.execute("SELECT held_amount_agorot FROM wallet_holds WHERE operation_id = %s AND status = 'ACTIVE'", (operation_id,)).fetchone()
    posted = row["status"] == "POSTED"
    event = {
        "event_id": f"EVT-{operation_id}-{row['row_version']}", "event_type": f"{row['operation_type']}_{row['status']}",
        "event_category": "CASH_MOVEMENT" if posted else "STATUS_CHANGE", "schema_version": SCHEMA_VERSION,
        "operation_id": operation_id, "operation_type": row["operation_type"], "operation_version": row["row_version"],
        "ledger_transaction_id": row["ledger_transaction_id"], "pricing_profile": row["pricing_profile"], "occurred_at": at,
        "recorded_at": datetime.now(timezone.utc), "currency": row["currency"], "status": row["status"],
        "amounts_agorot": {"principal": row["amount_agorot"], "fee": 0, "interest": sum(-line["amount_agorot"] for line in lines if line["entry_kind"] == "INTEREST_FUNDING"),
                           "held": hold["held_amount_agorot"] if hold else 0},
        "sender_id": row["customer_id"], "recipient_id": row["counterparty_customer_id"],
        "account_refs": [line["account_id"] for line in lines], "correlation_id": principal.correlation_id,
        "payload": {"ledger_entries": lines, "created_at": row["created_at"], "posted_at": row["posted_at"], "expires_at": row["expires_at"],
                    "status_reason": row["status_reason"]},
    }

    return _publish(conn, OPERATIONS_TOPIC, operation_id, event)


def publish_entity(conn: psycopg.Connection, principal: Principal, at: datetime, entity: tuple[str, str, int], content: dict) -> str:
    """A business record (offer, assessment, accrual, interaction...) at one version. Accruals are obligations, not cash."""
    entity_type, entity_id, version = entity
    event = {
        "event_id": f"EVT-{entity_type}-{entity_id}-{version}-{uuid4().hex[:8]}", "event_type": f"{entity_type}_CHANGED",
        "event_category": "NONCASH_OBLIGATION" if entity_type in ("FEE_ACCRUAL", "FEE_INVOICE") else "BUSINESS_RECORD",
        "schema_version": SCHEMA_VERSION, "entity_type": entity_type, "entity_id": entity_id, "entity_version": version,
        "ledger_transaction_id": None, "occurred_at": at, "recorded_at": datetime.now(timezone.utc),
        "correlation_id": principal.correlation_id, "payload": content,
    }

    return _publish(conn, ENTITIES_TOPIC, f"{entity_type}:{entity_id}", event)
