"""Paths and environment. Secrets live only in the git-ignored .env file."""
from __future__ import annotations

import os
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / "data"
ARTIFACTS_DIR = ROOT / "artifacts"
EVIDENCE_DIR = ROOT / "evidence"
SECRETS_DIR = ROOT / ".secrets"
ENV_FILE = ROOT / ".env"
ENV_EXAMPLE = ROOT / "env.example"
RANDOM_MARKER = "<random>"


def read_env_file(path: Path = ENV_FILE) -> dict[str, str]:
    pairs: dict[str, str] = {}

    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                name, _, setting = line.partition("=")
                pairs[name.strip()] = setting.strip()

    return pairs


def load_env() -> None:
    """Process variables win over the file, so containers and tests can override it."""
    for name, setting in read_env_file().items():
        os.environ.setdefault(name, setting)


def init_env() -> bool:
    """Create .env from env.example with random local passwords. Lines that an existing file already has are never changed."""
    created, present = not ENV_FILE.exists(), read_env_file()
    missing = [line.replace(RANDOM_MARKER, secrets.token_hex(20)) for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
               if created or ("=" in line and not line.startswith("#") and line.partition("=")[0].strip() not in present)]

    if missing:
        with ENV_FILE.open("a", encoding="utf-8") as target:
            target.write(("" if created else "\n") + "\n".join(missing) + "\n")

    return created


def setting(name: str, default: str | None = None) -> str:
    found = os.environ.get(name) or default

    if found is None:
        raise RuntimeError(f"{name} is not set; run `uv run bitpay init` and check .env")

    return found


def database_url() -> str:
    return os.environ.get("DATABASE_URL") or (
        f"postgresql://{setting('POSTGRES_USER', 'bitpay')}:{setting('POSTGRES_PASSWORD')}"
        f"@127.0.0.1:{setting('POSTGRES_PORT', '48432')}/{setting('POSTGRES_DB', 'bitpay')}")
