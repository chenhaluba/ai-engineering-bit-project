"""One scripted run through the public tools that produces each of the six money operations once the rules allow it.

The same steps serve the tests, the notebook and the check with containers. Reviews are decided by a scripted reviewer,
so the run proves the flow and the accounting. It says nothing about how well the model detects fraud.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from . import clock
from .app import App
from .tools import registry

OPERATION_TYPES = ("TRANSFER", "WITHDRAWAL", "CARD_FUNDING", "DEPOSIT_OPEN", "DEPOSIT_REDEMPTION", "FEE_COLLECTION")
SENDERS, SENDER_OPENING = 4, 900_000
FIRST_DAY_AMOUNT, NEXT_DAY_AMOUNT = 100_000, 700_000  # the first 24-hour window, then the daily limit
FEE_RECIPIENT, FEE_CARD = "C002", "CARD-C002"
REVIEWER, MANAGER, REPRESENTATIVE, OWNER = "FRAUD1", "ADMIN1", "R001", "C001"
REVIEW_REASON = "תרחיש הדגמה: הבודק אישר לאחר בדיקה ידנית"
INVOICE_MONTH, MONTH_END, INVOICE_DUE = "2026-12", "2027-01-01T08:00:00+00:00", "2027-01-05T07:00:00+00:00"


@dataclass
class Scenario:
    app: App
    name: str = "demo"

    def run(self) -> dict[str, str]:
        """The id of one posted operation of every type. It needs the seeded database at its first day."""
        posted = {"TRANSFER": self.transfer(OWNER, FEE_RECIPIENT, 20_000), "WITHDRAWAL": self.withdrawal(30_000), "CARD_FUNDING": self.card_funding(15_000),
                  "DEPOSIT_OPEN": self.deposit(100_000)}
        self._pass_the_fee_threshold()
        self._do(FEE_RECIPIENT, "authorize_fee_collection", collection_method="CARD", card_id=FEE_CARD)
        self._do(MANAGER, "advance_exercise_clock", target=MONTH_END)
        self._do(MANAGER, "create_fee_invoices", business_month=INVOICE_MONTH)
        self._do(MANAGER, "advance_exercise_clock", target=INVOICE_DUE)
        self._do(MANAGER, "mature_deposits")

        return {**posted, **{kind: self._posted_id(kind) for kind in ("DEPOSIT_REDEMPTION", "FEE_COLLECTION")}}

    def transfer(self, sender: str, recipient: str, amount: int) -> str:
        draft = self._do(sender, "prepare_transfer", recipient_id=recipient, amount_agorot=amount, idempotency_key=self._key("transfer", sender, amount))
        self._decide(self._do(sender, "confirm_transfer", operation_id=draft["operation_id"], expected_row_version=draft["row_version"], approved_amount_agorot=amount))
        offered = next(waiting for waiting in self._do(recipient, "get_pending_incoming_transfers")["items"] if waiting["operation_id"] == draft["operation_id"])
        self._decide(self._do(recipient, "approve_incoming_transfer", operation_id=draft["operation_id"], fee_quote_version=offered["fee_quote_version"], approved_amount_agorot=amount))

        return draft["operation_id"]

    def withdrawal(self, amount: int) -> str:
        draft = self._do(OWNER, "prepare_withdrawal", amount_agorot=amount, idempotency_key=self._key("withdrawal", OWNER, amount))
        self._decide(self._do(OWNER, "confirm_withdrawal", operation_id=draft["operation_id"], expected_row_version=draft["row_version"], approved_amount_agorot=amount))

        return draft["operation_id"]

    def card_funding(self, amount: int) -> str:
        draft = self._do(OWNER, "prepare_card_funding", card_id=f"CARD-{OWNER}", amount_agorot=amount, idempotency_key=self._key("card", OWNER, amount))
        self._do(OWNER, "confirm_card_funding", operation_id=draft["operation_id"], expected_row_version=draft["row_version"], approved_amount_agorot=amount)

        return draft["operation_id"]

    def deposit(self, principal: int) -> str:
        offer = self._do(OWNER, "open_deposit", product_id="DP007", principal_agorot=principal, idempotency_key=self._key("deposit", OWNER, principal))
        self._do(REPRESENTATIVE, "approve_offer_by_rep", offer_id=offer["offer_id"], offer_version=offer["offer_version"], decision="APPROVED")
        self._do(OWNER, "accept_offer_by_customer", offer_id=offer["offer_id"], offer_version=offer["offer_version"])

        return self._posted_id("DEPOSIT_OPEN")

    def _pass_the_fee_threshold(self) -> None:
        """25,000 shekels received in one year, sent by several people within their own limits."""
        senders = [self._do(MANAGER, "create_test_customer", customer_name=f"שולח הדגמה {number}", branch_id="B001", opening_agorot=SENDER_OPENING,
                            idempotency_key=self._key("sender", number))["customer_id"] for number in range(1, SENDERS + 1)]

        for sender in senders:
            self.transfer(sender, FEE_RECIPIENT, FIRST_DAY_AMOUNT)

        with self.app.db.transaction() as conn:
            next_day = clock.now(conn) + timedelta(hours=25)

        self._do(MANAGER, "advance_exercise_clock", target=next_day.isoformat())

        for sender in senders:
            self.transfer(sender, FEE_RECIPIENT, NEXT_DAY_AMOUNT)

    def _decide(self, answer: dict) -> None:
        if answer["status"] == "REVIEW_REQUIRED":
            case = next(waiting for waiting in self._do(REVIEWER, "get_fraud_review_queue")["items"] if waiting["operation_id"] == answer["operation_id"])
            self._do(REVIEWER, "review_fraud_case", review_id=case["review_id"], decision="ALLOW", reason=REVIEW_REASON)

    def _do(self, user: str, tool: str, **arguments: object) -> dict:
        answer = registry.call(self.app, self.app.principal(user), tool, **arguments)

        if answer["status"] == "ERROR":
            raise RuntimeError(f"{tool} as {user}: {answer['error']} {answer['message']} {answer['details']}")

        return answer

    def _posted_id(self, operation_type: str) -> str:
        return self.app.db.fetch("""SELECT operation_id FROM operations WHERE operation_type = %s AND status = 'POSTED' ORDER BY posted_at DESC, operation_id LIMIT 1""",
                                 (operation_type,))[0]["operation_id"]

    def _key(self, *parts: object) -> str:
        return "-".join(str(part) for part in (self.name, *parts))
