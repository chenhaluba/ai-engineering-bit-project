"""Command line: `uv run bitpay <command>`. `uv run bitpay --help` lists the commands."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Callable

from .config import init_env, setting

os.environ.setdefault("GRADIO_ANALYTICS_ENABLED", "False")  # no usage reports to outside services
Command = Callable[[argparse.Namespace], None]
RELAY_PAUSE_SECONDS = 2


def _print(content: object) -> None:
    print(json.dumps(content, ensure_ascii=False, indent=2, default=str))


def init(_: argparse.Namespace) -> None:
    """Create .env with random local passwords. An existing .env stays as it is."""
    print("created .env" if init_env() else ".env exists and was not changed")


def setup(_: argparse.Namespace) -> None:
    """Create the tables, load the course data once, and write new login passwords to .secrets/credentials.json."""
    from . import seed
    from .config import database_url, load_env
    from .db import Database
    from .runtime import CREDENTIALS_FILE, reset_passwords

    load_env()
    database = Database(database_url())
    created, loaded = database.create_schema(), seed.load(database)
    reset_passwords(database)
    database.close()
    print(f"schema {'created' if created else 'already exists'}; data {'loaded' if loaded else 'already loaded'}; passwords are in {CREDENTIALS_FILE}")


def serve(_: argparse.Namespace) -> None:
    """Run the MCP server. Stop with Ctrl+C."""
    import uvicorn

    from .runtime import HOST, create_app, create_server

    app = create_app()
    uvicorn.run(create_server(app).streamable_http_app(stateless_http=True, json_response=True, host=HOST), host=HOST, port=int(setting("MCP_PORT", "48100")))


def ui(_: argparse.Namespace) -> None:
    """Run the Hebrew screens. The MCP server must be running."""
    from .config import load_env
    from .runtime import mcp_url
    from .ui.application import launch

    load_env()
    port = int(setting("UI_PORT", "48101"))
    print(f"http://127.0.0.1:{port}")
    launch(mcp_url(), port)


def demo(options: argparse.Namespace) -> None:
    """Everything that needs no Docker, in one process: a local PostgreSQL, the server and the screens."""
    from .config import load_env
    from .devdb import LocalPostgres

    init_env()
    load_env()
    cluster = LocalPostgres("demo")
    cluster.start()
    os.environ.update(DATABASE_URL=cluster.create_database("bitpay"), GRAPH_BACKEND="local", LAKE_ENABLED="false")

    try:
        _run_demo(options)
    finally:
        cluster.stop()


def _run_demo(options: argparse.Namespace) -> None:
    from .runtime import BackgroundServer, create_app
    from .ui.application import launch

    setup(options)
    ui_port = int(setting("UI_PORT", "48101"))

    with BackgroundServer(create_app(), int(setting("MCP_PORT", "48100"))) as server:
        launch(server.url, ui_port, block=False)
        print(f"screens: http://127.0.0.1:{ui_port}   stop with Ctrl+C", flush=True)

        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            print("stopping")


def train_fraud(_: argparse.Namespace) -> None:
    """Train, choose on VALIDATION, and measure on TEST. Writes the model and its card."""
    from .fraud_training import train

    card = train()
    _print({name: card[name] for name in ("model_version", "algorithm", "comparison_on_test")})


def evaluate_rag(_: argparse.Namespace) -> None:
    """Rebuild the document index, freeze thresholds on the development questions, and measure the evaluation questions."""
    from .rag import Library
    from .rag_evaluation import evaluate, freeze

    Library().build_index()
    _print({"settings": freeze(), "summary": {method: {name: count for name, count in counts.items() if name != "rows"} for method, counts in evaluate()["methods"].items()}})


def evaluate_critique(_: argparse.Namespace) -> None:
    """Measure what the audit agent adds: prepared drafts always, and the real model when a key exists."""
    from .agents.evaluation import run

    _print(run())


def evidence(_: argparse.Namespace) -> None:
    """Run all tests, write the table of the 32 families, and redraw the evaluation charts."""
    from .charts import draw
    from .evidence import run

    _print({**run(), "charts": [file.name for file in draw()]})


def download_models(_: argparse.Namespace) -> None:
    """Download the pinned embedding model into models/ and check its hashes."""
    from .embeddings import download

    download()


def _database():
    from .config import database_url, load_env
    from .db import Database

    load_env()

    return Database(database_url())


def lake_up(_: argparse.Namespace) -> None:
    """Start the containers and prepare the lake, Doris, Cube and Superset. Needs Docker and about 13 GB of memory."""
    from .config import load_env
    from .lake import stack

    load_env()
    stack.start()
    stack.bootstrap()


def relay(_: argparse.Namespace) -> None:
    """Send new events to Kafka until stopped with Ctrl+C."""
    from .lake.relay import Relay, kafka_producer

    database = _database()
    sender = Relay(database, kafka_producer(setting("KAFKA_PORT")))

    try:
        while True:
            sent = sender.drain()

            if sent:
                print(f"sent {sent} events", flush=True)

            time.sleep(RELAY_PAUSE_SECONDS)
    except KeyboardInterrupt:
        print("stopping")
    finally:
        database.close()


def lake_check(_: argparse.Namespace) -> None:
    """Publish, repeat and restart against the running containers, trace six operations, and compare totals with the ledger."""
    from .lake.acceptance import run

    _print(run(_database()))


def lake_recover(_: argparse.Namespace) -> None:
    """Delete the lake, rebuild it from the outbox with the newest events first, and compare with the ledger."""
    from .lake.recovery import StackLake, rebuild

    database = _database()
    _print(rebuild(database, StackLake(database), "newest_first"))


def dashboards(_: argparse.Namespace) -> None:
    """Create or update the Superset dashboards and export them without secrets."""
    from .config import load_env
    from .lake.dashboards import Superset, build, export

    load_env()
    api = Superset()
    _print({"exported": export(api, build(api))})


COMMANDS: dict[str, Command] = {"init": init, "setup": setup, "serve": serve, "ui": ui, "demo": demo, "train-fraud": train_fraud, "evaluate-rag": evaluate_rag,
                                "evaluate-critique": evaluate_critique, "download-models": download_models, "evidence": evidence,
                                "lake-up": lake_up, "relay": relay, "lake-check": lake_check, "lake-recover": lake_recover, "dashboards": dashboards}


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="bitpay")
    commands = parser.add_subparsers(dest="command", required=True)

    for name, command in COMMANDS.items():
        commands.add_parser(name, help=(command.__doc__ or "").split(". ")[0].rstrip("."))

    options = parser.parse_args()
    COMMANDS[options.command](options)
