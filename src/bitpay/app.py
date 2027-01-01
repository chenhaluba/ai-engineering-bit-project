"""The assembled application. Every entry point (MCP, notebook, tests) uses these same services."""
from __future__ import annotations

from datetime import datetime
from typing import Protocol

from . import clock, journal, operations, risk
from .administration import AdministrationService
from .cards import CardFundingService, CardGateway, SimulatedGateway
from .db import Database
from .deposits import DepositService
from .errors import Forbidden, Unavailable
from .fees import FeeService
from .identity import ADMIN, CUSTOMER, FRAUD_REVIEWER, Principal, load_principal
from .memory import ConversationMemory
from .offers import OfferService, RelationshipGraph, TermsLibrary
from .queries import QueryService
from .relationship import RelationshipService
from .services import PaidServices
from .transfers import TRANSFER, PaymentRequestService, TransferService
from .withdrawals import WITHDRAWAL, WithdrawalService


class MetricsSource(Protocol):
    """Named business reports, already limited to what the caller may see."""

    def report(self, principal: Principal, name: str) -> dict: ...


class NoMetrics:
    """Used when no semantic layer is connected: an explicit refusal rather than a number from somewhere else."""

    def report(self, principal: Principal, name: str) -> dict:
        raise Unavailable("שכבת המדדים אינה מחוברת", system="CUBE")


class App:
    def __init__(self, db: Database, engine: risk.TransferRiskEngine, graph: RelationshipGraph, terms: TermsLibrary, gateway: CardGateway | None = None):
        self.db = db
        self.graph = graph
        self.terms = terms
        self.gateway = gateway or SimulatedGateway(db)
        self.risk = risk.RiskService(engine)
        self.transfers = TransferService(db, self.risk)
        self.payment_requests = PaymentRequestService(db, self.transfers)
        self.withdrawals = WithdrawalService(db, self.risk)
        self.cards = CardFundingService(db, self.gateway)
        self.deposits = DepositService(db)
        self.fees = FeeService(db, self.gateway)
        self.offers = OfferService(db, graph, terms, self.deposits)
        self.relationship = RelationshipService(db)
        self.paid_services = PaidServices(db)
        self.queries = QueryService(db)
        self.administration = AdministrationService(db)
        self.memory = ConversationMemory(db)
        self.metrics: MetricsSource = NoMetrics()

    def principal(self, user_id: str, correlation_id: str | None = None) -> Principal:
        with self.db.transaction() as conn:
            return load_principal(conn, user_id, correlation_id)

    def review_queue(self, principal: Principal) -> list[dict]:
        with self.db.transaction() as conn:
            return journal.jsonable(self.risk.queue(conn, principal, clock.now(conn)))

    def review(self, principal: Principal, review_id: str, decision: str, reason: str) -> dict:
        """Route a reviewer's decision to the service that owns the operation type."""
        principal.require(FRAUD_REVIEWER)

        with self.db.transaction() as conn:
            case = self.risk.case(conn, principal, review_id)

        owners = {TRANSFER: self.transfers, WITHDRAWAL: self.withdrawals}

        return owners[case["operation_type"]].apply_review(principal, case, decision, reason)

    def cancel(self, principal: Principal, operation_id: str) -> dict:
        principal.require(CUSTOMER)
        found = self.db.fetch("SELECT operation_type FROM operations WHERE operation_id = %s", (operation_id,))
        owners = {TRANSFER: self.transfers, WITHDRAWAL: self.withdrawals}

        if not found or found[0]["operation_type"] not in owners:
            raise Forbidden("אין הרשאה לפעולה הזאת")

        return owners[found[0]["operation_type"]].cancel(principal, operation_id)

    # -------------------------------------------------------------- exercise clock and scheduled work
    def advance_clock(self, principal: Principal, target: datetime) -> dict:
        principal.require(ADMIN)

        with self.db.transaction() as conn:
            at = clock.advance(conn, target)
            journal.audit(conn, principal, at, "CLOCK_ADVANCED", ("CLOCK", "EXERCISE"))

        return {"status": "ADVANCED", "now": journal.utc_text(at), **self.run_due_work(principal)}

    def invoice_month(self, principal: Principal, business_month: str) -> list[dict]:
        """Invoices of a finished month. When they are created after their due time, collection is attempted at once and not at the next clock step."""
        self.fees.create_invoices(principal, business_month)
        self.fees.collect_due(principal)

        return self.fees.create_invoices(principal, business_month)  # repeating it only reads the present state

    def run_due_work(self, principal: Principal) -> dict:
        """The jobs that follow the clock. All of them may be repeated at any time without a second effect.

        Matured deposits wait: until the manager runs `mature_deposits`, the owner may redeem one as a funding source."""
        principal.require(ADMIN)

        return {"expired": self._expire_due(), "plan_changes": len(self.offers.apply_due_changes(principal)), "invoices_attempted": len(self.fees.collect_due(principal))}

    def _expire_due(self) -> int:
        overdue = self.db.fetch("""SELECT operation_id, operation_type FROM operations, exercise_clock
                                   WHERE status = ANY(%s) AND expires_at <= instant ORDER BY operation_id""", (list(operations.EXPIRING_STATES),))

        for waiting in overdue:
            with self.db.transaction() as conn:
                row = operations.lock(conn, waiting["operation_id"], waiting["operation_type"])
                self.transfers.close_request(conn, operations.expire_if_due(conn, row, clock.now(conn)))

        with self.db.transaction() as conn:
            conn.execute("""UPDATE payment_requests SET status = 'EXPIRED', row_version = row_version + 1
                            WHERE status = 'PENDING_PAYER' AND expires_at <= (SELECT instant FROM exercise_clock)""")

        return len(overdue)
