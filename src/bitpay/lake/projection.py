"""The rules of flink/pipeline.sql, written in Python.

It is NOT the lake. It lets the event contract, duplicates, late versions and the rebuild be tested without containers,
and it gives the recovery check an independent expectation to compare the real lake with.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from ..journal import OPERATIONS_TOPIC, SCHEMA_VERSION

TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")
OPERATION_TYPES = frozenset({"WALLET_OPENING", "TRANSFER", "WITHDRAWAL", "CARD_FUNDING", "DEPOSIT_OPEN", "DEPOSIT_REDEMPTION", "FEE_COLLECTION", "SERVICE_CHARGE"})
REQUIRED = ("event_id", "event_type", "event_category", "schema_version", "occurred_at", "recorded_at", "correlation_id")
OPERATION_REQUIRED = ("operation_id", "operation_type", "status", "sender_id", "pricing_profile")
MAX_LEDGER_LINES = 4


@dataclass(frozen=True)
class Message:
    topic: str
    key: str
    payload: bytes


@dataclass
class Projection:
    """The same tables as flink/tables.sql."""
    events: dict[str, bytes] = field(default_factory=dict)
    operations: dict[str, dict] = field(default_factory=dict)
    ledger_lines: dict[tuple[str, int], dict] = field(default_factory=dict)
    entities: dict[tuple[str, str], dict] = field(default_factory=dict)
    rejected: list[tuple[str | None, str]] = field(default_factory=list)

    def receive(self, messages: Iterable[Message]) -> Projection:
        for message in messages:
            event = _parse(message.payload)
            reason = rejection(message, event)
            event_id = event.get("event_id") if event else None

            if reason is None and self.events.get(event_id, message.payload) != message.payload:
                reason = "conflicting_duplicate_event_id"

            if reason is not None:
                self.rejected.append((event_id, reason))
            elif event_id not in self.events:
                self.events[event_id] = message.payload
                self._store(message.topic, event)

        return self

    def _store(self, topic: str, event: dict) -> None:
        if topic == OPERATIONS_TOPIC:
            _keep_newest(self.operations, event["operation_id"], event, "operation_version")

            for line in event["payload"]["ledger_entries"]:
                self.ledger_lines[(event["ledger_transaction_id"], line["line_no"])] = {**line, "operation_id": event["operation_id"]}
        else:
            _keep_newest(self.entities, (event["entity_type"], event["entity_id"]), event, "entity_version")


def _keep_newest(table: dict, key: object, event: dict, version: str) -> None:
    """Order does not matter: an old version that arrives late loses, exactly like MAX over the version in Flink."""
    current = table.get(key)

    if current is None or event[version] > current[version]:
        table[key] = event


def _parse(payload: bytes) -> dict | None:
    try:
        event = json.loads(payload)
    except (ValueError, UnicodeDecodeError):
        event = None

    return event if isinstance(event, dict) else None


def rejection(message: Message, event: dict | None) -> str | None:
    if event is None:
        reason = "invalid_json"
    elif any(event.get(name) is None for name in REQUIRED):
        reason = "missing_field"
    elif event["schema_version"] != SCHEMA_VERSION:
        reason = "unsupported_schema_version"
    elif not all(TIMESTAMP.match(str(event[name])) for name in ("occurred_at", "recorded_at")):
        reason = "bad_timestamp"
    elif message.topic == OPERATIONS_TOPIC:
        reason = _operation_rejection(message, event)
    else:
        reason = _entity_rejection(message, event)

    return reason


def _operation_rejection(message: Message, event: dict) -> str | None:
    amount = (event.get("amounts_agorot") or {}).get("principal")
    checks = (("missing_field", any(event.get(name) is None for name in OPERATION_REQUIRED)),
              ("unknown_operation_type", event.get("operation_type") not in OPERATION_TYPES),
              ("bad_version", not _is_positive(event.get("operation_version"))),
              ("bad_amount", not _is_positive(amount) or event.get("currency") != "ILS"),
              ("posting_without_ledger", (event.get("status") == "POSTED") != (event.get("ledger_transaction_id") is not None)),
              ("too_many_ledger_lines", len((event.get("payload") or {}).get("ledger_entries") or []) > MAX_LEDGER_LINES),
              ("bad_message_key", message.key != event.get("operation_id")))

    return next((reason for reason, failed in checks if failed), None)


def _entity_rejection(message: Message, event: dict) -> str | None:
    checks = (("missing_field", event.get("entity_type") is None or event.get("entity_id") is None),
              ("bad_version", not _is_positive(event.get("entity_version"))),
              ("bad_message_key", message.key != f"{event.get('entity_type')}:{event.get('entity_id')}"))

    return next((reason for reason, failed in checks if failed), None)


def _is_positive(number: object) -> bool:
    return isinstance(number, int) and not isinstance(number, bool) and number > 0


