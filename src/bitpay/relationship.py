"""The ongoing relationship: contact permissions, simulated conversations, follow-up tasks, service cases and preferences."""
from __future__ import annotations

from datetime import datetime, timedelta
from uuid import uuid4

import psycopg

from . import clock, journal
from .db import Database
from .errors import Forbidden, InvalidInput, NotEligible, StaleVersion, WrongState
from .identity import CUSTOMER, REP, Principal, authorize_customer

PURPOSES = ("SERVICE", "RETENTION", "PRODUCT_OFFER")
CHANNELS = ("SIMULATED_APP", "PHONE_SIMULATION")
PERMISSIONS = ("ALLOWED", "DENIED", "UNKNOWN")
FOLLOW_UP_DELAY = timedelta(days=2)


def contact_state(customer: dict) -> str:
    """What the customer's choices mean for a retention case."""
    blocked = customer["do_not_contact"] or customer["follow_up_permission"] == "DENIED"

    return "CONTACT_BLOCKED" if blocked else "OPEN" if customer["follow_up_permission"] == "ALLOWED" else "WAITING_CONTACT_PERMISSION"


def spread_permission(conn: psycopg.Connection, principal: Principal, customer: dict, at: datetime) -> None:
    """A changed choice reaches the customer's unfinished cases and tasks in the same step. A task that opens gets a date."""
    state = contact_state(customer)
    cases = conn.execute("""UPDATE retention_cases SET case_status = %s, updated_at = %s, row_version = row_version + 1
                            WHERE customer_id = %s AND case_status <> 'CLOSED' RETURNING *""", (state, at, customer["customer_id"])).fetchall()
    opened = state == "OPEN"
    tasks = conn.execute("""UPDATE follow_up_tasks SET status = %s, due_at = coalesce(due_at, %s), row_version = row_version + 1
                            WHERE customer_id = %s AND purpose = 'RETENTION' AND status IN ('OPEN', 'WAITING_CONTACT_PERMISSION') RETURNING *""",
                         ("OPEN" if opened else "WAITING_CONTACT_PERMISSION", at + FOLLOW_UP_DELAY if opened else None, customer["customer_id"])).fetchall()
    journal.audit(conn, principal, at, "CONTACT_PERMISSION", ("CUSTOMER", customer["customer_id"]), follow_up_permission=customer["follow_up_permission"],
                  do_not_contact=customer["do_not_contact"], marketing_consent=customer["marketing_consent"])
    journal.publish_entity(conn, principal, at, ("CUSTOMER", customer["customer_id"], customer["row_version"]), customer)

    for case in cases:
        journal.publish_entity(conn, principal, at, ("RETENTION_CASE", case["retention_case_id"], case["row_version"]), case)

    for task in tasks:
        journal.publish_entity(conn, principal, at, ("FOLLOW_UP", task["follow_up_id"], task["row_version"]), task)


def contact_block(customer: dict, purpose: str) -> str | None:
    """Why this customer may not be approached for this purpose. Service on an existing matter is always allowed."""
    if purpose == "SERVICE":
        block = None
    elif customer["do_not_contact"]:
        block = "DO_NOT_CONTACT"
    elif purpose == "PRODUCT_OFFER" and not customer["marketing_consent"]:
        block = "NO_MARKETING_CONSENT"
    elif purpose == "RETENTION" and customer["follow_up_permission"] != "ALLOWED":
        block = "WAITING_CONTACT_PERMISSION"
    else:
        block = None

    return block


class RelationshipService:
    def __init__(self, db: Database):
        self.db = db

    def record_interaction(self, principal: Principal, customer_id: str, contact: dict, idempotency_key: str) -> dict:
        """`contact`: purpose, channel, outcome, summary, and optionally related_offer_id and follow_up_due_at."""
        principal.require(REP)

        if contact.get("purpose") not in PURPOSES or contact.get("channel") not in CHANNELS or not (contact.get("summary") or "").strip():
            raise InvalidInput("נדרשים מטרה, ערוץ וסיכום תקינים")

        with self.db.transaction() as conn:
            customer = authorize_customer(conn, principal, customer_id)
            key = f"{principal.user_id}:INTERACTION:{idempotency_key}"
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
            row = conn.execute("SELECT * FROM customer_interactions WHERE idempotency_key = %s", (key,)).fetchone()
            task = None

            if row is None:
                block = contact_block(customer, contact["purpose"])

                if block:
                    raise NotEligible("אין הרשאה לפנות ללקוח במטרה הזאת", reason=block)

                at = clock.now(conn)
                row = conn.execute("""INSERT INTO customer_interactions (interaction_id, customer_id, representative_id, related_offer_id, purpose, channel, occurred_at, outcome, summary,
                                        idempotency_key) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *""",
                                   (f"INT-{uuid4().hex}", customer_id, principal.representative_id, contact.get("related_offer_id"), contact["purpose"], contact["channel"], at,
                                    contact.get("outcome") or "RECORDED", contact["summary"].strip(), key)).fetchone()
                journal.publish_entity(conn, principal, at, ("INTERACTION", row["interaction_id"], 1), row)

                if contact.get("follow_up_due_at"):
                    task = self._create_task(conn, principal, row, contact["follow_up_due_at"], at)

        return journal.jsonable({"interaction": row, "follow_up": task, "status": "RECORDED"})

    @staticmethod
    def _create_task(conn: psycopg.Connection, principal: Principal, interaction: dict, due_at: datetime, at: datetime) -> dict:
        if due_at.tzinfo is None or due_at <= at:
            raise InvalidInput("מועד ההמשך חייב להיות עתידי וכולל אזור זמן")

        task = conn.execute("""INSERT INTO follow_up_tasks (follow_up_id, customer_id, assigned_rep_id, source_interaction_id, source_offer_id, purpose, due_at, status)
                               VALUES (%s, %s, %s, %s, %s, %s, %s, 'OPEN') RETURNING *""",
                            (f"FUP-{uuid4().hex}", interaction["customer_id"], principal.representative_id, interaction["interaction_id"], interaction["related_offer_id"],
                             interaction["purpose"], due_at)).fetchone()
        journal.publish_entity(conn, principal, at, ("FOLLOW_UP", task["follow_up_id"], 1), task)

        return task

    def update_follow_up(self, principal: Principal, follow_up_id: str, expected_row_version: int, status: str, outcome: str | None = None) -> dict:
        principal.require(REP)

        if status not in ("DONE", "CANCELLED") or (status == "DONE" and not (outcome or "").strip()):
            raise InvalidInput("אפשר לסיים משימה עם תוצאה, או לבטל אותה")

        with self.db.transaction() as conn:
            task = conn.execute("SELECT t.*, c.branch_id FROM follow_up_tasks t JOIN customers c USING (customer_id) WHERE follow_up_id = %s FOR UPDATE OF t", (follow_up_id,)).fetchone()

            if task is None or task["branch_id"] != principal.branch_id:
                raise Forbidden("אין הרשאה למשימה הזאת")

            if task["row_version"] != expected_row_version:
                raise StaleVersion("המשימה השתנתה בינתיים", current_row_version=task["row_version"])

            if task["status"] == "WAITING_CONTACT_PERMISSION" and status == "DONE":
                raise NotEligible("המשימה ממתינה להסכמת הלקוח לפנייה", reason="WAITING_CONTACT_PERMISSION")

            if task["status"] in ("DONE", "CANCELLED"):
                raise WrongState("המשימה כבר נסגרה", status=task["status"])

            at = clock.now(conn)
            row = conn.execute("""UPDATE follow_up_tasks SET status = %s, outcome = %s, completed_at = %s, row_version = row_version + 1 WHERE follow_up_id = %s RETURNING *""",
                               (status, outcome, at, follow_up_id)).fetchone()
            journal.publish_entity(conn, principal, at, ("FOLLOW_UP", follow_up_id, row["row_version"]), row)

        return journal.jsonable(row)

    def set_contact_permission(self, principal: Principal, follow_up_permission: str, do_not_contact: bool, marketing_consent: bool) -> dict:
        """Only the customer changes these. Waiting cases open, or are blocked, at the same moment."""
        principal.require(CUSTOMER)

        if follow_up_permission not in PERMISSIONS:
            raise InvalidInput("הרשאת המשך היא ALLOWED, DENIED או UNKNOWN")

        with self.db.transaction() as conn:
            at = clock.now(conn)
            row = conn.execute("""UPDATE customers SET follow_up_permission = %s, do_not_contact = %s, marketing_consent = %s, marketing_consent_recorded_at = %s,
                                    row_version = row_version + 1 WHERE customer_id = %s RETURNING *""",
                               (follow_up_permission, do_not_contact, marketing_consent, at, principal.customer_id)).fetchone()
            spread_permission(conn, principal, row, at)

        return journal.jsonable({"status": "UPDATED", **{name: row[name] for name in ("customer_id", "follow_up_permission", "do_not_contact", "marketing_consent")}})

    def resolve_service_case(self, principal: Principal, service_case_id: str, summary: str) -> dict:
        principal.require(REP)

        if not (summary or "").strip():
            raise InvalidInput("נדרש סיכום טיפול")

        with self.db.transaction() as conn:
            case = conn.execute("SELECT * FROM service_cases WHERE service_case_id = %s FOR UPDATE", (service_case_id,)).fetchone()
            authorize_customer(conn, principal, case["customer_id"] if case else "")

            if case["resolved_at"] is None:
                at = clock.now(conn)
                case = conn.execute("""UPDATE service_cases SET status = 'RESOLVED', resolved_at = %s, resolution_summary = %s, row_version = row_version + 1
                                       WHERE service_case_id = %s RETURNING *""", (at, summary.strip(), service_case_id)).fetchone()
                journal.publish_entity(conn, principal, at, ("SERVICE_CASE", service_case_id, case["row_version"]), case)

        return journal.jsonable(case)

    def update_liquidity(self, principal: Principal, answers: dict) -> dict:
        """The customer's own answers, stored as a new version. Earlier versions stay for decisions that used them."""
        principal.require(CUSTOMER)
        floor, allow, days = answers.get("minimum_liquid_balance_agorot"), answers.get("allow_locked_deposit"), answers.get("max_lock_days")
        obligation = answers.get("known_upcoming_obligation_agorot")
        linked_id = answers.get("obligation_operation_id")

        if not isinstance(allow, bool) or any(isinstance(part, bool) or not isinstance(part, int) or part < 0 for part in (floor, days, obligation)):
            raise InvalidInput("נדרשות תשובות מלאות: נעילה, רצפת נזילות, ימים והוצאה ידועה")

        with self.db.transaction() as conn:
            at = clock.now(conn)
            conn.execute("SELECT 1 FROM customers WHERE customer_id = %s FOR UPDATE", (principal.customer_id,))

            if linked_id is not None and conn.execute("SELECT 1 FROM operations WHERE operation_id = %s AND customer_id = %s", (linked_id, principal.customer_id)).fetchone() is None:
                raise InvalidInput("הפעולה שמכסה את ההוצאה אינה פעולה שלך")

            row = conn.execute("""INSERT INTO liquidity_preferences (customer_id, preference_version, recorded_at, minimum_liquid_balance_agorot, allow_locked_deposit, max_lock_days,
                                    known_upcoming_obligation_agorot, known_obligation_due_at, obligation_operation_id, statement)
                                  SELECT %s, coalesce(max(preference_version), 0) + 1, %s, %s, %s, %s, %s, %s, %s, %s FROM liquidity_preferences WHERE customer_id = %s RETURNING *""",
                               (principal.customer_id, at, floor, allow, days, obligation, answers.get("known_obligation_due_at"), linked_id,
                                answers.get("statement"), principal.customer_id)).fetchone()
            journal.audit(conn, principal, at, "LIQUIDITY_UPDATED", ("CUSTOMER", principal.customer_id), preference_version=row["preference_version"])

        return journal.jsonable(row)

    def customers(self, principal: Principal) -> list[dict]:
        principal.require(REP)

        return journal.jsonable(self.db.fetch("""SELECT c.customer_id, c.customer_name, c.account_status, c.marketing_consent, c.do_not_contact, c.follow_up_permission,
                                                   c.declared_preference_text, (SELECT json_agg(json_build_object('service_case_id', s.service_case_id, 'subject', s.subject))
                                                     FROM service_cases s WHERE s.customer_id = c.customer_id AND s.resolved_at IS NULL) AS open_cases
                                                 FROM customers c WHERE c.branch_id = %s ORDER BY c.customer_id""", (principal.branch_id,)))

    def tasks(self, principal: Principal) -> list[dict]:
        principal.require(REP)

        return journal.jsonable(self.db.fetch("""SELECT t.*, c.customer_name FROM follow_up_tasks t JOIN customers c USING (customer_id)
                                                 WHERE c.branch_id = %s AND t.status IN ('OPEN', 'WAITING_CONTACT_PERMISSION') ORDER BY t.due_at NULLS LAST""", (principal.branch_id,)))
