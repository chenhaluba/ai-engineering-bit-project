"""Sends outbox events to Kafka. Delivery is at least once: a crash between sending and marking repeats the same event id."""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Protocol

import psycopg

from ..db import Database

BATCH_SIZE = 500
FLUSH_SECONDS = 30
RELAY_LOCK = "outbox-relay"
ORDERS = {"oldest_first": "outbox_id", "newest_first": "outbox_id DESC"}  # the second one exists to prove that late events are harmless


class Producer(Protocol):
    """The part of a Kafka producer that the relay needs."""

    def produce(self, topic: str, value: bytes, key: bytes, on_delivery: Callable) -> None: ...

    def flush(self, timeout: float) -> int: ...


def message(event: dict) -> bytes:
    """The same event always gives the same bytes, so a repeat can be told apart from a conflicting event."""
    return json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def kafka_producer(port: str) -> Producer:
    from confluent_kafka import Producer as KafkaProducer

    return KafkaProducer({"bootstrap.servers": f"127.0.0.1:{port}", "enable.idempotence": True, "acks": "all"})


class Relay:
    def __init__(self, db: Database, producer: Producer, order: str = "oldest_first"):
        self.db = db
        self.producer = producer
        self.order_by = ORDERS[order]

    def drain(self) -> int:
        """Publish until nothing waits. Returns the number of confirmed events."""
        total = 0

        while sent := self._publish_batch():
            total += sent

        return total

    def _publish_batch(self) -> int:
        with self.db.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (RELAY_LOCK,))
            waiting = conn.execute(f"""SELECT outbox_id, topic, message_key, event FROM outbox WHERE published_at IS NULL
                                       ORDER BY {self.order_by} LIMIT %s""", (BATCH_SIZE,)).fetchall()
            confirmed = self._send(waiting)
            _mark(conn, confirmed)

        if waiting and not confirmed:
            raise ConnectionError("Kafka confirmed none of the waiting events; they stay in the outbox")

        return len(confirmed)

    def _send(self, waiting: list[dict]) -> list[int]:
        confirmed: list[int] = []

        for event in waiting:
            self.producer.produce(event["topic"], message(event["event"]), event["message_key"].encode("utf-8"), self._on_delivery(confirmed, event["outbox_id"]))

        self.producer.flush(FLUSH_SECONDS)

        return confirmed

    @staticmethod
    def _on_delivery(confirmed: list[int], outbox_id: int) -> Callable:
        def remember(error: object, _: object) -> None:
            if error is None:
                confirmed.append(outbox_id)

        return remember


def _mark(conn: psycopg.Connection, confirmed: list[int]) -> None:
    conn.execute("UPDATE outbox SET published_at = clock_timestamp(), publish_count = publish_count + 1 WHERE outbox_id = ANY(%s)", (confirmed,))


def request_replay(db: Database) -> int:
    """Mark every event as not yet published. The outbox keeps all events, so it can rebuild the lake."""
    return len(db.fetch("UPDATE outbox SET published_at = NULL RETURNING outbox_id"))
