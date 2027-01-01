"""What only the manager may do: a new synthetic customer with an opening balance, and an overview of the system."""
from __future__ import annotations

import psycopg

from . import clock, journal, ledger, operations, policy
from .db import Database
from .errors import InvalidInput
from .identity import ADMIN, Principal, set_random_password
from .money import require_positive_agorot


class AdministrationService:
    def __init__(self, db: Database):
        self.db = db

    def create_test_customer(self, principal: Principal, customer_name: str, branch_id: str, opening_agorot: int, idempotency_key: str) -> dict:
        """A synthetic customer, wallet and login. The opening balance is one balanced posting, like the supplied ones."""
        principal.require(ADMIN)
        require_positive_agorot(opening_agorot)

        if not customer_name.strip():
            raise InvalidInput("נדרש שם בדיוני")

        key = operations.scoped_key(principal, "OPENING", idempotency_key)

        with self.db.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('create-customer', 0))")
            operation = operations.find_by_key(conn, key, operations.fingerprint(customer_name, branch_id, opening_agorot))
            password = None

            if operation is None:
                customer_id = self._insert_customer(conn, customer_name.strip(), branch_id)
                password = set_random_password(conn, customer_id)
                operation = self._fund(conn, principal, customer_id, opening_agorot, (key, operations.fingerprint(customer_name, branch_id, opening_agorot)))

        return operations.describe(operation, initial_password=password)  # shown once; only its hash is stored

    @staticmethod
    def _insert_customer(conn: psycopg.Connection, name: str, branch_id: str) -> str:
        representative = conn.execute("SELECT representative_id FROM representatives WHERE branch_id = %s AND active ORDER BY representative_id LIMIT 1", (branch_id,)).fetchone()

        if representative is None:
            raise InvalidInput("הסניף אינו מוכר", branch_id=branch_id)

        at = clock.now(conn)
        number = conn.execute("SELECT max(substr(customer_id, 2)::int) + 1 AS next FROM customers").fetchone()["next"]
        customer_id = f"C{number:03d}"
        conn.execute("""INSERT INTO customers (customer_id, customer_name, branch_id, assigned_representative_id, account_status, marketing_consent, marketing_consent_recorded_at)
                        VALUES (%s, %s, %s, %s, 'ACTIVE', false, %s)""", (customer_id, name, branch_id, representative["representative_id"], at))
        conn.execute("INSERT INTO app_users (user_id, role, customer_id, branch_id) VALUES (%s, 'CUSTOMER', %s, %s)", (customer_id, customer_id, branch_id))
        conn.execute("INSERT INTO wallets VALUES (%s, %s, %s)", (ledger.wallet_of(customer_id), customer_id, at))
        conn.execute("INSERT INTO accounts VALUES (%s, 'WALLET', %s), (%s, 'DEPOSIT', %s)",
                     (ledger.wallet_of(customer_id), customer_id, ledger.deposit_account_of(customer_id), customer_id))

        return customer_id

    @staticmethod
    def _fund(conn: psycopg.Connection, principal: Principal, customer_id: str, amount: int, idempotency: tuple[str, str]) -> dict:
        at = clock.now(conn)
        policy.check_capacity(conn, customer_id, amount, at)
        operation = operations.create(conn, principal, at, operation_type="WALLET_OPENING", customer_id=customer_id, amount_agorot=amount, idempotency_key=idempotency[0],
                                      request_fingerprint=idempotency[1])
        customer = conn.execute("SELECT * FROM customers WHERE customer_id = %s", (customer_id,)).fetchone()
        journal.publish_entity(conn, principal, at, ("CUSTOMER", customer_id, 1), customer)

        return operations.mark_posted(conn, principal, at, operation, [(ledger.SYS_FUNDING, "OPENING_DEBIT", -amount), (ledger.wallet_of(customer_id), "OPENING_CREDIT", amount)])

    def overview(self, principal: Principal) -> dict:
        principal.require(ADMIN)

        with self.db.transaction() as conn:
            states = conn.execute("""SELECT operation_type, status, count(*)::int AS operations, sum(amount_agorot)::bigint AS amount_agorot FROM operations
                                     WHERE pricing_profile = 'BIT_P2P' GROUP BY 1, 2 ORDER BY 1, 2""").fetchall()
            users = conn.execute("SELECT user_id, role, branch_id, active FROM app_users ORDER BY role, user_id").fetchall()
            waiting = conn.execute("SELECT count(*)::int AS events, min(created_at) AS oldest FROM outbox WHERE published_at IS NULL").fetchone()
            difference = conn.execute("SELECT coalesce(sum(amount_agorot), 0)::bigint AS total FROM ledger_entries").fetchone()["total"]
            at = clock.now(conn)

        return journal.jsonable({"status": "OK", "now": at, "operations": states, "users": users, "events_not_published": waiting["events"], "oldest_waiting_event": waiting["oldest"],
                                 "ledger_difference_agorot": difference})
