"""Families 16 and 27-29: reviewer decisions, withdrawals, races between debits, and the simulated card."""
from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from conftest import ILS, Bank, ScriptedRisk
from test_01_transfers import outcomes

from bitpay import ledger
from bitpay.errors import Forbidden, InsufficientFunds, InvalidInput, LimitExceeded, StaleVersion


def withdraw(bank, customer, amount):
    draft = bank.app.withdrawals.prepare(bank.user(customer), amount, uuid4().hex)

    return bank.app.withdrawals.confirm(bank.user(customer), draft["operation_id"], draft["row_version"], amount)


def review_of(bank, operation_id):
    return bank.db.fetch("SELECT review_id FROM fraud_reviews WHERE operation_id = %s ORDER BY created_at DESC LIMIT 1", (operation_id,))[0]["review_id"]


def decide(bank, operation_id, decision="ALLOW", reason="נבדק"):
    return bank.app.review(bank.user("FRAUD1"), review_of(bank, operation_id), decision, reason)


def status_of(bank, operation_id):
    return bank.db.fetch("SELECT status FROM operations WHERE operation_id = %s", (operation_id,))[0]["status"]


def system_balance(bank, account):
    with bank.db.transaction() as conn:
        return ledger.account_balance(conn, account)


# ---------------------------------------------------------------- 16. reviewer and consent

def test_f16_reviewer_allow_still_waits_for_the_recipient(db):
    bank = Bank(db, ScriptedRisk("REVIEW"))
    waiting = bank.send("C001", "C002", 200 * ILS)

    assert (waiting["status"], decide(bank, waiting["operation_id"])["status"]) == ("REVIEW_REQUIRED", "PENDING_RECIPIENT")


def test_f16_review_after_recipient_consent_posts_on_allow(db):
    bank = Bank(db, ScriptedRisk("ALLOW", "REVIEW"))
    waiting = bank.transfer("C001", "C002", 200 * ILS)

    assert (waiting["status"], decide(bank, waiting["operation_id"])["status"]) == ("REVIEW_REQUIRED", "POSTED")


def test_f16_review_does_not_extend_the_hold(db):
    bank = Bank(db, ScriptedRisk("ALLOW", "REVIEW"))
    waiting = bank.send("C001", "C002", 200 * ILS)
    approved = bank.approve("C002", waiting["operation_id"])

    assert approved["expires_at"] == waiting["expires_at"]


def test_f16_decision_after_expiry_posts_nothing(db):
    bank = Bank(db, ScriptedRisk("ALLOW", "REVIEW"))
    before, waiting = bank.booked("C002"), bank.transfer("C001", "C002", 200 * ILS)
    bank.move_clock(timedelta(hours=24))

    assert (decide(bank, waiting["operation_id"])["status"], bank.booked("C002")) == ("EXPIRED", before)


def test_f16_decision_needs_a_reason(db):
    bank = Bank(db, ScriptedRisk("REVIEW"))
    waiting = bank.send("C001", "C002", 200 * ILS)

    with pytest.raises(InvalidInput):
        decide(bank, waiting["operation_id"], reason=" ")


@pytest.mark.parametrize("user_id", ["C001", "R001", "ADMIN1"])
def test_f16_only_a_reviewer_decides(db, user_id):
    bank = Bank(db, ScriptedRisk("REVIEW"))
    waiting = bank.send("C001", "C002", 200 * ILS)

    with pytest.raises(Forbidden):
        bank.app.review(bank.user(user_id), review_of(bank, waiting["operation_id"]), "ALLOW", "x")


# ---------------------------------------------------------------- 27. withdrawal

def test_f27_withdrawal_waits_for_review_with_money_held(bank):
    before = bank.booked("C001")
    waiting = withdraw(bank, "C001", 500 * ILS)

    assert (waiting["status"], bank.booked("C001"), bank.available("C001")) == ("REVIEW_REQUIRED", before, before - 500 * ILS)


def test_f27_withdrawal_has_no_invented_score(bank):
    withdraw(bank, "C001", 500 * ILS)
    row = bank.db.fetch("SELECT model_score, model_version, feature_snapshot, decision, reason_codes FROM fraud_risk_assessments")[0]

    assert row == {"model_score": None, "model_version": None, "feature_snapshot": None, "decision": "REVIEW", "reason_codes": ["UNSUPPORTED_OPERATION"]}


def test_f27_allowed_withdrawal_posts_against_the_external_account(bank):
    before, waiting = bank.booked("C001"), withdraw(bank, "C001", 500 * ILS)
    done = decide(bank, waiting["operation_id"])

    assert (done["status"], bool(done["receipt"]), bank.booked("C001"), system_balance(bank, ledger.SYS_WITHDRAWAL)) == ("POSTED", True, before - 500 * ILS, 500 * ILS)


def test_f27_withdrawal_creates_no_fee_or_transfer_counter(bank):
    decide(bank, withdraw(bank, "C001", 500 * ILS)["operation_id"])

    assert (bank.count("fee_accruals"), bank.count("activity_counters")) == (0, 0)


def test_f27_blocked_withdrawal_releases_the_money(bank):
    before, waiting = bank.available("C001"), withdraw(bank, "C001", 500 * ILS)

    assert (decide(bank, waiting["operation_id"], "BLOCK")["status"], bank.available("C001")) == ("BLOCKED", before)


def test_f27_reviewer_cannot_decide_before_the_owner(bank):
    draft = bank.app.withdrawals.prepare(bank.user("C001"), 500 * ILS, "w")

    assert (bank.count("fraud_reviews"), draft["next_action"]) == (0, "OWNER_CONFIRMATION")


def test_f27_only_the_owner_confirms(bank):
    draft = bank.app.withdrawals.prepare(bank.user("C001"), 500 * ILS, "w")

    with pytest.raises(Forbidden):
        bank.app.withdrawals.confirm(bank.user("C002"), draft["operation_id"], 1, 500 * ILS)


# ---------------------------------------------------------------- 28. races of several debits

def test_f28_withdrawal_and_transfer_cannot_overspend(bank):
    bank.past_first_window("C007")
    amount = bank.available("C007") * 2 // 3
    outcomes(lambda: withdraw(bank, "C007", amount), lambda: bank.send("C007", "C002", amount), lambda: withdraw(bank, "C007", amount))

    assert (bank.available("C007") >= 0, bank.db.fetch("SELECT count(*) AS n FROM wallet_holds WHERE status = 'ACTIVE'")[0]["n"]) == (True, 1)


def test_f28_review_against_cancellation_ends_once(bank):
    before, waiting = bank.booked("C001"), withdraw(bank, "C001", 500 * ILS)
    outcomes(lambda: decide(bank, waiting["operation_id"]), lambda: bank.app.withdrawals.cancel(bank.user("C001"), waiting["operation_id"]))

    assert (status_of(bank, waiting["operation_id"]), before - bank.booked("C001")) in [("POSTED", 500 * ILS), ("CANCELLED", 0)]


def test_f28_expired_withdrawal_is_not_completed(bank):
    before, waiting = bank.booked("C001"), withdraw(bank, "C001", 500 * ILS)
    bank.move_clock(timedelta(hours=24))

    assert (decide(bank, waiting["operation_id"])["status"], bank.booked("C001")) == ("EXPIRED", before)


def test_f28_repeated_confirmation_holds_once(bank):
    draft = bank.app.withdrawals.prepare(bank.user("C001"), 500 * ILS, "w")
    outcomes(*[lambda: bank.app.withdrawals.confirm(bank.user("C001"), draft["operation_id"], draft["row_version"], 500 * ILS)] * 3)

    assert (bank.count("wallet_holds"), bank.count("fraud_reviews")) == (1, 1)


# ---------------------------------------------------------------- 29. simulated card

def fund(bank, customer, amount, *script):
    bank.gateway.script.extend(script)
    draft = bank.app.cards.prepare(bank.user(customer), f"CARD-{customer}", amount, uuid4().hex)

    return bank.app.cards.confirm(bank.user(customer), draft["operation_id"], draft["row_version"], amount)


def card_of(bank, customer):
    row = bank.db.fetch("SELECT used_credit_agorot, held_credit_agorot FROM cards WHERE customer_id = %s", (customer,))[0]

    return row["used_credit_agorot"], row["held_credit_agorot"]


def test_f29_confirmed_charge_credits_the_wallet(bank):
    before, done = bank.booked("C007"), fund(bank, "C007", 300 * ILS)

    assert (done["status"], bank.booked("C007") - before, card_of(bank, "C007")) == ("POSTED", 300 * ILS, (300 * ILS, 0))


def test_f29_nothing_is_charged_before_owner_approval(bank):
    bank.app.cards.prepare(bank.user("C007"), "CARD-C007", 300 * ILS, "k")

    assert (bank.count("simulated_gateway_charges"), card_of(bank, "C007")) == (0, (0, 0))


def test_f29_declined_charge_credits_nothing_and_frees_credit(bank):
    before, done = bank.booked("C007"), fund(bank, "C007", 300 * ILS, "DECLINE")

    assert (done["status"], bank.booked("C007"), card_of(bank, "C007")) == ("DECLINED", before, (0, 0))


@pytest.mark.parametrize("loss", ["LOSE_REPLY", "LOSE_REQUEST"])
def test_f29_unknown_outcome_keeps_reservations_and_credits_nothing(bank, loss):
    before, waiting = bank.booked("C007"), fund(bank, "C007", 300 * ILS, loss)

    assert (waiting["status"], bank.booked("C007"), card_of(bank, "C007")) == ("RECONCILIATION_REQUIRED", before, (0, 300 * ILS))


@pytest.mark.parametrize("loss", ["LOSE_REPLY", "LOSE_REQUEST"])
def test_f29_reconciliation_charges_and_credits_once(bank, loss):
    before, waiting = bank.booked("C007"), fund(bank, "C007", 300 * ILS, loss)
    answers = [bank.app.cards.reconcile(bank.user("C007"), waiting["operation_id"])["status"] for _ in range(3)]

    assert (answers, bank.booked("C007") - before, card_of(bank, "C007"), bank.count("simulated_gateway_charges")) == (["POSTED"] * 3, 300 * ILS, (300 * ILS, 0), 1)


def test_f29_crash_between_charge_and_credit_is_completed_once(bank, monkeypatch):
    before = bank.booked("C007")
    monkeypatch.setattr(bank.app.cards, "_complete", lambda *arguments: 1 / 0)

    with pytest.raises(ZeroDivisionError):
        fund(bank, "C007", 300 * ILS)

    monkeypatch.undo()
    operation_id = bank.db.fetch("SELECT operation_id FROM card_charges")[0]["operation_id"]
    between = (status_of(bank, operation_id), bank.booked("C007") - before)
    bank.app.cards.reconcile(bank.user("C007"), operation_id)

    assert (between, bank.booked("C007") - before, bank.count("simulated_gateway_charges")) == (("GATEWAY_CONFIRMED", 0), 300 * ILS, 1)


def test_f29_charge_above_free_credit_is_refused(bank):
    with pytest.raises(InsufficientFunds):
        fund(bank, "C007", 5_001 * ILS)


def test_f29_unknown_charge_keeps_wallet_capacity(bank):
    fund(bank, "C008", 5_000 * ILS, "LOSE_REPLY")
    left = bank.app.queries.room(bank.user("C008"))["total_funds_left_agorot"]

    assert left == 50_000 * ILS - bank.booked("C008") - 5_000 * ILS


def test_f29_capacity_is_checked_before_the_charge(bank):
    with bank.db.transaction() as conn:
        conn.execute("UPDATE activity_limits SET max_total_funds_agorot = %s", (bank.booked("C007") + 100 * ILS,))

    with pytest.raises(LimitExceeded):
        fund(bank, "C007", 101 * ILS)

    assert bank.count("simulated_gateway_charges") == 0


def test_f29_funding_is_not_received_money_and_does_not_send(bank):
    draft = bank.draft("C007", "C002", 200 * ILS)
    fund(bank, "C007", 300 * ILS)

    assert (bank.count("activity_counters"), status_of(bank, draft["operation_id"])) == (0, "AWAITING_CONFIRMATION")


def test_f29_owner_confirms_the_shown_amount(bank):
    draft = bank.app.cards.prepare(bank.user("C007"), "CARD-C007", 300 * ILS, "k")

    with pytest.raises(StaleVersion):
        bank.app.cards.confirm(bank.user("C007"), draft["operation_id"], draft["row_version"], 301 * ILS)


def test_f29_another_customers_card_is_refused(bank):
    with pytest.raises(Forbidden):
        bank.app.cards.prepare(bank.user("C007"), "CARD-C001", 300 * ILS, "k")
