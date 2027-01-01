"""A real MCP server on a free port, shared by the server and screen tests."""
from __future__ import annotations

import os
import socket

import pytest
from conftest import Bank

from bitpay import graph
from bitpay.identity import set_random_password
from bitpay.rag import Library
from bitpay.runtime import BackgroundServer

os.environ.setdefault("JWT_SECRET", "test-only-secret-that-is-long-enough-000")
LIBRARY = Library()
USERS = ("C001", "C002", "C003", "R002", "R004", "FRAUD1", "ADMIN1")


@pytest.fixture
def served(db, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    bank = Bank(db, graph=graph.LocalGraph(db), terms=LIBRARY)

    with db.transaction() as conn:
        bank.passwords = {user: set_random_password(conn, user) for user in USERS}

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    with BackgroundServer(bank.app, port) as server:
        bank.url = server.url
        yield bank
