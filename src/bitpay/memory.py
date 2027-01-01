"""What one user was last busy with, kept in the database so it survives a restart or another device. Never a source of amounts or states."""
from __future__ import annotations

from datetime import datetime

from psycopg.types.json import Jsonb

from .db import Database
from .identity import Principal

MAX_TURNS = 6
MAX_TEXT = 400
REFERENCES = ("last_operation_id", "last_transfer_id", "last_offer_id")


class ConversationMemory:
    def __init__(self, db: Database):
        self.db = db

    def recall(self, principal: Principal) -> dict:
        rows = self.db.fetch("SELECT last_operation_id, last_transfer_id, last_offer_id, recent_turns FROM conversation_memory WHERE user_id = %s", (principal.user_id,))

        return rows[0] if rows else {**dict.fromkeys(REFERENCES), "recent_turns": []}

    def remember_result(self, principal: Principal, answer: dict) -> None:
        """Keep only the ids. The state itself is read again from the operational tables when it is needed."""
        subject, kind = answer.get("operation_id"), answer.get("operation_type")

        if subject and kind:
            names = ["last_offer_id"] if kind == "OFFER" else ["last_operation_id", *(["last_transfer_id"] if kind == "TRANSFER" else [])]
            self._save(principal, dict.fromkeys(names, subject))

    def remember_turn(self, principal: Principal, question: str, answer: str) -> None:
        turns = [*self.recall(principal)["recent_turns"], {"question": question[:MAX_TEXT], "answer": answer[:MAX_TEXT]}]
        self._save(principal, {"recent_turns": Jsonb(turns[-MAX_TURNS:])})

    def _save(self, principal: Principal, changes: dict) -> None:
        names = list(changes)

        with self.db.transaction() as conn:
            at: datetime = conn.execute("SELECT instant FROM exercise_clock").fetchone()["instant"]
            conn.execute(f"""INSERT INTO conversation_memory (user_id, updated_at, {', '.join(names)}) VALUES (%s, %s, {', '.join(['%s'] * len(names))})
                             ON CONFLICT (user_id) DO UPDATE SET updated_at = excluded.updated_at, {', '.join(f'{name} = excluded.{name}' for name in names)}""",
                         (principal.user_id, at, *changes.values()))
