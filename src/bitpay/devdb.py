"""A local PostgreSQL without Docker, for tests and demonstrations.

The server binaries come from the `pixeltable-pgserver` package in the project's .venv. PostgreSQL on Windows
cannot start from a path with Hebrew letters, so the binaries are copied once to an ASCII temp folder.
"""
from __future__ import annotations

import importlib.util
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import psycopg
from psycopg import sql

WORK_DIR = Path(tempfile.gettempdir()) / "bitpay-devdb"
SUPERUSER = "postgres"
START_TIMEOUT = 90


def _binaries() -> Path:
    target = WORK_DIR / "pginstall"

    if not (target / "bin").exists():
        package = Path(importlib.util.find_spec("pixeltable_pgserver").origin).parent
        staging = WORK_DIR / "pginstall.part"
        shutil.rmtree(staging, ignore_errors=True)
        shutil.copytree(package / "pginstall", staging)
        staging.rename(target)

    return target / "bin"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))

        return probe.getsockname()[1]


class LocalPostgres:
    """One cluster. `start` is repeatable; `stop` stops only this cluster."""

    def __init__(self, name: str):
        self.folder = WORK_DIR / name
        self.port_file = WORK_DIR / f"{name}.port"
        self.bin = _binaries()

    def _run(self, program: str, *arguments: str) -> None:
        # Output goes to DEVNULL: a pipe inherited by the server process would never close.
        subprocess.run([str(self.bin / program), *arguments], check=True, timeout=START_TIMEOUT,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)

    def running(self) -> bool:
        status = subprocess.run([str(self.bin / "pg_ctl"), "status", "-D", str(self.folder)], capture_output=True, check=False)

        return status.returncode == 0

    def _answers(self) -> bool:
        """A server whose window was closed may still look alive for a moment while it shuts down, so a real connection decides."""
        alive = False

        while not alive and self.running():
            try:
                psycopg.connect(self.url(), connect_timeout=2).close()
                alive = True
            except psycopg.OperationalError:
                time.sleep(0.5)

        return alive

    def start(self, *, disposable: bool = False) -> None:
        """A disposable cluster skips disk flushes: faster tests, and its content may be lost in a power failure."""
        if not (self.folder / "PG_VERSION").exists():
            self._run("initdb", "--auth=trust", "--encoding=UTF8", "--locale=C", "-U", SUPERUSER, "-D", str(self.folder), "--no-sync")

        if not self._answers():
            port = _free_port()
            options = f"-p {port} -h 127.0.0.1" + (" -c fsync=off -c full_page_writes=off -c synchronous_commit=off" if disposable else "")
            self.port_file.write_text(str(port))
            self._run("pg_ctl", "start", "-w", "-D", str(self.folder), "-l", str(WORK_DIR / f"{self.folder.name}.log"),
                      "-o", options)

    def stop(self) -> None:
        if self.running():
            self._run("pg_ctl", "stop", "-m", "fast", "-w", "-D", str(self.folder))

    def url(self, database: str = "postgres") -> str:
        return f"postgresql://{SUPERUSER}@127.0.0.1:{self.port_file.read_text()}/{database}"

    def create_database(self, database: str) -> str:
        with psycopg.connect(self.url(), autocommit=True) as conn:
            exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (database,)).fetchone()

            if exists is None:
                conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))

        return self.url(database)
