"""Load the supplied course data once: people, catalogs, opening balances, and three months of history in time order.

History keeps the prices it was charged at (profile LEGACY_SERVICE_LAB). A historical transfer carries its old fee through the
linked P01 purchase, so the fee is charged once and never again under the new policy.
"""
from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path

import psycopg

from . import clock, journal, ledger, operations
from .config import DATA_DIR
from .db import Database
from .identity import ADMIN, CUSTOMER, FRAUD_REVIEWER, REP, Principal
from .money import ils_to_agorot

LOADER = Principal("SEED", ADMIN, correlation_id="COR-SEED")
BASE, EXTENSION = DATA_DIR / "base_data", DATA_DIR / "data_extension"
REVIEWER_USER, ADMIN_USER = "FRAUD1", "ADMIN1"
TRANSFER_PRODUCT = "P01"


def read_csv(path: Path) -> list[dict[str, str | None]]:
    """Empty cells are missing facts, so they become None and never zero."""
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return [{name: cell if cell != "" else None for name, cell in row.items()} for row in csv.DictReader(handle)]


def _time(cell: str | None) -> datetime | None:
    return None if cell is None else datetime.fromisoformat(cell)


def _flag(cell: str | None) -> bool | None:
    return None if cell is None else cell.lower() == "true"


def _ils(cell: str | None) -> int | None:
    return None if cell is None else ils_to_agorot(cell)


def _insert(conn: psycopg.Connection, table: str, rows: list[dict]) -> None:
    names = list(rows[0])
    places = ", ".join(f"%({name})s" for name in names)

    with conn.cursor() as cursor:
        cursor.executemany(f"INSERT INTO {table} ({', '.join(names)}) VALUES ({places})", rows)


def _pick(rows: list[dict], *names: str, **renamed: str) -> list[dict]:
    """Copy columns of the same name; `target=source` renames one."""
    return [{**{name: row[name] for name in names}, **{target: row[source] for target, source in renamed.items()}} for row in rows]


def load(db: Database) -> bool:
    """Everything in one transaction. A loaded database is left as it is."""
    db.create_schema()

    with db.transaction() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('seed', 0))")
        empty = conn.execute("SELECT NOT EXISTS (SELECT 1 FROM exercise_clock) AS empty").fetchone()["empty"]

        if empty:
            conn.execute("INSERT INTO exercise_clock (instant) VALUES (%s)", (clock.SCENARIO_START,))
            _load_people(conn)
            _load_catalog(conn)
            _load_policies(conn)
            _load_accounts(conn)
            _load_history(conn)
            _publish_records(conn)

    return empty


def _load_people(conn: psycopg.Connection) -> None:
    _insert(conn, "branches", _pick(read_csv(BASE / "branches.csv"), "branch_id", "branch_name", "manager_id"))
    retention = {row["representative_id"]: int(row["routing_priority"]) for row in read_csv(BASE / "retention_representatives.csv") if _flag(row["active"])}
    representatives = [{**row, "active": _flag(row["active"]), "is_retention": row["representative_id"] in retention,
                        "routing_priority": retention.get(row["representative_id"])}
                       for row in _pick(read_csv(BASE / "service_representatives.csv"), "representative_id", "representative_name", "branch_id", "active")]
    _insert(conn, "representatives", representatives)
    customers = [{**row, "marketing_consent": _flag(row["marketing_consent"])} for row in _pick(
        read_csv(BASE / "customers.csv"), "customer_id", "customer_name", "branch_id", "assigned_representative_id", "account_status", "marketing_consent",
        "marketing_consent_recorded_at", "commitment_preference", "declared_preference_text")]
    _insert(conn, "customers", customers)
    _load_users(conn, customers, representatives)
    _insert(conn, "liquidity_preferences", [{**row, "allow_locked_deposit": _flag(row["allow_locked_deposit"])} for row in _pick(
        read_csv(EXTENSION / "liquidity_preferences.csv"), "customer_id", "preference_version", "recorded_at", "minimum_liquid_balance_agorot", "allow_locked_deposit",
        "max_lock_days", "known_upcoming_obligation_agorot", "known_obligation_due_at", statement="statement_he")])
    _insert(conn, "device_contact_snapshots", _pick(
        read_csv(EXTENSION / "device_contact_snapshots.csv"), "customer_id", "phone_contacts_count", snapshot_id="phone_contacts_snapshot_id", status="phone_contacts_status",
        source="phone_contacts_source", observed_at="phone_contacts_observed_at", available_at="phone_contacts_available_at"))


def _load_users(conn: psycopg.Connection, customers: list[dict], representatives: list[dict]) -> None:
    """One login per customer and representative, one reviewer and one manager. Passwords are set separately."""
    users = [(row["customer_id"], CUSTOMER, row["customer_id"], None, row["branch_id"]) for row in customers]
    users += [(row["representative_id"], REP, None, row["representative_id"], row["branch_id"]) for row in representatives]
    users += [(REVIEWER_USER, FRAUD_REVIEWER, None, None, None), (ADMIN_USER, ADMIN, None, None, None)]
    _insert(conn, "app_users", [dict(zip(("user_id", "role", "customer_id", "representative_id", "branch_id"), user)) for user in users])


def _load_catalog(conn: psycopg.Connection) -> None:
    _insert(conn, "products", [{"product_id": row["product_id"], "product_name": row["product_name"], "unit_price_agorot": _ils(row["unit_price_ils"]),
                                "catalog_version": row["catalog_version"], "terms_version": row["terms_version"], "valid_from": row["valid_from"], "valid_to": row["valid_to"],
                                "active": _flag(row["active"]), "offerable": row["product_id"] != TRANSFER_PRODUCT} for row in read_csv(BASE / "products.csv")])
    _insert(conn, "pricing_plans", [{"plan_id": row["plan_id"], "plan_name": row["plan_name"], "pricing_mode": row["pricing_mode"], "covered_product_id": row["covered_product_id"],
                                     "monthly_fee_agorot": _ils(row["monthly_fee_ils"]), "included_quantity": int(row["included_quantity"]),
                                     "overage_unit_price_agorot": _ils(row["overage_unit_price_ils"]), "catalog_version": row["catalog_version"], "terms_version": row["terms_version"],
                                     "valid_from": row["valid_from"], "valid_to": row["valid_to"], "active": _flag(row["active"])} for row in read_csv(BASE / "pricing_plans.csv")])
    _insert(conn, "customer_products", _pick(read_csv(BASE / "customer_products.csv"), "assignment_id", "customer_id", "product_id", "plan_id", "effective_from", "effective_to", "row_version"))
    _insert(conn, "deposit_products", [{**row, "active": _flag(row["active"])} for row in _pick(
        read_csv(EXTENSION / "deposit_products.csv"), "deposit_product_id", "product_version", "product_name", "term_days", "annual_rate_bps", "min_principal_agorot",
        "max_principal_agorot", "valid_from", "valid_to", "active")])
    _insert(conn, "billing_history_report", [{"billing_id": row["billing_id"], "customer_id": row["customer_id"], "product_id": row["product_id"], "billing_period": row["billing_period"],
                                              "quantity": int(row["quantity"]), "total_charge_agorot": _ils(row["total_charge_ils"])} for row in read_csv(BASE / "billing_history.csv")])


def _load_policies(conn: psycopg.Connection) -> None:
    _insert(conn, "fee_policies", _pick(
        read_csv(EXTENSION / "fee_policy_versions.csv"), "fee_policy_version", "effective_from", "effective_to", "recipient_fee_rate", "collection_local_time", "verification_status",
        "source_url", free_threshold_agorot="recipient_annual_free_threshold_agorot", collection_day="collection_day_of_month"))
    _insert(conn, "activity_limits", _pick(
        read_csv(EXTENSION / "activity_limit_versions.csv"), "activity_limit_version", "effective_from", "effective_to", daily_send_agorot="daily_send_limit_agorot",
        monthly_send_agorot="monthly_send_limit_agorot", first_window_hours="first_posted_window_hours", first_window_agorot="first_posted_window_limit_agorot",
        annual_receive_agorot="annual_receive_limit_agorot", max_total_funds_agorot="max_total_funds_agorot"))


def _load_accounts(conn: psycopg.Connection) -> None:
    openings = read_csv(EXTENSION / "wallet_opening_balances.csv")
    _insert(conn, "wallets", _pick(openings, "wallet_id", "customer_id", "opened_at"))
    accounts = [{"account_id": account, "account_kind": "SYSTEM", "customer_id": None} for account in ledger.SYSTEM_ACCOUNTS]

    for row in openings:
        accounts += [{"account_id": row["wallet_id"], "account_kind": "WALLET", "customer_id": row["customer_id"]},
                     {"account_id": ledger.deposit_account_of(row["customer_id"]), "account_kind": "DEPOSIT", "customer_id": row["customer_id"]}]

    _insert(conn, "accounts", accounts)
    _insert(conn, "cards", _pick(read_csv(EXTENSION / "synthetic_cards.csv"), "card_id", "customer_id", "card_token", "status", "credit_limit_agorot", "used_credit_agorot",
                                 "held_credit_agorot", "row_version"))


# ------------------------------------------------------------------ history

def _load_history(conn: psycopg.Connection) -> None:
    """Openings, service charges and transfers, each posted at its original time."""
    steps = [(_time(row["opened_at"]), 0, _post_opening, row) for row in read_csv(EXTENSION / "wallet_opening_balances.csv")]
    steps += [(_time(row["purchased_at"]), 1, _post_purchase, row) for row in read_csv(BASE / "purchases.csv")]
    steps += [(_time(row["posted_at"]), 2, _post_transfer, row) for row in read_csv(EXTENSION / "payment_history.csv")]

    for at, _, post, row in sorted(steps, key=lambda step: step[:2]):
        post(conn, row, at)


def _post_legacy(conn: psycopg.Connection, at: datetime, lines: list[ledger.Line], **columns: object) -> None:
    operation = operations.create(conn, LOADER, at, pricing_profile=operations.LEGACY, **columns)
    operations.mark_posted(conn, LOADER, at, operation, lines)


def _post_opening(conn: psycopg.Connection, row: dict, at: datetime) -> None:
    amount = int(row["opening_balance_agorot"])
    _post_legacy(conn, at, [(ledger.SYS_FUNDING, "OPENING_DEBIT", -amount), (row["wallet_id"], "OPENING_CREDIT", amount)], operation_id=f"OP-{row['opening_id']}",
                 operation_type="WALLET_OPENING", customer_id=row["customer_id"], amount_agorot=amount, idempotency_key=f"import:{row['opening_id']}")


def _post_purchase(conn: psycopg.Connection, row: dict, at: datetime) -> None:
    charge = _ils(row["total_amount_ils"])
    _post_legacy(conn, at, [(ledger.wallet_of(row["customer_id"]), "SERVICE_DEBIT", -charge), (ledger.SYS_SERVICE_FEES, "SERVICE_REVENUE", charge)],
                 operation_id=row["operation_id"], operation_type="SERVICE_CHARGE", customer_id=row["customer_id"], amount_agorot=charge, idempotency_key=row["idempotency_key"])
    usage = {"purchase_id": row["purchase_id"], "customer_id": row["customer_id"], "product_id": row["product_id"], "plan_id": row["plan_id"],
             "pricing_profile": operations.LEGACY, "purchased_at": at, "billing_period": row["billing_period"], "quantity": int(row["quantity"]), "charged_agorot": charge,
             "operation_id": row["operation_id"]}
    _insert(conn, "service_usage", [usage])
    journal.publish_entity(conn, LOADER, at, ("SERVICE_USAGE", row["purchase_id"], 1), usage)


def _post_transfer(conn: psycopg.Connection, row: dict, at: datetime) -> None:
    """Principal only: the fee was already posted by the linked P01 purchase."""
    operation_id, amount = f"OP-{row['transaction_id']}", int(row["amount_agorot"])
    _post_legacy(conn, at, [(row["sender_wallet_id"], "PRINCIPAL_DEBIT", -amount), (row["receiver_wallet_id"], "PRINCIPAL_CREDIT", amount)], operation_id=operation_id,
                 operation_type="TRANSFER", customer_id=row["sender_customer_id"], counterparty_customer_id=row["receiver_customer_id"], amount_agorot=amount,
                 created_at=_time(row["initiated_at"]), idempotency_key=row["idempotency_key"])
    conn.execute("INSERT INTO transfer_details (operation_id, historical_fee_agorot, historical_service_purchase_id) VALUES (%s, %s, %s)",
                 (operation_id, int(row["historical_fee_agorot"]), row["service_purchase_id"]))


def _publish_records(conn: psycopg.Connection) -> None:
    """Service case and the customer and plan records that the analytics trays need."""
    _insert(conn, "service_cases", [{**row, "requires_resolution_before_marketing": _flag(row["requires_resolution_before_marketing"])} for row in _pick(
        read_csv(BASE / "service_cases.csv"), "service_case_id", "customer_id", "assigned_representative_id", "case_type", "status", "subject", "opened_at", "resolved_at",
        "requires_resolution_before_marketing")])
    recorded = {"CUSTOMER": ("customers", "customer_id", "marketing_consent_recorded_at"), "CUSTOMER_PRODUCT": ("customer_products", "assignment_id", "effective_from"),
                "SERVICE_CASE": ("service_cases", "service_case_id", "opened_at"), "DEVICE_CONTACTS": ("device_contact_snapshots", "snapshot_id", "available_at"),
                "ACTIVITY_LIMITS": ("activity_limits", "activity_limit_version", "effective_from")}

    for entity_type, (table, key, time_column) in recorded.items():
        for row in conn.execute(f"SELECT * FROM {table} ORDER BY {key}").fetchall():
            journal.publish_entity(conn, LOADER, row[time_column], (entity_type, row[key], row.get("row_version", 1)), row)
