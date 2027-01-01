"""Risk policy around the fraud model: assessment records, human review cases and their decisions."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from . import journal
from .errors import Forbidden, InvalidInput, StaleVersion, WrongState
from .identity import FRAUD_REVIEWER, Principal

ALLOW, REVIEW, BLOCK = "ALLOW", "REVIEW", "BLOCK"
INITIATION, PRE_COMMIT = "INITIATION", "PRE_COMMIT"
RISK_POLICY_VERSION = "risk-policy-1"
UNSUPPORTED_OPERATION = "UNSUPPORTED_OPERATION"


@dataclass(frozen=True)
class RiskVerdict:
    decision: str
    reason_codes: list[str]
    model_score: float | None = None
    model_version: str | None = None
    feature_schema_version: str | None = None
    feature_snapshot: dict | None = None
    feature_source_watermark: datetime | None = None
    thresholds: dict[str, float] = field(default_factory=dict)


class TransferRiskEngine(Protocol):
    """Scores one transfer attempt. Implementations must answer REVIEW, never raise, when they cannot score."""

    def evaluate(self, conn: psycopg.Connection, operation: dict, at: datetime) -> RiskVerdict: ...


class RiskService:
    def __init__(self, engine: TransferRiskEngine):
        self.engine = engine

    def assess(self, conn: psycopg.Connection, principal: Principal, operation: dict, phase: str, at: datetime) -> RiskVerdict:
        """The model covers transfers only. Any other operation goes to a person, with no score."""
        if operation["operation_type"] == "TRANSFER":
            verdict = self.engine.evaluate(conn, operation, at)
        else:
            verdict = RiskVerdict(REVIEW, [UNSUPPORTED_OPERATION])

        assessment_id = f"RSK-{uuid4().hex}"
        row = conn.execute("""INSERT INTO fraud_risk_assessments (assessment_id, operation_id, operation_type, operation_version, assessment_phase, evaluated_at,
                                feature_cutoff_at, feature_snapshot, feature_source_watermark, feature_schema_version, model_version, model_score, policy_version,
                                decision, reason_codes, correlation_id)
                              VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *""",
                           (assessment_id, operation["operation_id"], operation["operation_type"], operation["operation_version"], phase, at, at,
                            Jsonb(verdict.feature_snapshot) if verdict.feature_snapshot else None, verdict.feature_source_watermark,
                            verdict.feature_schema_version, verdict.model_version, verdict.model_score, RISK_POLICY_VERSION, verdict.decision,
                            Jsonb(verdict.reason_codes), principal.correlation_id)).fetchone()
        journal.publish_entity(conn, principal, at, ("RISK_ASSESSMENT", assessment_id, 1), {**row, "customer_id": operation["customer_id"]})

        if verdict.decision == REVIEW:
            self._open_case(conn, principal, operation, assessment_id, at)

        return verdict

    def _open_case(self, conn: psycopg.Connection, principal: Principal, operation: dict, assessment_id: str, at: datetime) -> None:
        review_id = f"REV-{uuid4().hex}"
        row = conn.execute("""INSERT INTO fraud_reviews (review_id, operation_id, operation_type, operation_version, assessment_id, review_status, created_at, correlation_id)
                              VALUES (%s, %s, %s, %s, %s, 'OPEN', %s, %s) RETURNING *""",
                           (review_id, operation["operation_id"], operation["operation_type"], operation["operation_version"], assessment_id, at,
                            principal.correlation_id)).fetchone()
        journal.publish_entity(conn, principal, at, ("FRAUD_REVIEW", review_id, 1), {**row, "customer_id": operation["customer_id"]})

    def queue(self, conn: psycopg.Connection, principal: Principal, at: datetime) -> list[dict]:
        principal.require(FRAUD_REVIEWER)

        return conn.execute("""SELECT r.review_id, r.row_version AS review_row_version, r.created_at, o.operation_id, o.operation_type, o.status, o.row_version,
                                 o.customer_id, o.counterparty_customer_id, o.amount_agorot, o.expires_at, a.assessment_phase, a.model_score, a.model_version,
                                 a.reason_codes, a.feature_snapshot, a.feature_schema_version
                               FROM fraud_reviews r JOIN operations o USING (operation_id) JOIN fraud_risk_assessments a USING (assessment_id)
                               WHERE r.review_status = 'OPEN' AND o.status = 'REVIEW_REQUIRED' AND o.expires_at > %s ORDER BY r.created_at, r.review_id""", (at,)).fetchall()

    def case(self, conn: psycopg.Connection, principal: Principal, review_id: str) -> dict:
        principal.require(FRAUD_REVIEWER)
        row = conn.execute("""SELECT fraud_reviews.*, operations.customer_id FROM fraud_reviews JOIN operations USING (operation_id) WHERE review_id = %s""", (review_id,)).fetchone()

        if row is None:
            raise Forbidden("התיק אינו קיים")

        return row

    def resolve(self, conn: psycopg.Connection, principal: Principal, review: dict, decision: tuple[str, str], at: datetime) -> dict:
        """Close one case with a reasoned decision. The caller holds the operation lock and applies the consequence."""
        verdict, reason = decision

        if verdict not in (ALLOW, BLOCK):
            raise InvalidInput("החלטת הבודק היא ALLOW או BLOCK")

        if not reason or not reason.strip():
            raise InvalidInput("נדרש נימוק להחלטה")

        row = conn.execute("""UPDATE fraud_reviews SET review_status = 'RESOLVED', resolved_at = %s, reviewer_user_id = %s, reviewer_decision = %s, reason = %s,
                                row_version = row_version + 1 WHERE review_id = %s AND review_status = 'OPEN' RETURNING *""",
                           (at, principal.user_id, verdict, reason.strip(), review["review_id"])).fetchone()

        if row is None:
            raise WrongState("התיק כבר נסגר")

        journal.publish_entity(conn, principal, at, ("FRAUD_REVIEW", review["review_id"], row["row_version"]), {**row, "customer_id": review["customer_id"]})

        return row


def require_review_version(operation: dict, review: dict) -> None:
    """A decision belongs to the operation version that was reviewed."""
    if review["operation_version"] != operation["operation_version"]:
        raise StaleVersion("התיק שייך לגרסה קודמת של הפעולה")


def latest_assessment(conn: psycopg.Connection, operation_id: str) -> dict | None:
    return conn.execute("""SELECT assessment_id, assessment_phase, decision, reason_codes, model_score, model_version, evaluated_at
                           FROM fraud_risk_assessments WHERE operation_id = %s ORDER BY evaluated_at DESC, (assessment_phase = 'PRE_COMMIT') DESC LIMIT 1""",
                        (operation_id,)).fetchone()
