"""Each test gets its own copy of one seeded database on a real local PostgreSQL. No Docker, no network."""
from __future__ import annotations

import os
from datetime import datetime, timedelta
from uuid import uuid4

import psycopg
import pytest

from bitpay import clock, seed
from bitpay.app import App
from bitpay.cards import SimulatedGateway
from bitpay.db import Database
from bitpay.devdb import LocalPostgres
from bitpay.risk import RiskVerdict

ILS = 100


class ScriptedRisk:
    """A stand-in for the model that returns prepared answers, used only to test the states around it."""

    def __init__(self, *decisions: str):
        self.decisions = list(decisions)

    def evaluate(self, conn, operation, at) -> RiskVerdict:
        decision = self.decisions.pop(0) if self.decisions else "ALLOW"

        return RiskVerdict(decision, ["SCRIPTED"], 0.5, "scripted-test-double", "fraud-features-2", {})


class QuietGraph:
    """Knows the customer's products and reports no restriction. For tests whose subject is not the graph."""

    def __init__(self, db: Database):
        self.db = db

    def ask(self, query_id, customer_id, at):
        rows = self.db.fetch("""SELECT assignment_id AS "assignmentId", product_id AS "productId", plan_id AS "planId" FROM customer_products
                                WHERE customer_id = %s AND effective_from <= %s AND (effective_to IS NULL OR effective_to > %s)""", (customer_id, at, at))

        return rows if query_id == "active_products" else []


class TrustingTerms:
    def verify_service(self, product, plan, at):
        return ["TEST-SOURCE"]

    def verify_deposit(self, product, at):
        return ["TEST-SOURCE"]


CLUSTER = LocalPostgres("tests")
SERVER_VARIABLE = "BITPAY_TEST_SERVER"
TEMPLATE = "tests_template"


def pytest_configure(config):
    """The main process starts one cluster; xdist workers inherit its address and use a database each."""
    if not hasattr(config, "workerinput"):
        CLUSTER.start(disposable=True)
        os.environ[SERVER_VARIABLE] = CLUSTER.url("")
        _seed_template()


def _run(statement):
    with psycopg.connect(os.environ[SERVER_VARIABLE] + "postgres", autocommit=True) as conn:
        conn.execute(statement)


def _seed_template():
    """Load the course data once. Every worker starts from a file copy of it, which takes a fraction of the time."""
    _run(f"DROP DATABASE IF EXISTS {TEMPLATE}")
    _run(f"CREATE DATABASE {TEMPLATE}")
    database = Database(os.environ[SERVER_VARIABLE] + TEMPLATE)
    database.reset()
    seed.load(database)
    Snapshot(database).take()
    database.close()


def pytest_unconfigure(config):
    if not hasattr(config, "workerinput"):
        CLUSTER.stop()


class Snapshot:
    """A copy of every seeded table inside the same database. Restoring it is much faster than copying a database."""

    def __init__(self, db: Database):
        self.db = db
        self.tables = [row["tablename"] for row in db.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")]

    def take(self) -> None:
        with self.db.transaction() as conn:
            conn.execute("DROP SCHEMA IF EXISTS snapshot CASCADE; CREATE SCHEMA snapshot")

            for table in self.tables:
                conn.execute(f"CREATE TABLE snapshot.{table} AS TABLE public.{table}")

    def restore(self) -> None:
        with self.db.transaction() as conn:
            conn.execute("SET LOCAL session_replication_role = replica")
            conn.execute("; ".join(f"DELETE FROM public.{table}" for table in self.tables))  # many small files make TRUNCATE slow on Windows

            for table in self.tables:
                conn.execute(f"INSERT INTO public.{table} OVERRIDING SYSTEM VALUE TABLE snapshot.{table}")


@pytest.fixture(scope="session")
def snapshot():
    name = f"tests_{os.environ.get('PYTEST_XDIST_WORKER', 'main')}"
    _run(f"DROP DATABASE IF EXISTS {name}")
    _run(f"CREATE DATABASE {name} TEMPLATE {TEMPLATE}")
    database = Database(os.environ[SERVER_VARIABLE] + name)
    yield Snapshot(database)
    database.close()


@pytest.fixture
def db(snapshot):
    snapshot.restore()

    return snapshot.db


class Bank:
    """Short names for the steps that tests repeat."""

    def __init__(self, db: Database, risk=None, graph=None, terms=None):
        self.db = db
        self.risk = risk or ScriptedRisk()
        self.gateway = SimulatedGateway(db)
        self.app = App(db, self.risk, graph or QuietGraph(db), terms or TrustingTerms(), self.gateway)

    def user(self, user_id: str):
        return self.app.principal(user_id)

    def available(self, customer: str) -> int:
        return self.app.queries.balance(self.user(customer))["available_agorot"]

    def booked(self, customer: str) -> int:
        return self.app.queries.balance(self.user(customer))["booked_agorot"]

    def draft(self, sender: str, recipient: str, amount: int, key: str | None = None) -> dict:
        return self.app.transfers.prepare(self.user(sender), recipient, amount, key or uuid4().hex)

    def send(self, sender: str, recipient: str, amount: int) -> dict:
        """A transfer confirmed by the sender and waiting for the recipient (or a reviewer)."""
        draft = self.draft(sender, recipient, amount)

        return self.app.transfers.confirm(self.user(sender), draft["operation_id"], draft["row_version"], amount)

    def approve(self, recipient: str, operation_id: str) -> dict:
        offered = self.as_seen(recipient, operation_id)

        return self.app.transfers.approve_incoming(self.user(recipient), operation_id, offered["fee_quote_version"], offered["amount_agorot"])

    def as_seen(self, user_id: str, operation_id: str) -> dict:
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM operations WHERE operation_id = %s", (operation_id,)).fetchone()

            return self.app.transfers.view(conn, self.user(user_id), row)

    def transfer(self, sender: str, recipient: str, amount: int) -> dict:
        return self.approve(recipient, self.send(sender, recipient, amount)["operation_id"])

    def now(self) -> datetime:
        with self.db.transaction() as conn:
            return clock.now(conn)

    def move_clock(self, target: datetime | timedelta) -> None:
        """Time alone, without the scheduled jobs."""
        with self.db.transaction() as conn:
            clock.advance(conn, target if isinstance(target, datetime) else clock.now(conn) + target)

    def received_this_year(self, customer: str, amount: int) -> None:
        """Start a fee or limit scenario from a given annual counter."""
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO activity_counters VALUES (%s, 'RECEIVE_YEAR', %s, %s)", (customer, str(clock.israel_year(clock.now(conn))), amount))

    def past_first_window(self, *customers: str) -> None:
        """A small completed transfer, then a day's wait, so later transfers meet only the regular limits."""
        for customer in customers:
            self.transfer(customer, "C004" if customer != "C004" else "C002", 100)

        self.move_clock(timedelta(hours=24))

    def count(self, table: str) -> int:
        return self.db.fetch(f"SELECT count(*) AS total FROM {table}")[0]["total"]


@pytest.fixture
def bank(db):
    return Bank(db)
