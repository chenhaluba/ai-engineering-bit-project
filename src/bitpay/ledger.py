"""The immutable ledger and the balances derived from it. There is no stored balance that could drift."""
from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import psycopg

from .errors import Forbidden

SYS_FUNDING = "SYS-FUNDING"
SYS_SERVICE_FEES = "SYS-SERVICE-FEES"
SYS_WITHDRAWAL = "SYS-WITHDRAWAL-EXTERNAL"
SYS_CARD_FUNDING = "SYS-CARD-FUNDING"
SYS_CARD_CLEARING = "SYS-CARD-CLEARING"
SYS_FEE_REVENUE = "SYS-P2P-FEE-REVENUE"
SYS_INTEREST = "SYS-DEPOSIT-INTEREST"
SYSTEM_ACCOUNTS = (SYS_FUNDING, SYS_SERVICE_FEES, SYS_WITHDRAWAL, SYS_CARD_FUNDING, SYS_CARD_CLEARING, SYS_FEE_REVENUE, SYS_INTEREST)

Line = tuple[str, str, int]  # account id, entry kind, signed agorot


def wallet_of(customer_id: str) -> str:
    return f"W-{customer_id}"


def deposit_account_of(customer_id: str) -> str:
    return f"DEP-{customer_id}"


def lock_wallets(conn: psycopg.Connection, *customer_ids: str | None) -> None:
    """Every money or limit change takes these locks first and always in the same order, so two operations cannot deadlock."""
    wanted = sorted({customer for customer in customer_ids if customer})
    locked = conn.execute("SELECT wallet_id FROM wallets WHERE customer_id = ANY(%s) ORDER BY customer_id FOR UPDATE", (wanted,)).fetchall()

    if len(locked) != len(wanted):
        raise Forbidden("הארנק אינו קיים")


def post(conn: psycopg.Connection, operation_id: str, lines: list[Line], at: datetime) -> str:
    """Write one balanced transaction. The database refuses an unbalanced one at commit."""
    ledger_transaction_id = f"LTX-{uuid4().hex}"
    conn.execute("INSERT INTO ledger_transactions (ledger_transaction_id, operation_id, occurred_at) VALUES (%s, %s, %s)",
                 (ledger_transaction_id, operation_id, at))
    rows = [(ledger_transaction_id, number, account, kind, amount) for number, (account, kind, amount) in enumerate(lines, 1)]

    with conn.cursor() as cursor:
        cursor.executemany("""INSERT INTO ledger_entries (ledger_transaction_id, line_no, account_id, entry_kind, amount_agorot)
                              VALUES (%s, %s, %s, %s, %s)""", rows)

    return ledger_transaction_id


def account_balance(conn: psycopg.Connection, account_id: str) -> int:
    row = conn.execute("SELECT coalesce(sum(amount_agorot), 0)::bigint AS balance FROM ledger_entries WHERE account_id = %s", (account_id,)).fetchone()

    return row["balance"]


def held(conn: psycopg.Connection, customer_id: str, at: datetime, excluding_operation: str | None = None) -> int:
    """Live holds. A hold past its expiry no longer reserves money, even before the sweep has marked it."""
    row = conn.execute("""SELECT coalesce(sum(held_amount_agorot), 0)::bigint AS held FROM wallet_holds
                          WHERE wallet_id = %s AND status = 'ACTIVE' AND expires_at > %s AND operation_id IS DISTINCT FROM %s""",
                       (wallet_of(customer_id), at, excluding_operation)).fetchone()

    return row["held"]


def available(conn: psycopg.Connection, customer_id: str, at: datetime, excluding_operation: str | None = None) -> int:
    return account_balance(conn, wallet_of(customer_id)) - held(conn, customer_id, at, excluding_operation)
