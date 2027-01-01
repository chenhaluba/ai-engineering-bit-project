"""Who is calling. A principal is built from the server's login context and the users table, never from tool arguments."""
from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass, field
from uuid import uuid4

import psycopg

from .errors import Forbidden, NotFound

CUSTOMER, REP, FRAUD_REVIEWER, ADMIN = "CUSTOMER", "REP", "FRAUD_REVIEWER", "ADMIN"
SCRYPT = {"n": 2**14, "r": 8, "p": 1}


@dataclass(frozen=True)
class Principal:
    user_id: str
    role: str
    customer_id: str | None = None
    representative_id: str | None = None
    branch_id: str | None = None
    correlation_id: str = field(default_factory=lambda: f"COR-{uuid4().hex}")

    def require(self, *roles: str) -> None:
        if self.role not in roles:
            raise Forbidden("הפעולה אינה מותרת לתפקיד הזה", role=self.role)


def load_principal(conn: psycopg.Connection, user_id: str, correlation_id: str | None = None) -> Principal:
    """Read the role fresh on every call, so a disabled user loses access at once."""
    row = conn.execute("SELECT user_id, role, customer_id, representative_id, branch_id FROM app_users WHERE user_id = %s AND active",
                       (user_id,)).fetchone()

    if row is None:
        raise Forbidden("המשתמש אינו מוכר")

    return Principal(**row, **({"correlation_id": correlation_id} if correlation_id else {}))


def authorize_customer(conn: psycopg.Connection, principal: Principal, customer_id: str | None) -> dict:
    """The customer row, if this caller may see it: the customer, a representative of the same branch, or the manager."""
    wanted = customer_id or principal.customer_id
    row = conn.execute("SELECT * FROM customers WHERE customer_id = %s", (wanted,)).fetchone()
    allowed = row is not None and (
        principal.role == ADMIN
        or (principal.role == CUSTOMER and principal.customer_id == wanted)
        or (principal.role == REP and principal.branch_id == row["branch_id"]))

    if not allowed:  # the same answer for "missing" and "not yours", so ids cannot be probed
        raise Forbidden("אין הרשאה ללקוח הזה")

    return row


def hash_password(password: str, salt_hex: str) -> str:
    return hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt_hex), **SCRYPT).hex()


def set_random_password(conn: psycopg.Connection, user_id: str) -> str:
    """Store only a salted hash; the password is returned once to the caller."""
    password, salt = secrets.token_urlsafe(9), secrets.token_hex(16)
    changed = conn.execute("UPDATE app_users SET password_salt = %s, password_hash = %s WHERE user_id = %s",
                           (salt, hash_password(password, salt), user_id)).rowcount

    if changed != 1:
        raise NotFound("המשתמש אינו קיים")

    return password


def verify_password(conn: psycopg.Connection, user_id: str, password: str) -> bool:
    row = conn.execute("SELECT password_salt, password_hash FROM app_users WHERE user_id = %s AND active", (user_id,)).fetchone()
    known = row is not None and row["password_hash"] is not None
    digest = hash_password(password, row["password_salt"] if known else "00" * 16)  # same work for unknown users

    return known and hmac.compare_digest(digest, row["password_hash"])
