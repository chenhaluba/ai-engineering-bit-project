"""Builds the Superset dashboards through its REST API and exports them without secrets. Adapted from my assignment 3.

Superset reads only Cube's SQL API. Each connection uses one Cube account, and Cube limits that account to its branch.
Charts only add up measures that the trays define; no business definition is written here.
"""
from __future__ import annotations

import io
import json
import zipfile
from dataclasses import dataclass
from urllib.parse import quote

import requests

from ..config import ROOT, setting
from . import stack

EXPORT_FILE = ROOT / "superset" / "export" / "dashboards.zip"
CUBE_SQL = "cube:15432/cube"  # the address inside the Compose network
BRANCHES = ("B001", "B002")
ACCOUNTS = {"all": ("report_admin", "CUBE_SQL_ADMIN_PASSWORD"), **{branch: (f"report_{branch.lower()}", f"CUBE_SQL_{branch}_PASSWORD") for branch in BRANCHES}}
SECRET_SETTINGS = ("CUBE_SQL_ADMIN_PASSWORD", "CUBE_SQL_B001_PASSWORD", "CUBE_SQL_B002_PASSWORD", "CUBE_API_SECRET", "SUPERSET_SECRET_KEY", "SUPERSET_ADMIN_PASSWORD",
                   "SUPERSET_BRANCH_PASSWORD")
SHEKELS = "SUM({0}) / 100.0"
FILTERS = (("חודש עסקי", "business_month"), ("סניף", "branch_id"), ("מצב", "status"))
NO_CACHE = -1


@dataclass(frozen=True)
class Dataset:
    """A tray at the grain that the charts need."""
    tray: str
    dimensions: tuple[str, ...]
    measures: tuple[str, ...]

    def sql(self) -> str:
        columns = [*self.dimensions, *(f"MEASURE({name}) AS {name}" for name in self.measures)]

        return f"SELECT {', '.join(columns)} FROM {self.tray} GROUP BY {', '.join(str(place) for place in range(1, len(self.dimensions) + 1))}"


@dataclass(frozen=True)
class Chart:
    title: str
    dataset: str
    groups: tuple[str, ...]
    metrics: dict[str, str]
    kind: str = "table"
    width: int = 6


DATASETS = {
    "freshness": Dataset("Freshness", ("newest_recorded_at", "newest_occurred_at"), ()),
    "payments": Dataset("PaymentsTray", ("business_month", "branch_id", "operation_type", "status", "pricing_profile"),
                        ("operations", "principal", "posted_transfers", "posted_transfer_agorot", "waiting", "rejected", "expired", "blocked", "withdrawal_agorot", "card_funding_agorot")),
    "payment details": Dataset("PaymentsTray", ("business_month", "branch_id", "operation_type", "status", "operation_id", "sender_id", "recipient_id"), ("principal",)),
    "balances": Dataset("BalanceTray", ("branch_id", "data_time"), ("wallets", "booked", "held", "available", "deposits")),
    "risk": Dataset("RiskTray", ("business_month", "branch_id", "record_type", "operation_type", "phase", "decision", "model_version", "review_status"),
                    ("assessments", "allowed", "reviewed", "blocked", "open_reviews")),
    "risk cases": Dataset("RiskTray", ("business_month", "branch_id", "record_type", "review_status", "operation_id", "opened_at", "resolved_at"), ("open_reviews",)),
    "offers": Dataset("OfferTray", ("business_month", "branch_id", "product_id", "trigger_rule", "status", "representative_id"), ("offers", "accepted", "declined")),
    "acceptance": Dataset("OfferTray", ("product_id",), ("accepted", "declined", "acceptance_rate")),
    "fees": Dataset("FeeTray", ("business_month", "branch_id", "record_type", "fee_policy_version", "status"), ("accrued_fee", "collected_fee", "open_invoices", "open_invoice_total")),
    "services": Dataset("BillingTray", ("business_month", "branch_id", "product_id", "status"), ("bills", "billed", "paid")),
    "limits": Dataset("ActivityLimitsTray", ("business_month", "branch_id", "customer_id", "limit_version"), ("sent", "received", "highest_monthly_use")),
    "deposits": Dataset("DepositTray", ("business_month", "branch_id", "deposit_product_id", "status", "matures_at"), ("deposits", "locked_principal", "expected_interest", "paid_interest")),
}

CHARTS = (
    Chart("זמן הנתונים", "freshness", ("newest_recorded_at",), {"זמן עסקי אחרון": "MAX(newest_occurred_at)"}, width=12),
    Chart("העברות שהושלמו לפי חודש (₪)", "payments", ("business_month",), {"קרן שהושלמה": SHEKELS.format("posted_transfer_agorot")}, "echarts_timeseries_bar"),
    Chart("העברות: הושלמו, ממתינות, נדחו, פגו ונחסמו", "payments", ("operation_type",),
          {"הושלמו": "SUM(posted_transfers)", "ממתינות": "SUM(waiting)", "נדחו": "SUM(rejected)", "פגו": "SUM(expired)", "נחסמו": "SUM(blocked)"}),
    Chart("פעולות לפי סוג, מצב ופרופיל", "payments", ("operation_type", "status", "pricing_profile"), {"פעולות": "SUM(operations)", "קרן (₪)": SHEKELS.format("principal")}),
    Chart("פירוט פעולות", "payment details", ("operation_id", "operation_type", "status", "sender_id", "recipient_id"), {"קרן (₪)": SHEKELS.format("principal")}),
    Chart("יתרות והחזקות בצילום הנוכחי (₪)", "balances", ("branch_id", "data_time"),
          {"רשום": SHEKELS.format("booked"), "שמור": SHEKELS.format("held"), "זמין": SHEKELS.format("available"), "נעול בפיקדון": SHEKELS.format("deposits")}),
    Chart("משיכות וטעינות כרטיס (₪)", "payments", ("business_month",), {"משיכות": SHEKELS.format("withdrawal_agorot"), "טעינות": SHEKELS.format("card_funding_agorot")}),
    Chart("החלטות סיכון לפי גרסת מודל", "risk", ("model_version", "operation_type", "phase"), {"הערכות": "SUM(assessments)", "המשך": "SUM(allowed)", "בדיקה": "SUM(reviewed)", "חסימה": "SUM(blocked)"}),
    Chart("תיקי בדיקה ומועד פתיחה", "risk cases", ("operation_id", "review_status", "opened_at", "resolved_at"), {"פתוחים": "SUM(open_reviews)"}),
    Chart("הצעות לפי מוצר, כלל ומצב", "offers", ("product_id", "trigger_rule", "status", "representative_id"), {"הצעות": "SUM(offers)"}),
    Chart("שיעור קבלה מתוך הצעות שהוכרעו", "acceptance", ("product_id",), {"התקבלו": "SUM(accepted)", "סורבו": "SUM(declined)", "שיעור": "MAX(acceptance_rate)"}),
    Chart("עמלות: צבירה בנפרד מגבייה (₪)", "fees", ("business_month", "record_type", "fee_policy_version"),
          {"נצבר": SHEKELS.format("accrued_fee"), "נגבה": SHEKELS.format("collected_fee"), "חשבונות פתוחים": "SUM(open_invoices)", "יתרה פתוחה": SHEKELS.format("open_invoice_total")}),
    Chart("ניצול מגבלות לפי לקוח (₪)", "limits", ("customer_id", "business_month", "limit_version"),
          {"נשלח": SHEKELS.format("sent"), "התקבל": SHEKELS.format("received"), "חלק מהמגבלה החודשית": "MAX(highest_monthly_use)"}),
    Chart("חיובי שירותים אחרים (₪)", "services", ("business_month", "product_id", "status"), {"חשבונות": "SUM(bills)", "חויב": SHEKELS.format("billed"), "שולם": SHEKELS.format("paid")}),
    Chart("פיקדונות: קרן, מועד וריבית (₪)", "deposits", ("deposit_product_id", "status", "matures_at"),
          {"פיקדונות": "SUM(deposits)", "קרן נעולה": SHEKELS.format("locked_principal"), "ריבית צפויה": SHEKELS.format("expected_interest"), "ריבית שנרשמה": SHEKELS.format("paid_interest")}),
)


class Superset:
    """Objects are found by name and updated, so a second run changes nothing."""

    def __init__(self) -> None:
        self.base = f"http://127.0.0.1:{setting('SUPERSET_PORT')}"
        self.http = requests.Session()
        token = self.call("POST", "/api/v1/security/login", json={"username": "admin", "password": setting("SUPERSET_ADMIN_PASSWORD"), "provider": "db"})["access_token"]
        self.http.headers.update({"Authorization": f"Bearer {token}", "Referer": self.base})
        self.http.headers["X-CSRFToken"] = self.call("GET", "/api/v1/security/csrf_token/")["result"]

    def raw(self, method: str, path: str, **arguments: object) -> requests.Response:
        return self.http.request(method, self.base + path, timeout=180, **arguments)

    def call(self, method: str, path: str, **arguments: object) -> dict:
        answer = self.raw(method, path, **arguments)

        if not answer.ok:  # the request may hold a password, so only the answer is reported
            raise RuntimeError(f"Superset {method} {path}: {answer.status_code} {answer.text[:800]}")

        return answer.json()

    def find(self, resource: str, field: str, name: str) -> int | None:
        rows = self.call("GET", f"/api/v1/{resource}/?q=(page_size:100)")["result"]

        return next((row["id"] for row in rows if row[field] == name), None)

    def save(self, resource: str, field: str, body: dict) -> int:
        found = self.find(resource, field, body[field])

        if found is None:
            found = self.call("POST", f"/api/v1/{resource}/", json=body)["id"]
        else:
            self.call("PUT", f"/api/v1/{resource}/{found}", json=body)

        return found

    def database(self, scope: str) -> int:
        account, password = ACCOUNTS[scope]
        address = f"postgresql+psycopg2://{account}:{quote(setting(password), safe='')}@{CUBE_SQL}"

        return self.save("database", "database_name", {"database_name": f"cube {scope}", "sqlalchemy_uri": address, "expose_in_sqllab": False, "cache_timeout": NO_CACHE,
                                                       "allow_dml": False, "allow_ctas": False, "allow_cvas": False, "allow_file_upload": False})

    def dataset(self, database: int, name: str, sql: str) -> int:
        found = self.find("dataset", "table_name", name)

        if found is None:
            found = self.call("POST", "/api/v1/dataset/", json={"database": database, "schema": "public", "table_name": name, "sql": sql})["id"]

        self.call("PUT", f"/api/v1/dataset/{found}", json={"sql": sql, "cache_timeout": NO_CACHE})

        return found

    def chart(self, title: str, definition: Chart, dataset: int, dashboard: int) -> int:
        metrics = [{"expressionType": "SQL", "sqlExpression": sql, "label": label} for label, sql in definition.metrics.items()]
        form = {"viz_type": definition.kind, "datasource": f"{dataset}__table", "query_mode": "aggregate", "groupby": list(definition.groups), "metrics": metrics, "row_limit": 1000}

        if definition.kind != "table":  # a bar chart has its category on the axis
            form.update({"x_axis": definition.groups[0], "groupby": [], "show_value": True, "x_axis_sort_asc": True})

        query = {"columns": list(definition.groups), "metrics": metrics, "row_limit": 1000}
        context = {"datasource": {"id": dataset, "type": "table"}, "force": False, "form_data": form, "queries": [query], "result_format": "json", "result_type": "full"}

        return self.save("chart", "slice_name", {"slice_name": title, "viz_type": definition.kind, "datasource_id": dataset, "datasource_type": "table", "params": json.dumps(form),
                                                 "query_context": json.dumps(context), "cache_timeout": NO_CACHE, "dashboards": [dashboard]})


def build(api: Superset) -> list[int]:
    """One dashboard for the manager and one for every branch. Returns their ids."""
    dashboards = [_dashboard(api, scope) for scope in ACCOUNTS]
    stack.compose("exec", "-T", "superset", "python", "/app/superset_roles.py", *BRANCHES)

    return dashboards


def _dashboard(api: Superset, scope: str) -> int:
    title = "ביט לעסק: כל הסניפים" if scope == "all" else f"ביט לעסק: סניף {scope}"
    dashboard = api.save("dashboard", "slug", {"dashboard_title": title, "slug": f"bitpay-{scope.lower()}", "published": True})
    database = api.database(scope)
    datasets = {name: api.dataset(database, f"{name} {scope}", definition.sql()) for name, definition in DATASETS.items()}
    placed = [(api.chart(f"{chart.title} · {scope}", chart, datasets[chart.dataset], dashboard), chart) for chart in CHARTS]
    api.call("PUT", f"/api/v1/dashboard/{dashboard}", json={"position_json": json.dumps(layout(placed)), "json_metadata": json.dumps(metadata(datasets["payments"]))})

    return dashboard


def layout(placed: list[tuple[int, Chart]]) -> dict:
    """Rows of up to twelve columns, in the order of CHARTS."""
    position: dict = {"DASHBOARD_VERSION_KEY": "v2", "ROOT_ID": {"type": "ROOT", "id": "ROOT_ID", "children": ["GRID_ID"]},
                      "GRID_ID": {"type": "GRID", "id": "GRID_ID", "children": [], "parents": ["ROOT_ID"]}}
    used, row = 12, ""

    for chart_id, chart in placed:
        if used + chart.width > 12:
            used, row = 0, f"ROW-{chart_id}"
            position["GRID_ID"]["children"].append(row)
            position[row] = {"type": "ROW", "id": row, "children": [], "parents": ["ROOT_ID", "GRID_ID"], "meta": {"background": "BACKGROUND_TRANSPARENT"}}

        cell = f"CHART-{chart_id}"
        position[row]["children"].append(cell)
        position[cell] = {"type": "CHART", "id": cell, "children": [], "parents": ["ROOT_ID", "GRID_ID", row],
                          "meta": {"chartId": chart_id, "sliceName": chart.title, "width": chart.width, "height": 50}}
        used += chart.width

    return position


def metadata(filtered_dataset: int) -> dict:
    """Filters for the period, the branch and the status. They narrow the view; the permission is enforced by Cube."""
    return {"native_filter_configuration": [
        {"id": f"NATIVE_FILTER-{column}", "name": title, "filterType": "filter_select", "type": "NATIVE_FILTER", "description": "", "cascadeParentIds": [],
         "targets": [{"datasetId": filtered_dataset, "column": {"name": column}}], "scope": {"rootPath": ["ROOT_ID"], "excluded": []},
         "controlValues": {"multiSelect": True, "enableEmptyFilter": False, "defaultToFirstItem": False, "inverseSelection": False, "searchAllOptions": False},
         "defaultDataMask": {"filterState": {}, "extraFormData": {}}} for title, column in FILTERS]}


def export(api: Superset, dashboards: list[int]) -> list[str]:
    """Superset's own importable archive. Nothing is written if any local secret appears in it."""
    answer = api.raw("GET", f"/api/v1/dashboard/export/?q=!({','.join(map(str, dashboards))})")
    answer.raise_for_status()

    with zipfile.ZipFile(io.BytesIO(answer.content)) as archive:
        names = archive.namelist()
        leaking = leaks({name: archive.read(name) for name in names}, [setting(name) for name in SECRET_SETTINGS])

    if leaking:
        raise RuntimeError(f"the export holds a secret in {leaking}; nothing was written")

    EXPORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    EXPORT_FILE.write_bytes(answer.content)

    return names


def leaks(files: dict[str, bytes], secrets: list[str]) -> list[str]:
    return [name for name, content in files.items() if any(secret.encode("utf-8") in content for secret in secrets)]
