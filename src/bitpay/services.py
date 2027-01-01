"""The other paid services (P02, P03) in the new profile: usage is recorded, and each month is billed once by its plan."""
from __future__ import annotations

from datetime import datetime, timezone

import psycopg

from . import clock, journal, ledger, operations
from .db import Database
from .errors import InvalidInput, NotEligible
from .identity import ADMIN, CUSTOMER, Principal
from .money import service_cost

SERVICE_CHARGE = "SERVICE_CHARGE"


class PaidServices:
    def __init__(self, db: Database):
        self.db = db

    def record_usage(self, principal: Principal, product_id: str, idempotency_key: str) -> dict:
        """One unit of a paid service. It is charged in the monthly bill, not here."""
        principal.require(CUSTOMER)

        with self.db.transaction() as conn:
            at = clock.now(conn)
            plan = conn.execute("""SELECT a.plan_id FROM customer_products a JOIN products p USING (product_id) WHERE a.customer_id = %s AND a.product_id = %s AND p.offerable
                                     AND a.effective_from <= %s AND (a.effective_to IS NULL OR a.effective_to > %s)""", (principal.customer_id, product_id, at, at)).fetchone()

            if plan is None:
                raise NotEligible("השירות אינו זמין; העברה בין לקוחות אינה שירות בתשלום", product_id=product_id)

            purchase_id = f"USE-{operations.fingerprint(principal.user_id, idempotency_key)[:32]}"
            row = conn.execute("""INSERT INTO service_usage (purchase_id, customer_id, product_id, plan_id, pricing_profile, purchased_at, billing_period, quantity)
                                  VALUES (%s, %s, %s, %s, 'BIT_P2P', %s, %s, 1) ON CONFLICT DO NOTHING RETURNING *""",
                               (purchase_id, principal.customer_id, product_id, plan["plan_id"], at, f"{at.astimezone(timezone.utc):%Y-%m}")).fetchone()

            if row is not None:
                journal.publish_entity(conn, principal, at, ("SERVICE_USAGE", purchase_id, 1), row)

        return {"status": "RECORDED", "usage_id": purchase_id, "product_id": product_id, "plan_id": plan["plan_id"]}

    def bill_month(self, principal: Principal, billing_period: str) -> list[dict]:
        """Monthly fee once, plus units above the quota. A bill that the balance cannot cover stays open."""
        principal.require(ADMIN)

        with self.db.transaction() as conn:
            at = clock.now(conn)

            if billing_period >= f"{at.astimezone(timezone.utc):%Y-%m}":
                raise InvalidInput("החודש עדיין לא הסתיים", billing_period=billing_period)

            start = datetime.strptime(billing_period, "%Y-%m").replace(tzinfo=timezone.utc)
            due = conn.execute("""SELECT a.customer_id, a.product_id, a.plan_id, p.monthly_fee_agorot, p.included_quantity,
                                    coalesce(p.overage_unit_price_agorot, d.unit_price_agorot) AS unit_price_agorot,
                                    (SELECT coalesce(sum(u.quantity), 0)::int FROM service_usage u WHERE u.customer_id = a.customer_id AND u.product_id = a.product_id
                                       AND u.billing_period = %(period)s AND u.pricing_profile = 'BIT_P2P') AS quantity
                                  FROM customer_products a JOIN pricing_plans p USING (plan_id) JOIN products d USING (product_id)
                                  WHERE d.offerable AND a.effective_from <= %(start)s AND (a.effective_to IS NULL OR a.effective_to > %(start)s)
                                  ORDER BY a.customer_id, a.product_id""", {"period": billing_period, "start": start}).fetchall()

            for usage in due:
                self._bill(conn, principal, usage, billing_period, at)

            return conn.execute("SELECT * FROM service_bills WHERE billing_period = %s ORDER BY customer_id, product_id", (billing_period,)).fetchall()

    def _bill(self, conn: psycopg.Connection, principal: Principal, usage: dict, billing_period: str, at: datetime) -> None:
        total = service_cost(usage["quantity"], usage["monthly_fee_agorot"], usage["included_quantity"], usage["unit_price_agorot"])
        bill_id = f"SBL-{usage['customer_id']}-{usage['product_id']}-{billing_period}"

        if total > 0:
            self._charge(conn, principal, {**usage, "bill_id": bill_id, "total": total}, billing_period, at)

    @staticmethod
    def _charge(conn: psycopg.Connection, principal: Principal, usage: dict, billing_period: str, at: datetime) -> None:
        customer_id, bill_id, total = usage["customer_id"], usage["bill_id"], usage["total"]
        ledger.lock_wallets(conn, customer_id)
        conn.execute("""INSERT INTO service_bills (service_bill_id, customer_id, product_id, plan_id, billing_period, quantity, total_agorot, status)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, 'OUTSTANDING') ON CONFLICT DO NOTHING""",
                     (bill_id, customer_id, usage["product_id"], usage["plan_id"], billing_period, usage["quantity"], total))
        bill = conn.execute("SELECT * FROM service_bills WHERE service_bill_id = %s FOR UPDATE", (bill_id,)).fetchone()

        if bill["status"] == "OUTSTANDING" and bill["total_agorot"] <= ledger.available(conn, customer_id, at):
            operation = operations.create(conn, principal, at, operation_id=f"OP-{bill_id}", operation_type=SERVICE_CHARGE, customer_id=customer_id,
                                          amount_agorot=bill["total_agorot"], idempotency_key=f"service:{bill_id}")
            operations.mark_posted(conn, principal, at, operation, [(ledger.wallet_of(customer_id), "SERVICE_DEBIT", -bill["total_agorot"]),
                                                                    (ledger.SYS_SERVICE_FEES, "SERVICE_REVENUE", bill["total_agorot"])])
            bill = conn.execute("UPDATE service_bills SET status = 'PAID', operation_id = %s WHERE service_bill_id = %s RETURNING *", (operation["operation_id"], bill_id)).fetchone()

        journal.publish_entity(conn, principal, at, ("SERVICE_BILL", bill_id, 2 if bill["status"] == "PAID" else 1), bill)
