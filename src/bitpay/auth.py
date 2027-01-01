"""Login and bearer tokens. A token names a user and nothing else: the role is read from the database on every call."""
from __future__ import annotations

import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

import jwt
from mcp.server.auth.provider import AccessToken

from .db import Database
from .errors import Forbidden
from .identity import verify_password

ALGORITHM = "HS256"
TOKEN_LIFETIME = timedelta(hours=8)
MAX_FAILURES, FAILURE_WINDOW_SECONDS = 5, 60
SCOPE = "bitpay"
MINIMUM_SECRET_LENGTH = 32


class TokenService:
    """Signs tokens for this server only, and verifies them for the MCP library."""

    def __init__(self, db: Database, secret: str, resource: str):
        if len(secret) < MINIMUM_SECRET_LENGTH:
            raise ValueError("the token secret is too short")

        self.db = db
        self.resource = resource
        self._secret = secret
        self._failures: dict[str, deque[float]] = defaultdict(deque)

    def login(self, user_id: str, password: str) -> str:
        """A few wrong passwords for one user stop further attempts for a minute."""
        recent = self._failures[user_id]

        while recent and recent[0] < time.monotonic() - FAILURE_WINDOW_SECONDS:
            recent.popleft()

        if len(recent) >= MAX_FAILURES:
            raise Forbidden("יותר מדי ניסיונות; נסו שוב בעוד דקה")

        with self.db.transaction() as conn:
            correct = verify_password(conn, user_id, password)

        if not correct:
            recent.append(time.monotonic())

            raise Forbidden("שם המשתמש או הסיסמה שגויים")

        recent.clear()

        return self.issue(user_id)

    def issue(self, user_id: str) -> str:
        issued = datetime.now(timezone.utc)

        return jwt.encode({"sub": user_id, "aud": self.resource, "iat": issued, "exp": issued + TOKEN_LIFETIME}, self._secret, ALGORITHM)

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            claims = jwt.decode(token, self._secret, [ALGORITHM], audience=self.resource, options={"require": ["sub", "exp", "aud"]})
            verified = AccessToken(token=token, client_id="bitpay-ui", scopes=[SCOPE], expires_at=claims["exp"], resource=self.resource, subject=claims["sub"])
        except jwt.InvalidTokenError:
            verified = None

        return verified
