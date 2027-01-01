"""Follows one operation of each money type through every stage, and compares totals. Used with the local projection and with the real lake."""
from __future__ import annotations

from collections.abc import Callable

from ..db import Database

FIELDS = ("operation_id", "status", "pricing_profile", "principal_agorot")
Reader = Callable[[str], dict | None]


def ledger_reader(db: Database) -> Reader:
    def read(operation_id: str) -> dict | None:
        """The principal as the ledger has it: the debits that are principal, without an interest leg."""
        rows = db.fetch("""SELECT o.operation_id, o.status, o.pricing_profile, (SELECT sum(-e.amount_agorot)::bigint FROM ledger_entries e
                             WHERE e.ledger_transaction_id = o.ledger_transaction_id AND e.amount_agorot < 0 AND e.entry_kind <> 'INTEREST_FUNDING') AS principal_agorot
                           FROM operations o WHERE o.operation_id = %s""", (operation_id,))

        return shaped(rows[0] if rows else None)

    return read


def event_reader(db: Database) -> Reader:
    def read(operation_id: str) -> dict | None:
        rows = db.fetch("SELECT event FROM outbox WHERE topic = 'payment-operations' AND message_key = %s ORDER BY outbox_id DESC LIMIT 1", (operation_id,))

        return _same_shape({**rows[0]["event"], "principal_agorot": rows[0]["event"]["amounts_agorot"]["principal"]}) if rows else None

    return read


def trace(operation_ids: dict[str, str], stages: dict[str, Reader]) -> list[dict]:
    """One row per operation: what each stage says, and whether all of them agree. A stage without the operation says PENDING."""
    rows = []

    for operation_type, operation_id in operation_ids.items():
        seen = {stage: read(operation_id) or "PENDING" for stage, read in stages.items()}
        first = next(iter(seen.values()))
        rows.append({"operation_type": operation_type, "operation_id": operation_id, "stages": seen, "agree": first != "PENDING" and all(answer == first for answer in seen.values())})

    return rows


def _same_shape(row: dict) -> dict:
    return {name: int(row[name]) if name == "principal_agorot" else row[name] for name in FIELDS}


def shaped(row: dict | None) -> dict | None:
    return None if row is None else _same_shape(row)
