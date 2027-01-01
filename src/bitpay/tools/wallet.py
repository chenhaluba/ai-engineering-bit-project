"""Reading a wallet, and the state of one operation."""
from __future__ import annotations

from ..app import App
from ..errors import NeedsInformation
from ..identity import Principal


def get_balance(app: App, principal: Principal, customer_id: str | None = None) -> dict:
    """Booked, held and available balance, with deposits and expected interest shown apart."""
    return app.queries.balance(principal, customer_id)


def get_activity_room(app: App, principal: Principal, customer_id: str | None = None) -> dict:
    """What is left in each activity limit."""
    return app.queries.room(principal, customer_id)


def get_transactions(app: App, principal: Principal, customer_id: str | None = None, limit: int = 50) -> dict:
    """Completed movements and unfinished or refused attempts, each operation once."""
    return {"items": app.queries.transactions(principal, customer_id, limit)}


def get_pending_incoming_transfers(app: App, principal: Principal) -> dict:
    """Transfers that wait for this recipient, each with its current fee quote."""
    waiting = app.queries.pending_incoming(principal)

    return {"items": [app.transfers.show(principal, operation_id) for operation_id in waiting]}


def get_operation_status(app: App, principal: Principal, operation_id: str) -> dict:
    """The stored state of one operation now, and a plain explanation of it."""
    return app.queries.status(principal, operation_id)


def explain_operation(app: App, principal: Principal, operation_id: str | None = None) -> dict:
    """Explain one operation, or the last one this user handled, from the stored record."""
    subject = operation_id or app.memory.recall(principal)["last_operation_id"]

    if subject is None:
        raise NeedsInformation("על איזו פעולה לשאול? לא נמצאה פעולה אחרונה")

    return app.queries.status(principal, subject)


def get_funding_sources(app: App, principal: Principal, amount_agorot: int) -> dict:
    """Wallet, card and deposit sources for an amount, each once, and the gap to fill."""
    return app.queries.funding_sources(principal, amount_agorot)


def get_deposits(app: App, principal: Principal, customer_id: str | None = None) -> dict:
    """Deposits with locked principal, maturity time, and expected or paid interest."""
    return {"items": app.queries.deposits(principal, customer_id)}


TOOLS = (get_balance, get_activity_room, get_transactions, get_pending_incoming_transfers, get_operation_status, explain_operation, get_funding_sources, get_deposits)
