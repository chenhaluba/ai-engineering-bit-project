"""The same business totals from the ledger, from the events and from the semantic layer, and their differences.

All amounts are whole agorot. A total that differs is reported; it is never corrected here.
"""
from __future__ import annotations

from ..db import Database
from .projection import Projection

TOTALS = ("posted_transfers", "posted_transfer_agorot", "withdrawal_agorot", "card_funding_agorot", "booked_agorot", "locked_deposit_agorot", "accrued_fee_agorot",
          "collected_fee_agorot", "operations", "ledger_lines")


def ledger_totals(db: Database) -> dict[str, int]:
    """One statement, so all totals have the same cutoff. A draft that its owner has not confirmed has no event yet, so it is not counted."""
    row = db.fetch("""SELECT
        count(*) FILTER (WHERE operation_type = 'TRANSFER' AND status = 'POSTED') AS posted_transfers,
        coalesce(sum(amount_agorot) FILTER (WHERE operation_type = 'TRANSFER' AND status = 'POSTED'), 0) AS posted_transfer_agorot,
        coalesce(sum(amount_agorot) FILTER (WHERE operation_type = 'WITHDRAWAL' AND status = 'POSTED'), 0) AS withdrawal_agorot,
        coalesce(sum(amount_agorot) FILTER (WHERE operation_type = 'CARD_FUNDING' AND status = 'POSTED'), 0) AS card_funding_agorot,
        (SELECT coalesce(sum(amount_agorot), 0) FROM ledger_entries WHERE starts_with(account_id, 'W-')) AS booked_agorot,
        (SELECT coalesce(sum(amount_agorot), 0) FROM ledger_entries WHERE starts_with(account_id, 'DEP-')) AS locked_deposit_agorot,
        (SELECT coalesce(sum(fee_agorot), 0) FROM fee_accruals) AS accrued_fee_agorot,
        (SELECT coalesce(sum(invoice_total_agorot), 0) FROM fee_invoices WHERE status = 'PAID') AS collected_fee_agorot,
        count(*) FILTER (WHERE status <> 'AWAITING_CONFIRMATION') AS operations, (SELECT count(*) FROM ledger_entries) AS ledger_lines FROM operations""")[0]

    return {name: int(row[name]) for name in TOTALS}


def event_totals(projection: Projection) -> dict[str, int]:
    """The totals of a projection built from events only, without reading any operational table."""
    def posted(operation_type: str) -> list[int]:
        return [event["amounts_agorot"]["principal"] for event in projection.operations.values() if event["operation_type"] == operation_type and event["status"] == "POSTED"]

    def on_accounts(prefix: str) -> int:
        return sum(line["amount_agorot"] for line in projection.ledger_lines.values() if line["account_id"].startswith(prefix))

    def records(entity_type: str) -> list[dict]:
        return [event["payload"] for (kind, _), event in projection.entities.items() if kind == entity_type]

    transfers = posted("TRANSFER")

    return {"posted_transfers": len(transfers), "posted_transfer_agorot": sum(transfers), "withdrawal_agorot": sum(posted("WITHDRAWAL")),
            "card_funding_agorot": sum(posted("CARD_FUNDING")), "booked_agorot": on_accounts("W-"), "locked_deposit_agorot": on_accounts("DEP-"),
            "accrued_fee_agorot": sum(accrual["fee_agorot"] for accrual in records("FEE_ACCRUAL")),
            "collected_fee_agorot": sum(invoice["invoice_total_agorot"] for invoice in records("FEE_INVOICE") if invoice["status"] == "PAID"),
            "operations": len(projection.operations), "ledger_lines": len(projection.ledger_lines)}


def differences(expected: dict[str, int], found: dict[str, int]) -> dict[str, dict[str, int]]:
    """Only the totals that both sides have and that differ. Empty means reconciled."""
    return {name: {"expected": expected[name], "found": found[name]} for name in expected if name in found and expected[name] != found[name]}
