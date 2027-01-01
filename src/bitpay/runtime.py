"""Assembles the application from the environment. The command line, the server and the notebook all start here."""
from __future__ import annotations

import json
import os
import threading
import time

import uvicorn

from . import graph
from .agents import language
from .agents.team import Team
from .app import App
from .auth import TokenService
from .config import SECRETS_DIR, database_url, load_env, setting
from .db import Database
from .fraud import FeatureBuilder, ModelRiskEngine
from .identity import set_random_password
from .rag import Library
from .server import build

HOST = "127.0.0.1"
CREDENTIALS_FILE = SECRETS_DIR / "credentials.json"
START_TIMEOUT_SECONDS = 20


def create_app(db: Database | None = None) -> App:
    """LAKE_ENABLED=true connects the semantic layer. Without it the features use operational history, and reports say they are unavailable."""
    load_env()
    database = db or Database(database_url())
    metrics = None

    if os.environ.get("LAKE_ENABLED", "false").lower() == "true":
        from .semantic import CubeMetrics

        metrics = CubeMetrics(database)

    app = App(database, ModelRiskEngine(FeatureBuilder(metrics)), graph.connect(database), Library())

    if metrics is not None:
        app.metrics = metrics

    return app


def mcp_url() -> str:
    return f"http://{HOST}:{setting('MCP_PORT', '48100')}"


def create_server(app: App, resource: str | None = None):
    tokens = TokenService(app.db, setting("JWT_SECRET"), resource or mcp_url())

    return build(app, Team(app, language.connect()), tokens)


def reset_passwords(db: Database) -> dict[str, str]:
    """New random passwords for every user, written only to the git-ignored secrets folder."""
    with db.transaction() as conn:
        users = [row["user_id"] for row in conn.execute("SELECT user_id FROM app_users WHERE active ORDER BY user_id").fetchall()]
        passwords = {user: set_random_password(conn, user) for user in users}

    CREDENTIALS_FILE.parent.mkdir(exist_ok=True)
    CREDENTIALS_FILE.write_text(json.dumps(passwords, indent=1), encoding="utf-8")

    return passwords


class BackgroundServer:
    """The same server in a thread, for the notebook and the tests."""

    def __init__(self, app: App, port: int):
        self.url = f"http://{HOST}:{port}"
        starlette = create_server(app, self.url).streamable_http_app(stateless_http=True, json_response=True, host=HOST)
        self._server = uvicorn.Server(uvicorn.Config(starlette, host=HOST, port=port, log_level="warning"))
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def __enter__(self) -> BackgroundServer:
        self._thread.start()
        deadline = time.monotonic() + START_TIMEOUT_SECONDS

        while not self._server.started:
            if time.monotonic() > deadline or not self._thread.is_alive():
                raise RuntimeError("the MCP server did not start")

            time.sleep(0.05)

        return self

    def __exit__(self, *_: object) -> None:
        self._server.should_exit = True
        self._thread.join(START_TIMEOUT_SECONDS)
