"""The fraud model at run time: twelve point-in-time features, the trained model, and the policy around its score."""
from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol

import joblib
import numpy as np
import pandas as pd
import psycopg

from . import ledger
from .config import ARTIFACTS_DIR
from .risk import ALLOW, BLOCK, REVIEW, RiskVerdict

log = logging.getLogger(__name__)
FEATURE_SCHEMA = "fraud-features-2"
CONTACTS = "phone_contacts_count"
FEATURES = ("amount_agorot", "available_before_agorot", "outgoing_count_1h", "outgoing_count_24h", "outgoing_amount_24h_agorot", "outgoing_count_30d",
            "avg_outgoing_amount_30d_agorot", "distinct_recipients_24h", "recipient_seen_before", "account_age_days", "rejected_attempts_24h", CONTACTS)
BASE_FEATURES = tuple(name for name in FEATURES if name != CONTACTS)
TARGET = "synthetic_fraud_confirmed_7d"
MODEL_FILE, CARD_FILE = ARTIFACTS_DIR / "fraud_model.joblib", ARTIFACTS_DIR / "fraud_model_card.json"
CONTACT_SNAPSHOT_MAX_AGE = timedelta(days=180)
TRAY_MAX_LAG = timedelta(minutes=10)


class UnusableFeatures(Exception):
    """An essential fact is missing or invalid. The attempt goes to a person, with this code as the reason."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def derive(raw: pd.DataFrame) -> pd.DataFrame:
    """The model's view of the raw features: log scales for money and counts, and two ratios. Missing stays missing."""
    frame = raw.astype(float)
    logs = {name: np.log1p(frame[name]) for name in frame.columns if name != "recipient_seen_before"}
    ratios = {"amount_to_average": np.log1p(frame["amount_agorot"] / (frame["avg_outgoing_amount_30d_agorot"] + 1)),
              "amount_to_available": np.minimum(frame["amount_agorot"] / (frame["available_before_agorot"] + 1), 10)}

    return pd.DataFrame({**logs, "recipient_seen_before": frame["recipient_seen_before"], **ratios})


def validate(features: dict[str, int | None]) -> None:
    """Whole, non-negative numbers. Only the contact count may be missing, and a missing count is never turned into zero."""
    if set(features) != set(FEATURES):
        raise UnusableFeatures("FEATURE_SCHEMA_MISMATCH")

    for name, reading in features.items():
        if reading is None and name != CONTACTS:
            raise UnusableFeatures("ESSENTIAL_FEATURE_MISSING")

        whole = reading is None or (isinstance(reading, int) and not isinstance(reading, bool))

        if not whole or (reading is not None and reading < 0):
            raise UnusableFeatures("INVALID_FEATURE_VALUE")


# ------------------------------------------------------------------ features at one moment

@dataclass(frozen=True)
class PastTransfer:
    operation_id: str
    posted_at: datetime
    recipient_id: str
    amount_agorot: int


@dataclass(frozen=True)
class TrayHistory:
    """What the semantic layer knows, and the time of its newest event."""
    transfers: list[PastTransfer]
    watermark: datetime


class TraySource(Protocol):
    def outgoing(self, customer_id: str, since: datetime, until: datetime) -> TrayHistory: ...


class FeatureBuilder:
    """History comes from PaymentsTray when a lake is connected, completed from the operational database by operation id.

    The completion is a set union, so an event that is in both places is counted once.
    """

    def __init__(self, trays: TraySource | None = None):
        self.trays = trays

    def build(self, conn: psycopg.Connection, operation: dict, at: datetime) -> tuple[dict[str, int | None], datetime]:
        sender = operation["customer_id"]
        history, watermark = self._history(conn, sender, at)
        opened_at = conn.execute("SELECT opened_at FROM wallets WHERE customer_id = %s", (sender,)).fetchone()["opened_at"]
        rejected = conn.execute("""SELECT count(*)::int AS total FROM operations WHERE customer_id = %s AND operation_type = 'TRANSFER' AND status = 'REJECTED'
                                   AND updated_at >= %s AND updated_at <= %s AND operation_id <> %s""",
                                (sender, at - timedelta(hours=24), at, operation["operation_id"])).fetchone()["total"]
        features = {"amount_agorot": operation["amount_agorot"], "available_before_agorot": ledger.available(conn, sender, at, operation["operation_id"]),
                    **_windows(history, operation["counterparty_customer_id"], at), "account_age_days": (at - opened_at).days, "rejected_attempts_24h": rejected,
                    CONTACTS: contact_count(conn, sender, at)}

        return {name: features[name] for name in FEATURES}, watermark

    def _history(self, conn: psycopg.Connection, sender: str, at: datetime) -> tuple[list[PastTransfer], datetime]:
        since = at - timedelta(days=30)
        rows = conn.execute("""SELECT operation_id, posted_at, counterparty_customer_id, amount_agorot FROM operations WHERE customer_id = %s
                               AND operation_type = 'TRANSFER' AND status = 'POSTED' AND posted_at >= %s AND posted_at <= %s""", (sender, since, at)).fetchall()
        known = {row["operation_id"]: PastTransfer(*row.values()) for row in rows}
        watermark = at

        if self.trays is not None:
            tray = self.trays.outgoing(sender, since, at)
            _require_fresh(conn, tray.watermark)
            known = {**{transfer.operation_id: transfer for transfer in tray.transfers}, **known}
            watermark = tray.watermark

        return list(known.values()), watermark


def _require_fresh(conn: psycopg.Connection, watermark: datetime) -> None:
    """Stale means that an event has been waiting too long to reach the lake. A quiet system is not stale.

    The lake's watermark is the newest `recorded_at` it holds, in milliseconds, so the events are compared by the same clock."""
    waiting = conn.execute("""SELECT min(created_at) AS since FROM outbox WHERE created_at > %s
                              AND date_trunc('milliseconds', (event->>'recorded_at')::timestamptz) > %s""", (watermark, watermark)).fetchone()["since"]

    if waiting is not None and datetime.now(timezone.utc) - waiting > TRAY_MAX_LAG:
        raise UnusableFeatures("TRAY_DATA_STALE")


def _windows(history: list[PastTransfer], recipient: str, at: datetime) -> dict[str, int]:
    """Everything completed before this check, from t - window on. The exercise clock can stand still, so a transfer completed at the same
    instant counts. The current attempt is not completed yet, so it is never counted."""
    day = [transfer for transfer in history if transfer.posted_at >= at - timedelta(hours=24)]
    total = sum(transfer.amount_agorot for transfer in history)

    return {"outgoing_count_1h": sum(transfer.posted_at >= at - timedelta(hours=1) for transfer in day), "outgoing_count_24h": len(day),
            "outgoing_amount_24h_agorot": sum(transfer.amount_agorot for transfer in day), "outgoing_count_30d": len(history),
            "avg_outgoing_amount_30d_agorot": (2 * total + len(history)) // (2 * len(history)) if history else 0,
            "distinct_recipients_24h": len({transfer.recipient_id for transfer in day}), "recipient_seen_before": int(any(transfer.recipient_id == recipient for transfer in history))}


def contact_count(conn: psycopg.Connection, customer_id: str, at: datetime) -> int | None:
    """The newest snapshot that was already available. A later one is ignored; refusal, absence and old age all mean missing."""
    row = conn.execute("""SELECT phone_contacts_count, observed_at FROM device_contact_snapshots WHERE customer_id = %s AND observed_at <= available_at
                          AND available_at <= %s ORDER BY available_at DESC LIMIT 1""", (customer_id, at)).fetchone()

    return row["phone_contacts_count"] if row is not None and row["observed_at"] >= at - CONTACT_SNAPSHOT_MAX_AGE else None


# ------------------------------------------------------------------ model and policy

class FraudModel:
    """The trained pipelines with and without the contact count, and their thresholds from VALIDATION."""

    def __init__(self, model_file: Path = MODEL_FILE, card_file: Path = CARD_FILE):
        self.card = json.loads(card_file.read_text(encoding="utf-8"))

        if hashlib.sha256(model_file.read_bytes()).hexdigest() != self.card["model_sha256"]:  # joblib runs code on load
            raise ValueError("the model file does not match its card")

        self.pipelines = joblib.load(model_file)
        self.version = self.card["model_version"]

    def score(self, features: dict[str, int | None], variant: str = "with_contacts") -> float:
        names = FEATURES if variant == "with_contacts" else BASE_FEATURES
        frame = pd.DataFrame([{name: np.nan if features[name] is None else features[name] for name in names}])
        score = float(self.pipelines[variant].predict_proba(frame)[0, 1])

        if not math.isfinite(score):
            raise ValueError("the model returned no usable score")

        return score

    def thresholds(self, variant: str = "with_contacts") -> dict[str, float]:
        return self.card["variants"][variant]["thresholds"]


def decide(score: float, thresholds: dict[str, float]) -> str:
    return BLOCK if score >= thresholds["block"] else REVIEW if score >= thresholds["review"] else ALLOW


class ModelRiskEngine:
    """Scores a transfer attempt. Any failure to score becomes REVIEW: the absence of a model is not permission."""

    def __init__(self, builder: FeatureBuilder | None = None, model_file: Path = MODEL_FILE, card_file: Path = CARD_FILE):
        self.builder = builder or FeatureBuilder()
        self.files = (model_file, card_file)
        self._model: FraudModel | None = None

    def evaluate(self, conn: psycopg.Connection, operation: dict, at: datetime) -> RiskVerdict:
        features: dict[str, int | None] | None = None

        try:
            features, watermark = self.builder.build(conn, operation, at)
            validate(features)
            verdict = self._judge(features, watermark)
        except psycopg.Error:
            raise  # the transaction itself is broken, so nothing can be stored or approved
        except UnusableFeatures as problem:
            verdict = RiskVerdict(REVIEW, [problem.code], feature_schema_version=FEATURE_SCHEMA, feature_snapshot=features)
        except Exception:
            log.exception("fraud model unavailable for %s", operation["operation_id"])
            verdict = RiskVerdict(REVIEW, ["MODEL_UNAVAILABLE"], feature_schema_version=FEATURE_SCHEMA, feature_snapshot=features)

        return verdict

    def _judge(self, features: dict[str, int | None], watermark: datetime) -> RiskVerdict:
        model = self._loaded()
        score = model.score(features)
        decision = decide(score, model.thresholds())
        reasons = [f"MODEL_SCORE_{decision}"]

        if decision == BLOCK and decide(model.score(features, "without_contacts"), model.thresholds("without_contacts")) == ALLOW:
            decision = REVIEW  # only the contact count pushed it this far, and that alone may not block anyone
            reasons.append("CONTACT_COUNT_ALONE_CANNOT_BLOCK")

        if features[CONTACTS] is None:
            reasons.append("CONTACT_COUNT_MISSING")

        return RiskVerdict(decision, reasons, score, model.version, FEATURE_SCHEMA, {**features, "thresholds": model.thresholds()}, watermark, model.thresholds())

    def _loaded(self) -> FraudModel:
        if self._model is None:
            self._model = FraudModel(*self.files)

        return self._model
