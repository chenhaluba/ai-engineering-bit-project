"""PostgreSQL access. One `transaction()` block is one atomic business step."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

SCHEMA_DIR = Path(__file__).parent / "sql"
LOCK_TIMEOUT = "15s"


class Database:
    def __init__(self, url: str, max_connections: int = 12):
        self.url = url
        self._pool = ConnectionPool(url, min_size=1, max_size=max_connections, open=True, timeout=20,
                                    kwargs={"row_factory": dict_row, "options": f"-c lock_timeout={LOCK_TIMEOUT} -c timezone=UTC"})

    @contextmanager
    def transaction(self) -> Iterator[psycopg.Connection]:
        with self._pool.connection() as conn, conn.transaction():
            yield conn

    def fetch(self, sql: str, parameters: tuple | dict = ()) -> list[dict]:
        with self.transaction() as conn:
            return conn.execute(sql, parameters).fetchall()

    def create_schema(self) -> bool:
        """Apply the schema once. An existing schema is left as it is."""
        with self.transaction() as conn:
            missing = conn.execute("SELECT to_regclass('public.operations') IS NULL AS missing").fetchone()["missing"]

            if missing:
                for script in sorted(SCHEMA_DIR.glob("*.sql")):
                    conn.execute(script.read_text(encoding="utf-8"))

        return missing

    def reset(self) -> None:
        """Drop every table of this application's schema. Used only by an explicit reset and by tests."""
        with self.transaction() as conn:
            conn.execute("DROP SCHEMA IF EXISTS kg CASCADE; DROP SCHEMA public CASCADE; CREATE SCHEMA public")

        self.create_schema()

    def close(self) -> None:
        self._pool.close()
