"""Starting and deciding money operations. A `prepare` tool moves nothing. Each decision belongs to one person and one version."""
from __future__ import annotations

from ..app import App
from ..identity import Principal


def prepare_transfer(app: App, principal: Principal, recipient_id: str, amount_agorot: int, idempotency_key: str) -> dict:
    """Draft a transfer. Nothing is held or moved until the sender confirms."""
    return app.transfers.prepare(principal, recipient_id, amount_agorot, idempotency_key)


def confirm_transfer(app: App, principal: Principal, operation_id: str, expected_row_version: int, approved_amount_agorot: int) -> dict:
    """The sender confirms: a risk check, then a hold that waits for the recipient. The money does not move yet."""
    return app.transfers.confirm(principal, operation_id, expected_row_version, approved_amount_agorot)


def approve_incoming_transfer(app: App, principal: Principal, operation_id: str, fee_quote_version: int, approved_amount_agorot: int) -> dict:
    """The recipient approves the full amount and this exact fee quote."""
    return app.transfers.approve_incoming(principal, operation_id, fee_quote_version, approved_amount_agorot)


def reject_incoming_transfer(app: App, principal: Principal, operation_id: str) -> dict:
    """The recipient refuses. The hold is released and nothing is charged."""
    return app.transfers.reject(principal, operation_id)


def cancel_operation(app: App, principal: Principal, operation_id: str) -> dict:
    """The owner cancels a transfer or withdrawal that has not completed."""
    return app.cancel(principal, operation_id)


def request_payment(app: App, principal: Principal, payer_id: str, amount_agorot: int, idempotency_key: str, note: str = "") -> dict:
    """Ask another customer to pay. It charges and holds nothing."""
    return app.payment_requests.request(principal, payer_id, amount_agorot, idempotency_key, note)


def get_payment_requests(app: App, principal: Principal) -> dict:
    """Payment requests that wait for this payer."""
    return {"items": app.payment_requests.pending(principal)}


def approve_payment_request(app: App, principal: Principal, payment_request_id: str, approved_amount_agorot: int) -> dict:
    """The payer agrees to pay. The requester must still approve the incoming amount."""
    return app.payment_requests.approve(principal, payment_request_id, approved_amount_agorot)


def reject_payment_request(app: App, principal: Principal, payment_request_id: str) -> dict:
    """The payer refuses the request."""
    return app.payment_requests.reject(principal, payment_request_id)


def prepare_withdrawal(app: App, principal: Principal, amount_agorot: int, idempotency_key: str) -> dict:
    """Draft a withdrawal to a synthetic destination."""
    return app.withdrawals.prepare(principal, amount_agorot, idempotency_key)


def confirm_withdrawal(app: App, principal: Principal, operation_id: str, expected_row_version: int, approved_amount_agorot: int) -> dict:
    """The owner confirms. The model does not cover withdrawals, so a reviewer decides next."""
    return app.withdrawals.confirm(principal, operation_id, expected_row_version, approved_amount_agorot)


def prepare_card_funding(app: App, principal: Principal, card_id: str, amount_agorot: int, idempotency_key: str) -> dict:
    """Draft a charge of a simulated card in favour of the wallet."""
    return app.cards.prepare(principal, card_id, amount_agorot, idempotency_key)


def confirm_card_funding(app: App, principal: Principal, operation_id: str, expected_row_version: int, approved_amount_agorot: int) -> dict:
    """The owner confirms the charge. The wallet is credited only after the gateway confirmed it."""
    return app.cards.confirm(principal, operation_id, expected_row_version, approved_amount_agorot)


def reconcile_card_funding(app: App, principal: Principal, operation_id: str) -> dict:
    """Ask the gateway what happened to a charge whose answer was lost. It never charges again."""
    return app.cards.reconcile(principal, operation_id)


def redeem_deposit(app: App, principal: Principal, deposit_position_id: str) -> dict:
    """Return the principal and interest of a matured deposit to the wallet, once."""
    return app.deposits.redeem(principal, deposit_position_id)


def authorize_fee_collection(app: App, principal: Principal, collection_method: str, card_id: str | None = None) -> dict:
    """Choose how the monthly receipt fee is collected: BALANCE, or CARD with a card id."""
    return app.fees.authorize_collection(principal, collection_method, card_id)


def use_paid_service(app: App, principal: Principal, product_id: str, idempotency_key: str) -> dict:
    """Use one unit of a paid service, priced by the plan valid now."""
    return app.paid_services.record_usage(principal, product_id, idempotency_key)


TOOLS = (prepare_transfer, confirm_transfer, approve_incoming_transfer, reject_incoming_transfer, cancel_operation, request_payment, get_payment_requests, approve_payment_request,
         reject_payment_request, prepare_withdrawal, confirm_withdrawal, prepare_card_funding, confirm_card_funding, reconcile_card_funding, redeem_deposit, authorize_fee_collection,
         use_paid_service)
