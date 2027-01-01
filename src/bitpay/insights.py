"""Explicit rules over usage, cost and service facts. They say whom to look at and why; they do not predict anything."""
from __future__ import annotations

from datetime import datetime

import psycopg

from .clock import israel_day
from .money import service_cost

USAGE_DROP, CHEAPER_PLAN, OPEN_CASE = "USAGE_DROP", "CHEAPER_PLAN", "OPEN_SERVICE_CASE"
CUSTOMER_REQUEST = "CUSTOMER_REQUEST"
DROP_RATIO_PERCENT = 50           # the last complete month is at most half of the month before it
MINIMUM_BASE_QUANTITY = 4         # smaller months are too noisy to call a drop
MINIMUM_SAVING_AGOROT = 500       # a smaller monthly difference does not justify an approach
COMPARISON_PERIODS = 3


def usage_by_period(conn: psycopg.Connection, customer_id: str, at: datetime) -> dict[str, dict[str, int]]:
    """product -> period -> units, for the last complete months that hold any recorded usage at all.

    A month without records for anyone means the data was not loaded, which is not the same as a customer who stopped.
    """
    periods = [row["billing_period"] for row in conn.execute(
        "SELECT DISTINCT billing_period FROM service_usage WHERE billing_period < %s ORDER BY 1 DESC LIMIT %s",
        (f"{israel_day(at):%Y-%m}", COMPARISON_PERIODS)).fetchall()]
    rows = conn.execute("""SELECT product_id, billing_period, sum(quantity)::int AS quantity FROM service_usage WHERE customer_id = %s AND billing_period = ANY(%s)
                           GROUP BY 1, 2""", (customer_id, periods)).fetchall()
    usage: dict[str, dict[str, int]] = {row["product_id"]: dict.fromkeys(sorted(periods), 0) for row in rows}

    for row in rows:
        usage[row["product_id"]][row["billing_period"]] = row["quantity"]

    return usage


def compare_plans(conn: psycopg.Connection, customer_id: str, product_id: str, quantity: int, at: datetime) -> dict | None:
    """Current plan against the valid package, at the SAME quantity. P01 is history only and is never compared."""
    current = conn.execute("""SELECT a.assignment_id, a.row_version, a.plan_id, p.monthly_fee_agorot, p.included_quantity, p.overage_unit_price_agorot, d.unit_price_agorot
                              FROM customer_products a JOIN pricing_plans p USING (plan_id) JOIN products d USING (product_id)
                              WHERE a.customer_id = %s AND a.product_id = %s AND d.offerable AND a.effective_from <= %s AND (a.effective_to IS NULL OR a.effective_to > %s)""",
                           (customer_id, product_id, at, at)).fetchone()
    package = conn.execute("""SELECT * FROM pricing_plans WHERE covered_product_id = %s AND active AND %s BETWEEN valid_from AND valid_to
                              ORDER BY monthly_fee_agorot LIMIT 1""", (product_id, israel_day(at))).fetchone()
    comparison = None

    if current is not None and package is not None:
        unit_price = current["overage_unit_price_agorot"] or current["unit_price_agorot"]
        current_cost = service_cost(quantity, current["monthly_fee_agorot"], current["included_quantity"], unit_price)
        proposed_cost = service_cost(quantity, package["monthly_fee_agorot"], package["included_quantity"], package["overage_unit_price_agorot"])
        comparison = {"assignment_id": current["assignment_id"], "assignment_version": current["row_version"], "current_plan_id": current["plan_id"],
                      "proposed_plan_id": package["plan_id"], "terms_version": package["terms_version"], "quantity": quantity, "current_cost_agorot": current_cost,
                      "proposed_cost_agorot": proposed_cost, "saving_agorot": current_cost - proposed_cost}

    return comparison


def triggered_rules(conn: psycopg.Connection, customer_id: str, at: datetime) -> list[dict]:
    """Every rule that fired, with its threshold, the compared months and the figures behind it."""
    fired: list[dict] = []
    cases = conn.execute("SELECT service_case_id, opened_at, subject FROM service_cases WHERE customer_id = %s AND resolved_at IS NULL", (customer_id,)).fetchall()

    if cases:
        fired.append({"rule": OPEN_CASE, "evidence_ids": [case["service_case_id"] for case in cases], "action": "טיפול בפנייה לפני כל הצעה מסחרית"})

    for product_id, by_period in sorted(usage_by_period(conn, customer_id, at).items()):
        periods = sorted(by_period)
        latest = by_period[periods[-1]]
        evidence = [f"USAGE-{customer_id}-{product_id}-{period}" for period in periods]
        comparison = compare_plans(conn, customer_id, product_id, latest, at)

        if len(periods) > 1 and by_period[periods[-2]] >= MINIMUM_BASE_QUANTITY and latest * 100 <= by_period[periods[-2]] * DROP_RATIO_PERCENT:
            fired.append({"rule": USAGE_DROP, "product_id": product_id, "usage": by_period, "threshold_percent": DROP_RATIO_PERCENT, "evidence_ids": evidence,
                          "action": "בירור צורך או בעיה עם הלקוח"})

        if comparison is not None and comparison["saving_agorot"] >= MINIMUM_SAVING_AGOROT:
            fired.append({"rule": CHEAPER_PLAN, "product_id": product_id, "usage": by_period, "threshold_agorot": MINIMUM_SAVING_AGOROT, "comparison": comparison,
                          "evidence_ids": evidence, "action": "השוואת עלות והצעת תוכנית"})

    return fired
