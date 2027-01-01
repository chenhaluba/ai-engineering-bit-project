"""Relations, product documents, rules and business metrics. All of it is read-only."""
from __future__ import annotations

from .. import clock, insights
from ..app import App
from ..identity import ADMIN, REP, Principal, authorize_customer


def get_customer_relations(app: App, principal: Principal, query_id: str, customer_id: str | None = None) -> dict:
    """One prepared question to the knowledge graph: pending_transfers, active_products, available_plans, offer_history, interactions, follow_ups, deposits_liquidity or blockers."""
    with app.db.transaction() as conn:
        subject = authorize_customer(conn, principal, customer_id)["customer_id"]
        at = clock.now(conn)

    return {"query_id": query_id, "customer_id": subject, "items": app.graph.ask(query_id, subject, at), "source": getattr(app.graph, "backend", "GRAPH")}


def search_product_documents(app: App, principal: Principal, question: str, product_id: str | None = None) -> dict:
    """Passages of valid product and policy documents with their sources, or an explicit refusal."""
    with app.db.transaction() as conn:
        at = clock.now(conn)

    return app.terms.search(question, at, product_id)


def get_customer_insights(app: App, principal: Principal, customer_id: str) -> dict:
    """Rules that fired for a customer, with thresholds, compared months and evidence. For representatives."""
    principal.require(REP, ADMIN)

    with app.db.transaction() as conn:
        authorize_customer(conn, principal, customer_id)
        fired = insights.triggered_rules(conn, customer_id, clock.now(conn))

    return {"customer_id": customer_id, "items": fired}


def get_business_metrics(app: App, principal: Principal, report: str) -> dict:
    """A report from the semantic layer, limited to this role, with its data time and the number of events it does not include yet.

    Names: operations, balances, fraud, offers, charges, services, limits, deposits."""
    return app.metrics.report(principal, report)


def product_catalog(app: App) -> dict:
    """Products, plans and deposit products that are valid now."""
    with app.db.transaction() as conn:
        day = clock.israel_day(clock.now(conn))
        products = conn.execute("""SELECT product_id, product_name, unit_price_agorot, terms_version FROM products WHERE active AND offerable AND %s BETWEEN valid_from AND valid_to
                                   ORDER BY product_id""", (day,)).fetchall()
        plans = conn.execute("""SELECT plan_id, covered_product_id, monthly_fee_agorot, included_quantity, overage_unit_price_agorot, pricing_plans.terms_version FROM pricing_plans
                                JOIN products ON product_id = covered_product_id WHERE pricing_plans.active AND offerable AND %s BETWEEN pricing_plans.valid_from AND pricing_plans.valid_to
                                ORDER BY plan_id""",
                             (day,)).fetchall()
        deposits = conn.execute("""SELECT deposit_product_id, product_name, term_days, annual_rate_bps, min_principal_agorot, max_principal_agorot, product_version FROM deposit_products
                                   WHERE active AND %s BETWEEN valid_from AND valid_to ORDER BY deposit_product_id""", (day,)).fetchall()

    return {"as_of": day.isoformat(), "currency": "ILS", "products": products, "plans": plans, "deposit_products": deposits}


TOOLS = (get_customer_relations, search_product_documents, get_customer_insights, get_business_metrics)
