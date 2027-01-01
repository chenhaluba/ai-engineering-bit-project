"""Offers: a rule or a request, graph checks, valid terms, a calculation, then a representative and the customer."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Protocol
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from . import clock, deposits, insights, journal, ledger, operations
from .db import Database
from .errors import Forbidden, InvalidInput, NotEligible, StaleVersion, Unavailable, WrongState
from .identity import ADMIN, CUSTOMER, REP, Principal, authorize_customer
from .money import require_positive_agorot
from .relationship import FOLLOW_UP_DELAY, PERMISSIONS, contact_state, spread_permission

OFFER_LIFETIME = timedelta(days=7)
SERVICE_PLAN, DEPOSIT = "SERVICE_PLAN", "DEPOSIT"
NEXT_ACTION = {"PENDING_REP_APPROVAL": "REPRESENTATIVE_APPROVAL", "REP_APPROVED": "CUSTOMER_DECISION"}


class RelationshipGraph(Protocol):
    """Read-only questions to the knowledge graph. Each answer lists rows with their record ids."""

    def ask(self, query_id: str, customer_id: str, at: datetime) -> list[dict]: ...


class TermsLibrary(Protocol):
    """Valid documents of a product, verified against the structured catalog. Raises SourceMissing otherwise."""

    def verify_service(self, product: dict, plan: dict, at: datetime) -> list[str]: ...

    def verify_deposit(self, product: dict, at: datetime) -> list[str]: ...


class OfferService:
    def __init__(self, db: Database, graph: RelationshipGraph, terms: TermsLibrary, deposit_service: deposits.DepositService):
        self.db = db
        self.graph = graph
        self.terms = terms
        self.deposits = deposit_service

    # -------------------------------------------------------------- preparation
    def prepare_service(self, principal: Principal, customer_id: str, product_id: str, idempotency_key: str, new_reason: str | None = None) -> dict:
        """A plan offer for P02 or P03 when the cost rule fired. The representative's approval comes later."""
        principal.require(REP)
        at = self._authorize(principal, customer_id)

        with self.db.transaction() as conn:
            fired = [rule for rule in insights.triggered_rules(conn, customer_id, at) if rule["rule"] == insights.CHEAPER_PLAN and rule["product_id"] == product_id]
            product = conn.execute("SELECT * FROM products WHERE product_id = %s", (product_id,)).fetchone()

        if product is None or not product["offerable"]:
            raise NotEligible("המוצר הזה אינו מוצע: העברה בין לקוחות היא ללא עמלת שולח", product_id=product_id)

        if not fired:
            raise NotEligible("לא נמצאה תוכנית זולה יותר באותו היקף שימוש", product_id=product_id)

        comparison = fired[0]["comparison"]
        evidence = self._check_relationship(customer_id, (product_id, comparison["proposed_plan_id"]), at, proactive=True, new_reason=new_reason)

        with self.db.transaction() as conn:
            plan = conn.execute("SELECT * FROM pricing_plans WHERE plan_id = %s", (comparison["proposed_plan_id"],)).fetchone()

        sources = self.terms.verify_service(product, plan, at)

        return self._store(principal, at, idempotency_key, {
            "offer_kind": SERVICE_PLAN, "customer_id": customer_id, "product_id": product_id, "current_plan_id": comparison["current_plan_id"],
            "proposed_plan_id": comparison["proposed_plan_id"], "expected_assignment_id": comparison["assignment_id"],
            "expected_assignment_version": comparison["assignment_version"], "terms_version": plan["terms_version"], "trigger_rule": insights.CHEAPER_PLAN,
            "source_document_ids": Jsonb(sources), "evidence_ids": Jsonb(fired[0]["evidence_ids"] + evidence), "calculation": Jsonb(comparison),
            "assumptions": Jsonb(["החישוב מניח שימוש זהה לחודש המלא האחרון; השימוש העתידי עשוי להשתנות ואין הבטחה לחיסכון"]),
            "effective_at": clock.next_month_start_utc(at), "customer_initiated": False, "new_reason": new_reason})

    def prepare_deposit(self, principal: Principal, customer_id: str, product_id: str, principal_agorot: int, idempotency_key: str,
                        new_reason: str | None = None) -> dict:
        """A deposit offer after a liquidity check. A request by the customer is not marketing; an approach by a representative is."""
        principal.require(REP, CUSTOMER)
        require_positive_agorot(principal_agorot)
        at = self._authorize(principal, customer_id)
        own_request = principal.role == CUSTOMER
        evidence = self._check_relationship(customer_id, (product_id, None), at, proactive=not own_request, new_reason=new_reason or ("CUSTOMER_REQUEST" if own_request else None))

        with self.db.transaction() as conn:
            terms = deposits.product(conn, product_id, at)
            figures = deposits.calculate(conn, customer_id, terms, principal_agorot, at)

        sources = self.terms.verify_deposit(terms, at)

        return self._store(principal, at, idempotency_key, {
            "offer_kind": DEPOSIT, "customer_id": customer_id, "product_id": product_id, "principal_agorot": principal_agorot, "terms_version": terms["product_version"],
            "trigger_rule": insights.CUSTOMER_REQUEST if own_request else "REP_LIQUIDITY_REVIEW", "source_document_ids": Jsonb(sources),
            "evidence_ids": Jsonb([f"LIQUIDITY-{customer_id}-{figures['preference_version']}"] + evidence), "calculation": Jsonb(figures),
            "assumptions": Jsonb(["היתרה והעדפת הנזילות נבדקות שוב בפתיחה; הריבית הצפויה אינה זמינה לפני הפירעון"]),
            "customer_initiated": own_request, "new_reason": new_reason})

    def _authorize(self, principal: Principal, customer_id: str) -> datetime:
        with self.db.transaction() as conn:
            authorize_customer(conn, principal, customer_id)

            return clock.now(conn)

    def _check_relationship(self, customer_id: str, subject: tuple[str, str | None], at: datetime, *, proactive: bool, new_reason: str | None) -> list[str]:
        """Four graph answers decide: contact blockers, an unfinished retention talk, what the customer already has, and what was declined before."""
        product_id, plan_id = subject
        blockers = self.graph.ask("blockers", customer_id, at) if proactive else []

        if blockers:
            raise NotEligible("אין להציע כעת: " + ", ".join(sorted({row["kind"] for row in blockers})), blockers=[row["recordId"] for row in blockers])

        unfinished = [row for row in self.graph.ask("follow_ups", customer_id, at) if row["purpose"] == "RETENTION"] if proactive else []

        if unfinished:
            raise NotEligible("יש משימת שימור פתוחה; יש לסיים אותה לפני הצעה חדשה", follow_up_id=unfinished[0]["recordId"], task_status=unfinished[0]["status"])

        owned = self.graph.ask("active_products", customer_id, at)
        self._require_current_graph(customer_id, {row["assignmentId"] for row in owned}, at)
        existing = [row for row in owned if row["productId"] == product_id and row["planId"] == plan_id]

        if existing:
            raise NotEligible("הלקוח כבר נמצא בתוכנית הזאת", existing=existing[0]["assignmentId"])

        declined = [row for row in self.graph.ask("offer_history", customer_id, at)
                    if row["status"] == "CUSTOMER_DECLINED" and row["productId"] == product_id and row.get("planId") == plan_id]

        if declined and not (new_reason and new_reason.strip()):
            raise NotEligible("הלקוח דחה הצעה זהה; נדרשת סיבה חדשה מתועדת", declined_offer_id=declined[-1]["offerId"])

        return [f"DECLINED-{row['offerId']}" for row in declined]

    def _require_current_graph(self, customer_id: str, seen: set[str], at: datetime) -> None:
        """An empty or outdated graph would look like a customer without restrictions, so it must agree with the tables first."""
        rows = self.db.fetch("""SELECT assignment_id FROM customer_products WHERE customer_id = %s AND effective_from <= %s AND (effective_to IS NULL OR effective_to > %s)""",
                             (customer_id, at, at))

        if {row["assignment_id"] for row in rows} != seen:
            raise Unavailable("גרף הקשרים אינו תואם לנתונים התפעוליים; ההצעה לא הוכנה", system="GRAPH")

    def _store(self, principal: Principal, at: datetime, idempotency_key: str, columns: dict) -> dict:
        key = operations.scoped_key(principal, "OFFER", idempotency_key)

        with self.db.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
            row = conn.execute("SELECT * FROM offers WHERE idempotency_key = %s", (key,)).fetchone()

            if row is None:
                self._require_no_open_plan_offer(conn, columns, at)
                fields = {"offer_id": f"OFR-{uuid4().hex}", "offer_version": 1, "status": "PENDING_REP_APPROVAL", "prepared_by": principal.user_id, "created_at": at,
                          "updated_at": at, "expires_at": at + OFFER_LIFETIME, "correlation_id": principal.correlation_id, "idempotency_key": key, **columns}
                row = conn.execute(f"INSERT INTO offers ({', '.join(fields)}) VALUES ({', '.join(f'%({name})s' for name in fields)}) RETURNING *", fields).fetchone()
                self._publish(conn, principal, row, at)
            elif (row["customer_id"], row["product_id"], row["principal_agorot"]) != (columns["customer_id"], columns["product_id"], columns.get("principal_agorot")):
                raise operations.IdempotencyConflict("אותו מפתח שימש להצעה אחרת")

        return self.view(row)

    @staticmethod
    def _require_no_open_plan_offer(conn: psycopg.Connection, columns: dict, at: datetime) -> None:
        """One plan offer at a time for a product: two accepted offers would both promise to replace the same plan."""
        if columns["offer_kind"] == SERVICE_PLAN:
            conn.execute("SELECT 1 FROM customers WHERE customer_id = %s FOR UPDATE", (columns["customer_id"],))
            busy = conn.execute("""SELECT offer_id FROM offers WHERE customer_id = %(customer)s AND product_id = %(product)s AND status IN ('PENDING_REP_APPROVAL', 'REP_APPROVED')
                                     AND expires_at > %(at)s
                                   UNION ALL SELECT offer_id FROM plan_change_orders WHERE customer_id = %(customer)s AND product_id = %(product)s AND status = 'SCHEDULED'""",
                                {"customer": columns["customer_id"], "product": columns["product_id"], "at": at}).fetchone()

            if busy is not None:
                raise NotEligible("כבר קיימת הצעה פתוחה או החלפת תוכנית מתוזמנת לשירות הזה", existing=busy["offer_id"])

    # -------------------------------------------------------------- decisions
    def decide_as_rep(self, principal: Principal, offer_id: str, offer_version: int, approve: str, reason: str | None = None) -> dict:
        """`approve` is APPROVED or REJECTED. A rejected draft is not a customer's refusal and opens no case."""
        principal.require(REP)

        if approve not in ("APPROVED", "REJECTED"):
            raise InvalidInput("החלטת הנציג היא APPROVED או REJECTED")

        with self.db.transaction() as conn:
            row, at = self._locked(conn, principal, offer_id, offer_version)
            target = "REP_APPROVED" if approve == "APPROVED" else "REP_REJECTED"

            if row["status"] not in (target, "NO_RESPONSE"):
                self._require_status(row, "PENDING_REP_APPROVAL")
                operations.record_approval(conn, principal, at, ("OFFER", offer_id, offer_version), "REPRESENTATIVE", self._shown_terms(row), approve, reason)
                row = self._move(conn, principal, row, target, at, approved_by_rep_id=principal.representative_id if approve == "APPROVED" else None)

        return self.view(row)

    def accept(self, principal: Principal, offer_id: str, offer_version: int) -> dict:
        """The customer accepts the version the representative approved. Conditions are checked again here."""
        principal.require(CUSTOMER)
        outcome: dict = {}

        with self.db.transaction() as conn:
            row, at = self._locked(conn, principal, offer_id, offer_version)

            if row["status"] not in ("CUSTOMER_ACCEPTED", "NO_RESPONSE"):
                self._require_status(row, "REP_APPROVED")
                approval_id = operations.record_approval(conn, principal, at, ("OFFER", offer_id, offer_version), "CUSTOMER", self._shown_terms(row))

                if row["offer_kind"] == DEPOSIT:
                    outcome = {"deposit_operation": self.deposits.open_from_offer(conn, principal, row, at)}
                else:
                    outcome = {"plan_change": self._schedule_change(conn, principal, row, approval_id, at)}

                row = self._move(conn, principal, row, "CUSTOMER_ACCEPTED", at)

        return self.view(row, **outcome)

    def decline(self, principal: Principal, offer_id: str, offer_version: int, reason: str | None = None, follow_up_permission: str | None = None) -> dict:
        """The plan stays as it is. A declined service offer opens a retention case; a declined deposit does not.

        Without an answer about further contact, the permission that the customer gave before stays."""
        principal.require(CUSTOMER)

        if follow_up_permission is not None and follow_up_permission not in PERMISSIONS:
            raise InvalidInput("הרשאת המשך היא ALLOWED, DENIED או UNKNOWN")

        with self.db.transaction() as conn:
            row, at = self._locked(conn, principal, offer_id, offer_version)

            if row["status"] not in ("CUSTOMER_DECLINED", "NO_RESPONSE"):
                self._require_status(row, "REP_APPROVED")
                given = reason.strip() if reason and reason.strip() else None  # an unstated reason stays empty
                operations.record_approval(conn, principal, at, ("OFFER", offer_id, offer_version), "CUSTOMER", self._shown_terms(row), "REJECTED", given)
                row = self._move(conn, principal, row, "CUSTOMER_DECLINED", at, decline_reason=given)

                if follow_up_permission is not None:
                    customer = conn.execute("UPDATE customers SET follow_up_permission = %s, row_version = row_version + 1 WHERE customer_id = %s RETURNING *",
                                            (follow_up_permission, row["customer_id"])).fetchone()
                    spread_permission(conn, principal, customer, at)

                if row["offer_kind"] == SERVICE_PLAN:
                    self._open_retention_case(conn, principal, row, at)

        return self.view(row)

    def _open_retention_case(self, conn: psycopg.Connection, principal: Principal, row: dict, at: datetime) -> None:
        customer = conn.execute("SELECT * FROM customers WHERE customer_id = %s", (row["customer_id"],)).fetchone()
        representative = self._retention_representative(conn, customer["branch_id"])
        status = contact_state(customer)
        case = conn.execute("""INSERT INTO retention_cases (retention_case_id, customer_id, branch_id, assigned_retention_rep_id, offer_id, offer_version, decline_reason, case_status,
                                 created_at, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *""",
                            (f"RTC-{uuid4().hex}", row["customer_id"], customer["branch_id"], representative, row["offer_id"], row["offer_version"], row["decline_reason"], status, at, at)).fetchone()
        journal.publish_entity(conn, principal, at, ("RETENTION_CASE", case["retention_case_id"], 1), case)

        if status != "CONTACT_BLOCKED":
            task = conn.execute("""INSERT INTO follow_up_tasks (follow_up_id, customer_id, assigned_rep_id, source_offer_id, purpose, due_at, status)
                                   VALUES (%s, %s, %s, %s, 'RETENTION', %s, %s) RETURNING *""",
                                (f"FUP-{uuid4().hex}", row["customer_id"], representative, row["offer_id"], at + FOLLOW_UP_DELAY if status == "OPEN" else None, status)).fetchone()
            journal.publish_entity(conn, principal, at, ("FOLLOW_UP", task["follow_up_id"], 1), task)

    @staticmethod
    def _retention_representative(conn: psycopg.Connection, branch_id: str) -> str:
        """The branch's active retention representative with the best priority."""
        row = conn.execute("""SELECT representative_id FROM representatives WHERE branch_id = %s AND is_retention AND active ORDER BY routing_priority LIMIT 1""", (branch_id,)).fetchone()

        return row["representative_id"]

    # -------------------------------------------------------------- plan changes
    @staticmethod
    def _schedule_change(conn: psycopg.Connection, principal: Principal, row: dict, approval_id: str, at: datetime) -> dict:
        current = conn.execute("""SELECT * FROM customer_products WHERE customer_id = %s AND product_id = %s AND effective_to IS NULL FOR UPDATE""",
                               (row["customer_id"], row["product_id"])).fetchone()
        unchanged = current is not None and (current["assignment_id"], current["row_version"]) == (row["expected_assignment_id"], row["expected_assignment_version"])

        if not unchanged:
            raise StaleVersion("התוכנית הנוכחית השתנתה מאז ההצעה; נדרשת הצעה חדשה")

        effective_at = clock.next_month_start_utc(at)

        if effective_at != row["effective_at"]:
            raise StaleVersion("מועד התחולה שבהצעה עבר; נדרשת הצעה חדשה")

        order = conn.execute("""INSERT INTO plan_change_orders (change_order_id, customer_id, product_id, old_assignment_id, expected_assignment_version, new_assignment_id, new_plan_id,
                                  offer_id, offer_version, customer_approval_id, actor_rep_id, effective_at, status)
                                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'SCHEDULED') RETURNING *""",
                             (f"PCO-{uuid4().hex}", row["customer_id"], row["product_id"], current["assignment_id"], current["row_version"], f"CP-{uuid4().hex}", row["proposed_plan_id"],
                              row["offer_id"], row["offer_version"], approval_id, row["approved_by_rep_id"], effective_at)).fetchone()
        journal.audit(conn, principal, at, "PLAN_CHANGE_SCHEDULED", ("PLAN_CHANGE", order["change_order_id"]), effective_at=effective_at)

        return journal.jsonable(order)

    def apply_due_changes(self, principal: Principal) -> list[dict]:
        """At the effective time: close the old assignment and open the new one at the same instant."""
        principal.require(ADMIN)
        applied = []

        with self.db.transaction() as conn:
            at = clock.now(conn)
            due = conn.execute("SELECT * FROM plan_change_orders WHERE status = 'SCHEDULED' AND effective_at <= %s ORDER BY change_order_id FOR UPDATE", (at,)).fetchall()
            ledger.lock_wallets(conn, *(order["customer_id"] for order in due))  # the order that transfers use, so the two cannot deadlock

            for order in due:
                closed = conn.execute("""UPDATE customer_products SET effective_to = %s, row_version = row_version + 1
                                         WHERE assignment_id = %s AND row_version = %s AND effective_to IS NULL RETURNING *""",
                                      (order["effective_at"], order["old_assignment_id"], order["expected_assignment_version"])).fetchone()

                if closed is not None:
                    opened = conn.execute("""INSERT INTO customer_products (assignment_id, customer_id, product_id, plan_id, effective_from, source_offer_id, source_offer_version)
                                             VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING *""",
                                          (order["new_assignment_id"], order["customer_id"], order["product_id"], order["new_plan_id"], order["effective_at"], order["offer_id"],
                                           order["offer_version"])).fetchone()
                    journal.publish_entity(conn, principal, at, ("CUSTOMER_PRODUCT", closed["assignment_id"], closed["row_version"]), closed)
                    journal.publish_entity(conn, principal, at, ("CUSTOMER_PRODUCT", opened["assignment_id"], 1), opened)

                row = conn.execute("UPDATE plan_change_orders SET status = %s, applied_at = %s WHERE change_order_id = %s RETURNING *",
                                   ("APPLIED" if closed else "FAILED", at, order["change_order_id"])).fetchone()
                applied.append(journal.jsonable(row))

        return applied

    # -------------------------------------------------------------- shared
    def _locked(self, conn: psycopg.Connection, principal: Principal, offer_id: str, offer_version: int) -> tuple[dict, datetime]:
        """Wallet first, as everywhere. An offer that timed out becomes NO_RESPONSE, which is neither yes nor no."""
        found = conn.execute("SELECT customer_id FROM offers WHERE offer_id = %s", (offer_id,)).fetchone()

        if found is None:
            raise Forbidden("אין הרשאה להצעה הזאת")

        authorize_customer(conn, principal, found["customer_id"])
        ledger.lock_wallets(conn, found["customer_id"])
        row = conn.execute("SELECT * FROM offers WHERE offer_id = %s ORDER BY offer_version DESC LIMIT 1 FOR UPDATE", (offer_id,)).fetchone()

        if row["offer_version"] != offer_version:
            raise StaleVersion("גרסת ההצעה אינה העדכנית", offer_version=row["offer_version"])

        at = clock.now(conn)
        overdue = row["status"] in NEXT_ACTION and row["expires_at"] <= at

        return (self._move(conn, journal.SYSTEM, row, "NO_RESPONSE", at) if overdue else row), at

    def _move(self, conn: psycopg.Connection, principal: Principal, row: dict, status: str, at: datetime, **columns: object) -> dict:
        changes = {"status": status, "updated_at": at, **columns}
        assignments = ", ".join(f"{name} = %({name})s" for name in changes)
        moved = conn.execute(f"UPDATE offers SET {assignments}, row_version = row_version + 1 WHERE offer_id = %(offer_id)s AND offer_version = %(offer_version)s RETURNING *",
                             {**changes, "offer_id": row["offer_id"], "offer_version": row["offer_version"]}).fetchone()
        self._publish(conn, principal, moved, at)

        return moved

    @staticmethod
    def _publish(conn: psycopg.Connection, principal: Principal, row: dict, at: datetime) -> None:
        journal.audit(conn, principal, at, row["status"], ("OFFER", row["offer_id"]), offer_version=row["offer_version"])
        journal.publish_entity(conn, principal, at, ("OFFER", row["offer_id"], row["row_version"]), row)

    @staticmethod
    def _require_status(row: dict, status: str) -> None:
        if row["status"] != status:
            raise WrongState("מצב ההצעה אינו מאפשר את הפעולה", status=row["status"])

    @staticmethod
    def _shown_terms(row: dict) -> dict:
        names = ("offer_kind", "product_id", "proposed_plan_id", "principal_agorot", "terms_version", "calculation", "effective_at", "source_document_ids", "assumptions")

        return {name: row[name] for name in names}

    @staticmethod
    def view(row: dict, **extra: object) -> dict:
        hidden = ("idempotency_key", "status", "row_version", "expires_at", "correlation_id")

        return journal.jsonable({"operation_id": row["offer_id"], "operation_type": "OFFER", "status": row["status"], "row_version": row["row_version"],
                                 "next_action": NEXT_ACTION.get(row["status"], operations.NO_ACTION), "expires_at": row["expires_at"], "correlation_id": row["correlation_id"],
                                 "money_moved": "deposit_operation" in extra, **{name: field for name, field in row.items() if name not in hidden}, **extra})

    def visible(self, principal: Principal, customer_id: str | None = None) -> list[dict]:
        """A customer sees an offer only after a representative approved it, or if they asked for it."""
        with self.db.transaction() as conn:
            if principal.role == REP and customer_id is None:
                rows = conn.execute("SELECT o.* FROM offers o JOIN customers USING (customer_id) WHERE branch_id = %s ORDER BY created_at DESC", (principal.branch_id,)).fetchall()
            else:
                authorize_customer(conn, principal, customer_id)
                rows = conn.execute("SELECT * FROM offers WHERE customer_id = %s ORDER BY created_at DESC", (customer_id or principal.customer_id,)).fetchall()

        shown = [row for row in rows if principal.role != CUSTOMER or row["customer_initiated"] or row["status"] not in ("PENDING_REP_APPROVAL", "REP_REJECTED")]

        return [self.view(row) for row in shown]
