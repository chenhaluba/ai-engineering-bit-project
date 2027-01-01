"""Offers, customer contact, risk review and the manager's jobs."""
from __future__ import annotations

from datetime import datetime

from ..app import App
from ..errors import InvalidInput
from ..identity import Principal


def _moment(text: str) -> datetime:
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as problem:
        raise InvalidInput("נדרש זמן בתבנית ISO-8601") from problem

    if moment.tzinfo is None:
        raise InvalidInput("נדרש זמן עם אזור זמן")

    return moment


def prepare_offer(app: App, principal: Principal, customer_id: str, product_id: str, idempotency_key: str, principal_agorot: int | None = None, new_reason: str | None = None) -> dict:
    """A representative's draft: a service plan, or a deposit when principal_agorot is given. It waits for a representative's approval."""
    return (app.offers.prepare_service(principal, customer_id, product_id, idempotency_key, new_reason) if principal_agorot is None
            else app.offers.prepare_deposit(principal, customer_id, product_id, principal_agorot, idempotency_key, new_reason))


def open_deposit(app: App, principal: Principal, product_id: str, principal_agorot: int, idempotency_key: str) -> dict:
    """The customer asks for a deposit. It opens only after a representative approves and the customer accepts the same version."""
    return app.offers.prepare_deposit(principal, principal.customer_id, product_id, principal_agorot, idempotency_key)


def get_offers(app: App, principal: Principal, customer_id: str | None = None) -> dict:
    """Offers this user may see, with their terms, calculation and sources."""
    return {"items": app.offers.visible(principal, customer_id)}


def approve_offer_by_rep(app: App, principal: Principal, offer_id: str, offer_version: int, decision: str, reason: str | None = None) -> dict:
    """The representative's APPROVED or REJECTED on one version of a draft."""
    return app.offers.decide_as_rep(principal, offer_id, offer_version, decision, reason)


def accept_offer_by_customer(app: App, principal: Principal, offer_id: str, offer_version: int) -> dict:
    """The customer accepts the version that the representative approved."""
    return app.offers.accept(principal, offer_id, offer_version)


def decline_offer(app: App, principal: Principal, offer_id: str, offer_version: int, reason: str | None = None, follow_up_permission: str | None = None) -> dict:
    """The customer declines. follow_up_permission is ALLOWED, DENIED or UNKNOWN; without it the earlier choice stays."""
    return app.offers.decline(principal, offer_id, offer_version, reason, follow_up_permission)


def update_liquidity_preferences(app: App, principal: Principal, allow_locked_deposit: bool, minimum_liquid_balance_agorot: int, max_lock_days: int,
                                 known_upcoming_obligation_agorot: int, known_obligation_due_at: str | None = None, obligation_operation_id: str | None = None) -> dict:
    """The customer's own answers about locking money. Zero means no known expense. Name the operation that already holds the money for the expense, if there is one."""
    return app.relationship.update_liquidity(principal, {
        "allow_locked_deposit": allow_locked_deposit, "minimum_liquid_balance_agorot": minimum_liquid_balance_agorot, "max_lock_days": max_lock_days,
        "known_upcoming_obligation_agorot": known_upcoming_obligation_agorot,
        "known_obligation_due_at": _moment(known_obligation_due_at) if known_obligation_due_at else None, "obligation_operation_id": obligation_operation_id})


def set_contact_permission(app: App, principal: Principal, follow_up_permission: str, do_not_contact: bool, marketing_consent: bool) -> dict:
    """The customer's own contact choices."""
    return app.relationship.set_contact_permission(principal, follow_up_permission, do_not_contact, marketing_consent)


def get_customers(app: App, principal: Principal) -> dict:
    """Customers of this representative's branch, with open service cases."""
    return {"items": app.relationship.customers(principal)}


def record_interaction(app: App, principal: Principal, customer_id: str, purpose: str, channel: str, summary: str, idempotency_key: str, follow_up_due_at: str | None = None,
                       related_offer_id: str | None = None) -> dict:
    """Write down a simulated conversation. It never contacts anyone."""
    contact = {"purpose": purpose, "channel": channel, "summary": summary, "related_offer_id": related_offer_id, "follow_up_due_at": _moment(follow_up_due_at) if follow_up_due_at else None}

    return app.relationship.record_interaction(principal, customer_id, contact, idempotency_key)


def get_follow_ups(app: App, principal: Principal) -> dict:
    """Open follow-up tasks of the branch."""
    return {"items": app.relationship.tasks(principal)}


def update_follow_up(app: App, principal: Principal, follow_up_id: str, expected_row_version: int, status: str, outcome: str | None = None) -> dict:
    """Close a task as DONE with an outcome, or as CANCELLED."""
    return app.relationship.update_follow_up(principal, follow_up_id, expected_row_version, status, outcome)


def resolve_service_case(app: App, principal: Principal, service_case_id: str, summary: str) -> dict:
    """Close a service case after it was handled."""
    return app.relationship.resolve_service_case(principal, service_case_id, summary)


def get_fraud_review_queue(app: App, principal: Principal) -> dict:
    """Open review cases with features, versions and expiry. A withdrawal has no score."""
    return {"items": app.review_queue(principal)}


def review_fraud_case(app: App, principal: Principal, review_id: str, decision: str, reason: str) -> dict:
    """A reviewer's ALLOW or BLOCK with a reason. It never replaces the recipient's or the owner's consent."""
    return app.review(principal, review_id, decision, reason)


def create_test_customer(app: App, principal: Principal, customer_name: str, branch_id: str, opening_agorot: int, idempotency_key: str) -> dict:
    """Manager only: a synthetic customer with an opening balance."""
    return app.administration.create_test_customer(principal, customer_name, branch_id, opening_agorot, idempotency_key)


def advance_exercise_clock(app: App, principal: Principal, target: str) -> dict:
    """Manager only: move the exercise clock forward and run the work that became due."""
    return app.advance_clock(principal, _moment(target))


def mature_deposits(app: App, principal: Principal) -> dict:
    """Manager only: redeem every deposit that matured by the exercise clock."""
    return {"items": app.deposits.mature_due(principal)}


def bill_paid_services(app: App, principal: Principal, billing_period: str) -> dict:
    """Manager only: bill one month (YYYY-MM) of the additional paid services, once."""
    return {"items": app.paid_services.bill_month(principal, billing_period)}


def create_fee_invoices(app: App, principal: Principal, business_month: str) -> dict:
    """Manager only: one fee invoice per recipient for a finished month (YYYY-MM)."""
    return {"items": app.invoice_month(principal, business_month)}


def get_system_overview(app: App, principal: Principal) -> dict:
    """Manager only: operations by state, users and waiting events."""
    return app.administration.overview(principal)


TOOLS = (prepare_offer, open_deposit, get_offers, approve_offer_by_rep, accept_offer_by_customer, decline_offer, update_liquidity_preferences, set_contact_permission, get_customers,
         record_interaction, get_follow_ups, update_follow_up, resolve_service_case, get_fraud_review_queue, review_fraud_case, create_test_customer, advance_exercise_clock, mature_deposits,
         bill_paid_services, create_fee_invoices, get_system_overview)
