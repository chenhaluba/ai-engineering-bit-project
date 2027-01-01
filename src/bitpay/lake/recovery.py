"""Extension: analytics recovery. The outbox keeps every event, so a lost or damaged lake is rebuilt from it and compared with the ledger.

`rebuild` works with any target. StackLake is the real one (Kafka, Flink, Iceberg, Doris, Cube). LocalLake applies the same
rules in memory, so the method is tested without containers; it is a stand-in and is always reported as one.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from ..db import Database
from . import relay
from .projection import Message, Projection
from .reconcile import differences, event_totals, ledger_totals


class Lake(Protocol):
    name: str

    def producer(self) -> relay.Producer: ...

    def empty(self) -> None: ...

    def wait_until_stored(self) -> None: ...

    def totals(self) -> dict[str, int]: ...


def rebuild(db: Database, lake: Lake, order: str = "oldest_first") -> dict:
    """Empty the lake, publish everything again, and compare. The ledger is read and never changed.

    `newest_first` sends every old version after the new one, which proves that a late event cannot overwrite a newer state."""
    before = ledger_totals(db)
    lake.empty()
    requested = relay.request_replay(db)
    published = relay.Relay(db, lake.producer(), order).drain()

    return {"order": order, "events_requested": requested, **_compared(db, lake, before, published)}


def catch_up(db: Database, lake: Lake, repeat: bool = False) -> dict:
    """Publish what waits, or everything once more without emptying the lake, and compare."""
    before = ledger_totals(db)

    if repeat:
        relay.request_replay(db)

    return _compared(db, lake, before, relay.Relay(db, lake.producer()).drain())


def _compared(db: Database, lake: Lake, before: dict[str, int], published: int) -> dict:
    lake.wait_until_stored()
    found, after = lake.totals(), ledger_totals(db)

    if before != after:
        raise RuntimeError("the bank changed during the comparison; stop the server and repeat")

    differing = differences(after, found)

    return {"lake": lake.name, "events_published": published, "ledger": after, "found": found, "differences": differing, "reconciled": not differing}


class LocalLake:
    """The reference projection behind the same interface as Kafka and the lake."""
    name = "local reference projection, not Flink or Iceberg"

    def __init__(self) -> None:
        self.projection = Projection()

    def producer(self) -> relay.Producer:
        return self

    def produce(self, topic: str, value: bytes, key: bytes, on_delivery: Callable) -> None:
        self.projection.receive([Message(topic, key.decode("utf-8"), value)])
        on_delivery(None, None)

    def flush(self, timeout: float) -> int:
        return 0

    def empty(self) -> None:
        self.projection = Projection()

    def wait_until_stored(self) -> None:
        """Everything is applied as it is produced."""

    def totals(self) -> dict[str, int]:
        return event_totals(self.projection)

    def read_operation(self, operation_id: str) -> dict | None:
        event = self.projection.operations.get(operation_id)

        return None if event is None else {**event, "principal_agorot": event["amounts_agorot"]["principal"]}


class StackLake:
    """The containers. Totals come from the semantic layer, so the comparison covers the whole path."""
    name = "Kafka, Flink, Iceberg, Doris and Cube"
    CUBE_TOTALS = {"PaymentsTray": ("posted_transfers", "posted_transfer_agorot", "withdrawal_agorot", "card_funding_agorot", "operations"),
                   "BalanceTray": ("booked", "deposits"), "FeeTray": ("accrued_fee", "collected_fee")}
    NAMES = {"booked": "booked_agorot", "deposits": "locked_deposit_agorot", "accrued_fee": "accrued_fee_agorot", "collected_fee": "collected_fee_agorot"}

    def __init__(self, db: Database):
        from ..semantic import CubeMetrics

        self.cube = CubeMetrics(db).client

    def producer(self) -> relay.Producer:
        from ..config import setting

        return relay.kafka_producer(setting("KAFKA_PORT"))

    def empty(self) -> None:
        from . import stack

        stack.empty_lake()

    def wait_until_stored(self) -> None:
        from . import stack

        stack.wait_until_stored()

    def totals(self) -> dict[str, int]:
        from .clients import LAKE, doris

        found = {"ledger_lines": int(doris(f"SELECT COUNT(*) AS total FROM {LAKE}.ledger_entries")[0]["total"])}

        for tray, measures in self.CUBE_TOTALS.items():
            row = self.cube.load({"measures": [f"{tray}.{measure}" for measure in measures]}, {"role": "admin"})[0]
            found.update({self.NAMES.get(measure, measure): int(float(row[measure] or 0)) for measure in measures})

        return found

    def read_operation(self, operation_id: str) -> dict | None:
        """The Iceberg row, read through Doris."""
        from .clients import LAKE, doris

        rows = doris(f"SELECT operation_id, status, pricing_profile, principal_agorot FROM {LAKE}.operation_current WHERE operation_id = %s", (operation_id,))

        return rows[0] if rows else None

    def read_tray(self, operation_id: str) -> dict | None:
        rows = self.cube.load({"dimensions": [f"PaymentsTray.{name}" for name in ("operation_id", "status", "pricing_profile", "principal_agorot")],
                               "filters": [{"member": "PaymentsTray.operation_id", "operator": "equals", "values": [operation_id]}]}, {"role": "admin"})

        return rows[0] if rows else None
