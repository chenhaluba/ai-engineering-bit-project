"""The semantic layer, read through Cube's REST API. Scope is put in a signed token, so Cube itself filters the rows."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

import jwt
import requests

from .config import setting
from .db import Database
from .errors import Forbidden, InvalidInput, Unavailable
from .fraud import PastTransfer, TrayHistory
from .identity import ADMIN, FRAUD_REVIEWER, REP, Principal
from .journal import utc_text
from .money import format_ils

TOKEN_SECONDS = 60
REPORT_TIMEOUT_SECONDS = 30
FEATURE_TIMEOUT_SECONDS = 5  # a payment is waiting; without an answer it goes to a person
WAIT_SECONDS = 0.5
ROW_LIMIT = 5000
SOURCE = "Cube"


@dataclass(frozen=True)
class Report:
    """One tray, the business names of its columns, and which of them are amounts."""
    tray: str
    dimensions: dict[str, str]
    measures: dict[str, str]
    amounts: frozenset[str] = field(default_factory=frozenset)


REPORTS = {
    "operations": Report("PaymentsTray", {"operation_type": "סוג", "status": "מצב", "pricing_profile": "פרופיל"}, {"operations": "פעולות", "principal": "קרן"}, frozenset({"principal"})),
    "balances": Report("BalanceTray", {"branch_id": "סניף"}, {"wallets": "ארנקים", "booked": "יתרה רשומה", "held": "שמור", "available": "זמין", "deposits": "קרן נעולה"},
                       frozenset({"booked", "held", "available", "deposits"})),
    "fraud": Report("RiskTray", {"model_version": "גרסת מודל", "operation_type": "סוג", "phase": "שלב"},
                    {"assessments": "הערכות", "allowed": "המשך", "reviewed": "בדיקה", "blocked": "חסימה", "open_reviews": "תיקים פתוחים"}),
    "offers": Report("OfferTray", {"product_id": "מוצר", "trigger_rule": "כלל", "status": "מצב"}, {"offers": "הצעות", "accepted": "התקבלו", "declined": "סורבו"}),
    "charges": Report("FeeTray", {"business_month": "חודש"}, {"accrued_fee": "נצבר", "collected_fee": "נגבה", "open_invoices": "חשבונות פתוחים", "open_invoice_total": "יתרה פתוחה"},
                      frozenset({"accrued_fee", "collected_fee", "open_invoice_total"})),
    "services": Report("BillingTray", {"billing_period": "חודש", "product_id": "מוצר"}, {"bills": "חשבונות", "billed": "חויב", "paid": "שולם"}, frozenset({"billed", "paid"})),
    "limits": Report("ActivityLimitsTray", {"customer_id": "לקוח", "business_month": "חודש", "limit_version": "גרסת מגבלות"},
                     {"sent": "נשלח", "received": "התקבל", "highest_monthly_use": "חלק מהמגבלה החודשית"}, frozenset({"sent", "received"})),
    "deposits": Report("DepositTray", {"deposit_product_id": "מוצר", "status": "מצב"},
                       {"deposits": "פיקדונות", "locked_principal": "קרן נעולה", "expected_interest": "ריבית צפויה", "paid_interest": "ריבית שנרשמה"},
                       frozenset({"locked_principal", "expected_interest", "paid_interest"})),
}


class CubeClient:
    def __init__(self, url: str, secret: str, http: requests.Session | None = None):
        self.url = url
        self.secret = secret
        self.http = http or requests.Session()

    def load(self, query: dict, claims: dict, timeout: float = REPORT_TIMEOUT_SECONDS) -> list[dict]:
        """The rows, with the tray name removed from the column names. Anything except an answer is Unavailable, never an empty report."""
        token = jwt.encode({**claims, "exp": int(time.time()) + TOKEN_SECONDS}, self.secret, algorithm="HS256")
        deadline, body = time.monotonic() + timeout, {"error": "Continue wait"}

        while body.get("error") == "Continue wait":
            if time.monotonic() > deadline:
                raise Unavailable("שכבת המדדים לא השיבה בזמן", system="CUBE")

            body = self._ask(query, token, timeout)

        if "data" not in body:
            raise Unavailable("שכבת המדדים לא השיבה", system="CUBE")

        return [{name.rpartition(".")[2]: content for name, content in row.items()} for row in body["data"]]

    def _ask(self, query: dict, token: str, timeout: float) -> dict:
        try:
            body = self.http.post(f"{self.url}/cubejs-api/v1/load", json={"query": query}, headers={"Authorization": token}, timeout=timeout).json()
        except (requests.RequestException, ValueError) as problem:
            raise Unavailable("שכבת המדדים אינה זמינה", system="CUBE") from problem

        if body.get("error") == "Continue wait":
            time.sleep(WAIT_SECONDS)

        return body


def _query(tray: str, dimensions: list[str], measures: list[str], filters: list[dict] | None = None) -> dict:
    return {"dimensions": [f"{tray}.{name}" for name in dimensions], "measures": [f"{tray}.{name}" for name in measures], "filters": filters or [], "limit": ROW_LIMIT}


def _instant(text: str) -> datetime:
    """Cube writes UTC times without a zone."""
    return datetime.fromisoformat(text.removesuffix("Z")).replace(tzinfo=timezone.utc)


class CubeMetrics:
    """Serves the reports and the history features of the fraud model from the same trays."""

    def __init__(self, db: Database, client: CubeClient | None = None):
        self.db = db
        self.client = client or CubeClient(f"http://127.0.0.1:{setting('CUBE_PORT', '48400')}", setting("CUBE_API_SECRET"))

    def report(self, principal: Principal, name: str) -> dict:
        if name not in REPORTS:
            raise InvalidInput("אין דוח בשם הזה", reports=sorted(REPORTS))

        claims, definition = _scope(principal, name), REPORTS[name]
        rows = self.client.load(_query(definition.tray, list(definition.dimensions), list(definition.measures)), claims)
        watermark = self._watermark(claims, REPORT_TIMEOUT_SECONDS)

        return {"items": [_presented(definition, row) for row in rows], "as_of": utc_text(watermark), "source": f"{SOURCE} · {definition.tray}",
                "pending_events": self._not_arrived(watermark)}

    def outgoing(self, customer_id: str, since: datetime, until: datetime) -> TrayHistory:
        """Completed transfers that this customer sent. The token itself is limited to this customer."""
        claims = {"role": "feature_service", "customer_id": customer_id}
        query = _query("PaymentsTray", ["operation_id", "posted_at", "recipient_id", "principal_agorot"], [],
                       [{"member": "PaymentsTray.operation_type", "operator": "equals", "values": ["TRANSFER"]}, {"member": "PaymentsTray.status", "operator": "equals", "values": ["POSTED"]}])
        query["timeDimensions"] = [{"dimension": "PaymentsTray.posted_at", "dateRange": [bound.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] for bound in (since, until)]}]
        transfers = [PastTransfer(row["operation_id"], _instant(row["posted_at"]), row["recipient_id"], int(row["principal_agorot"]))
                     for row in self.client.load(query, claims, FEATURE_TIMEOUT_SECONDS)]

        return TrayHistory([transfer for transfer in transfers if since <= transfer.posted_at <= until], self._watermark(claims, FEATURE_TIMEOUT_SECONDS))

    def _watermark(self, claims: dict, timeout: float) -> datetime:
        rows = self.client.load(_query("Freshness", ["newest_recorded_at"], []), claims, timeout)

        if not rows or rows[0]["newest_recorded_at"] is None:
            raise Unavailable("האגם עדיין ריק", system="CUBE")

        return _instant(rows[0]["newest_recorded_at"])

    def _not_arrived(self, watermark: datetime) -> int:
        """Events that the report cannot include yet. Shown beside it, so old data is not presented as current."""
        return self.db.fetch("""SELECT count(*)::int AS total FROM outbox WHERE published_at IS NULL
                                OR date_trunc('milliseconds', (event->>'recorded_at')::timestamptz) > %s""", (watermark,))[0]["total"]


def _scope(principal: Principal, name: str) -> dict:
    if principal.role == ADMIN or (principal.role == FRAUD_REVIEWER and name == "fraud"):
        claims = {"role": "admin"}
    elif principal.role == REP and name != "fraud":
        claims = {"role": "branch", "branch_id": principal.branch_id}
    else:
        raise Forbidden("הדוח אינו פתוח לתפקיד הזה", role=principal.role)

    return claims


def _presented(definition: Report, row: dict) -> dict:
    labels = {**definition.dimensions, **definition.measures}

    return {label: format_ils(int(Decimal(str(row[name] or 0)))) if name in definition.amounts else row[name] for name, label in labels.items()}
