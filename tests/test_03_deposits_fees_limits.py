"""Families 21, 22 and 30-32: deposits, service bills, recipient fees and activity limits."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from conftest import ILS
from test_01_transfers import outcomes
from test_02_withdrawals_cards import system_balance

from bitpay import clock, ledger
from bitpay.errors import InsufficientFunds, InvalidInput, LimitExceeded, NeedsInformation, NotEligible, WrongState
from bitpay.money import deposit_interest, recipient_fee
from bitpay.tools.relationship import update_liquidity_preferences


def utc(*parts):
    return datetime(*parts, tzinfo=timezone.utc)


def offer_deposit(bank, customer, product, principal, rep="R001"):
    offer = bank.app.offers.prepare_deposit(bank.user(customer), customer, product, principal, uuid4().hex)

    return bank.app.offers.decide_as_rep(bank.user(rep), offer["offer_id"], 1, "APPROVED")


def open_deposit(bank, customer="C001", product="DP030", principal=1_000 * ILS, rep="R001"):
    offer = offer_deposit(bank, customer, product, principal, rep)

    return bank.app.offers.accept(bank.user(customer), offer["offer_id"], 1)["deposit_operation"]["deposit"]


# ---------------------------------------------------------------- 22 and 30. deposits

def test_f22_interest_matches_the_published_example():
    assert deposit_interest(100_000, 365, 30) == 300


def test_f22_interest_rounds_half_up_once():
    assert deposit_interest(18_250, 100, 1) == 1  # exactly 0.5 agora


def test_f22_opening_moves_principal_and_is_counted_once(bank):
    before = bank.booked("C001")
    open_deposit(bank)
    balance = bank.app.queries.balance(bank.user("C001"))

    assert (before - balance["booked_agorot"], balance["deposit_principal_agorot"], balance["expected_interest_agorot"], balance["held_agorot"]) == (1_000 * ILS, 1_000 * ILS, 300, 0)


def test_f22_missing_liquidity_answers_lead_to_questions(bank):
    with pytest.raises(NeedsInformation) as refusal:
        offer_deposit(bank, "C010", "DP007", 500 * ILS, "R003")

    assert len(refusal.value.details["questions"]) == 4


@pytest.mark.parametrize(("customer", "product", "rep"), [("C003", "DP007", "R001"), ("C002", "DP090", "R001"), ("C004", "DP030", "R002")])
def test_f22_unsuitable_lock_is_refused(bank, customer, product, rep):
    with pytest.raises(NotEligible):
        offer_deposit(bank, customer, product, 1_000 * ILS, rep)


def test_f22_floor_and_known_expense_limit_the_principal(bank):
    allowed = bank.available("C001") - 2_500 * ILS - 1_200 * ILS

    with pytest.raises(InsufficientFunds) as refusal:
        offer_deposit(bank, "C001", "DP030", allowed + 1)

    assert refusal.value.details["maximum_agorot"] == allowed


def test_f22_obligation_covered_by_an_operation_is_not_deducted_twice(bank):
    waiting = bank.send("C001", "C002", 1_000 * ILS)
    bank.app.relationship.update_liquidity(bank.user("C001"), {"minimum_liquid_balance_agorot": 2_500 * ILS, "allow_locked_deposit": True, "max_lock_days": 90,
                                                               "known_upcoming_obligation_agorot": 1_000 * ILS, "obligation_operation_id": waiting["operation_id"]})
    offer = offer_deposit(bank, "C001", "DP030", 1_000 * ILS)

    assert (offer["calculation"]["known_obligation_agorot"], offer["calculation"]["allowed_principal_agorot"]) == (0, bank.available("C001") - 2_500 * ILS)


def test_f22_customer_cannot_accept_before_the_representative(bank):
    offer = bank.app.offers.prepare_deposit(bank.user("C001"), "C001", "DP030", 1_000 * ILS, "d")

    with pytest.raises(WrongState):
        bank.app.offers.accept(bank.user("C001"), offer["offer_id"], 1)


def test_f22_liquidity_is_checked_again_at_opening(bank):
    allowed = bank.available("C001") - 3_700 * ILS
    offer = offer_deposit(bank, "C001", "DP030", allowed)
    bank.send("C001", "C002", 100 * ILS)

    with pytest.raises(InsufficientFunds):
        bank.app.offers.accept(bank.user("C001"), offer["offer_id"], 1)


def test_f22_repeated_acceptance_opens_one_deposit(bank):
    offer = offer_deposit(bank, "C001", "DP030", 1_000 * ILS)
    outcomes(*[lambda: bank.app.offers.accept(bank.user("C001"), offer["offer_id"], 1)] * 3)

    assert bank.count("deposit_positions") == 1


def test_f30_no_redemption_before_maturity(bank):
    deposit = open_deposit(bank)
    bank.move_clock(timedelta(days=30) - timedelta(seconds=1))

    with pytest.raises(WrongState):
        bank.app.deposits.redeem(bank.user("C001"), deposit["deposit_position_id"])


def test_f30_owner_and_scheduler_redeem_once(bank):
    before, deposit = bank.booked("C001"), open_deposit(bank)
    bank.move_clock(timedelta(days=30))
    outcomes(lambda: bank.app.deposits.redeem(bank.user("C001"), deposit["deposit_position_id"]), lambda: bank.app.deposits.mature_due(bank.user("ADMIN1")),
             lambda: bank.app.deposits.redeem(bank.user("C001"), deposit["deposit_position_id"]))

    assert (bank.booked("C001") - before, system_balance(bank, ledger.SYS_INTEREST), system_balance(bank, "DEP-C001")) == (300, -300, 0)


def test_f30_late_redemption_pays_the_contract_interest(bank):
    deposit = open_deposit(bank)
    bank.move_clock(timedelta(days=60))

    assert bank.app.deposits.redeem(bank.user("C001"), deposit["deposit_position_id"])["interest_agorot"] == 300


def test_f30_sources_list_the_deposit_once(bank):
    deposit = open_deposit(bank)
    kinds = []

    for move in (timedelta(0), timedelta(days=30)):
        bank.move_clock(move)
        kinds.append([(source["source"], source["available_agorot"]) for source in bank.app.queries.funding_sources(bank.user("C001"), 100)["sources"] if "DEPOSIT" in source["source"]])

    bank.app.deposits.redeem(bank.user("C001"), deposit["deposit_position_id"])
    kinds.append([source for source in bank.app.queries.funding_sources(bank.user("C001"), 100)["sources"] if "DEPOSIT" in source["source"]])

    assert kinds == [[("LOCKED_DEPOSIT", 0)], [("MATURED_DEPOSIT", 100_300)], []]


def test_f30_redemption_does_not_confirm_the_transfer(bank):
    deposit = open_deposit(bank)
    bank.move_clock(timedelta(days=30))
    draft = bank.draft("C001", "C002", 100 * ILS)
    bank.app.deposits.redeem(bank.user("C001"), deposit["deposit_position_id"])

    assert bank.as_seen("C001", draft["operation_id"])["status"] == "AWAITING_CONFIRMATION"


# ---------------------------------------------------------------- 31. recipient fee

@pytest.mark.parametrize(("before", "amount", "expected"), [(2_490_000, 100_000, (90_000, 720)), (2_400_000, 100_000, (0, 0)), (2_500_000, 100, (100, 1)), (2_600_000, 63, (63, 1)), (2_600_000, 62, (62, 0))])
def test_f31_only_the_excess_is_charged(before, amount, expected):
    from decimal import Decimal
    fee = recipient_fee(before, amount, 2_500_000, Decimal("0.008"))

    assert (fee.taxable_agorot, fee.fee_agorot) == expected


def owing(bank, before=2_490_000, amount=1_000 * ILS):
    bank.received_this_year("C002", before)

    return bank.transfer("C001", "C002", amount)


def test_f31_recipient_gets_the_full_principal_and_owes_the_fee(bank):
    before = bank.booked("C002")
    owing(bank)
    balance = bank.app.queries.balance(bank.user("C002"))

    assert (balance["booked_agorot"] - before, balance["accrued_fee_debt_agorot"]) == (1_000 * ILS, 720)


def test_f31_recipient_sees_the_cost_and_sender_sees_zero(bank):
    bank.received_this_year("C002", 2_490_000)
    waiting = bank.send("C001", "C002", 1_000 * ILS)
    seen = bank.as_seen("C002", waiting["operation_id"])

    assert (seen["recipient_fee_agorot"], seen["taxable_agorot"], "recipient_fee_agorot" in waiting, waiting["sender_fee_agorot"]) == (720, 90_000, False, 0)


def test_f31_higher_counter_needs_a_new_approval(bank):
    bank.received_this_year("C002", 2_490_000)
    first, second = bank.send("C001", "C002", 1_000 * ILS), bank.send("C003", "C002", 1_000 * ILS)
    bank.approve("C002", second["operation_id"])
    stale = bank.app.transfers.approve_incoming(bank.user("C002"), first["operation_id"], 1, 1_000 * ILS)
    shown = (stale["status"], stale["status_reason"], stale["recipient_fee_agorot"], stale["fee_quote_version"])

    assert (shown, bank.approve("C002", first["operation_id"])["status"]) == (("PENDING_RECIPIENT", "FEE_QUOTE_CHANGED", 800, 2), "POSTED")


def test_f31_new_year_restarts_the_counter_and_changes_the_rate(bank):
    bank.received_this_year("C002", 2_490_000)
    bank.move_clock(utc(2026, 12, 31, 21, 0))
    waiting = bank.send("C001", "C002", 1_000 * ILS)
    bank.move_clock(utc(2026, 12, 31, 22, 0))  # 1 January in Israel
    requoted = bank.approve("C002", waiting["operation_id"])
    done = bank.approve("C002", waiting["operation_id"])
    accrual = bank.db.fetch("SELECT fee_policy_version, business_year, received_before_agorot, fee_agorot FROM fee_accruals")[0]

    assert (requoted["status_reason"], done["status"], accrual) == ("FEE_QUOTE_CHANGED", "POSTED", {
        "fee_policy_version": "BIT-P2P-FEE-2027-01-01-v1", "business_year": 2027, "received_before_agorot": 0, "fee_agorot": 0})


def test_f31_january_rate_gives_990(bank):
    bank.move_clock(utc(2027, 1, 2, 8))
    owing(bank)

    assert bank.db.fetch("SELECT fee_agorot FROM fee_accruals")[0]["fee_agorot"] == 990


def invoice_december(bank, method="CARD"):
    bank.app.fees.authorize_collection(bank.user("C002"), method, "CARD-C002" if method == "CARD" else None)
    bank.move_clock(utc(2027, 1, 1, 8))

    return bank.app.fees.create_invoices(bank.user("ADMIN1"), "2026-12")


def test_f31_invoice_uses_december_rate_and_is_due_on_the_fifth(bank):
    owing(bank)
    invoice = invoice_december(bank)[0]

    assert (invoice["invoice_total_agorot"], invoice["due_at"]) == (720, utc(2027, 1, 5, 7))


def test_f31_card_collection_posts_once_outside_the_wallet(bank):
    owing(bank)
    invoice_december(bank)
    before = bank.booked("C002")
    bank.move_clock(utc(2027, 1, 5, 7))
    outcomes(*[lambda: bank.app.fees.collect_due(bank.user("ADMIN1"))] * 3)
    bank.app.fees.create_invoices(bank.user("ADMIN1"), "2026-12")
    bank.app.fees.collect_due(bank.user("ADMIN1"))

    assert (bank.booked("C002"), system_balance(bank, ledger.SYS_FEE_REVENUE), system_balance(bank, ledger.SYS_CARD_CLEARING), bank.count("simulated_gateway_charges")) == (before, 720, -720, 1)


def test_f31_balance_collection_debits_the_wallet_once(bank):
    owing(bank)
    invoice_december(bank, "BALANCE")
    before = bank.booked("C002")
    bank.move_clock(utc(2027, 1, 5, 7))
    bank.app.fees.collect_due(bank.user("ADMIN1"))
    bank.app.fees.collect_due(bank.user("ADMIN1"))

    assert (before - bank.booked("C002"), bank.db.fetch("SELECT status FROM fee_accruals")[0]["status"]) == (720, "COLLECTED")


def test_f31_lost_answer_is_reconciled_without_a_second_charge(bank):
    owing(bank)
    invoice_december(bank)
    bank.gateway.script.append("LOSE_REPLY")
    bank.move_clock(utc(2027, 1, 5, 7))
    first = bank.app.fees.collect_due(bank.user("ADMIN1"))[0]["status"]
    second = bank.app.fees.collect_due(bank.user("ADMIN1"))[0]["status"]

    assert (first, second, bank.count("simulated_gateway_charges"), system_balance(bank, ledger.SYS_FEE_REVENUE)) == ("RECONCILIATION_REQUIRED", "PAID", 1, 720)


def test_f31_declined_collection_leaves_an_open_debt(bank):
    owing(bank)
    invoice_december(bank)
    bank.gateway.script.append("DECLINE")
    bank.move_clock(utc(2027, 1, 5, 7))
    row = bank.app.fees.collect_due(bank.user("ADMIN1"))[0]

    assert (row["status"], row["failure_reason"], system_balance(bank, ledger.SYS_FEE_REVENUE)) == ("OUTSTANDING", "CARD_DECLINED", 0)


def test_f31_declined_collection_can_be_retried(bank):
    owing(bank)
    invoice_december(bank)
    bank.gateway.script.append("DECLINE")
    bank.move_clock(utc(2027, 1, 5, 7))
    answers = [bank.app.fees.collect_due(bank.user("ADMIN1"))[0]["status"] for _ in range(2)]

    assert (answers, system_balance(bank, ledger.SYS_FEE_REVENUE)) == (["OUTSTANDING", "PAID"], 720)


def test_f31_no_collection_without_authorization(bank):
    owing(bank)
    bank.move_clock(utc(2027, 1, 5, 7))
    bank.app.fees.create_invoices(bank.user("ADMIN1"), "2026-12")
    row = bank.app.fees.collect_due(bank.user("ADMIN1"))[0]

    assert (row["status"], row["failure_reason"], row["attempt_count"]) == ("OUTSTANDING", "NEEDS_INFORMATION", 0)


def test_f31_empty_wallet_is_never_negative(bank):
    owing(bank)
    invoice_december(bank, "BALANCE")
    bank.move_clock(utc(2027, 1, 5, 7))
    spendable = bank.available("C002")
    draft = bank.app.withdrawals.prepare(bank.user("C002"), spendable, "w")
    bank.app.withdrawals.confirm(bank.user("C002"), draft["operation_id"], 1, spendable)
    row = bank.app.fees.collect_due(bank.user("ADMIN1"))[0]

    assert (row["status"], row["failure_reason"], bank.available("C002")) == ("OUTSTANDING", "INSUFFICIENT_FUNDS", 0)


# ---------------------------------------------------------------- 21. other services

def test_f21_new_transfers_are_not_billed_as_a_service(bank):
    bank.transfer("C001", "C002", 100 * ILS)
    bank.move_clock(utc(2027, 1, 2))

    assert bank.app.paid_services.bill_month(bank.user("ADMIN1"), "2026-12") == []


def test_f21_old_transfer_service_cannot_be_used(bank):
    with pytest.raises(NotEligible):
        bank.app.paid_services.record_usage(bank.user("C001"), "P01", "u")


def test_f21_month_is_billed_once(bank):
    before = bank.booked("C001")

    for number in range(3):
        bank.app.paid_services.record_usage(bank.user("C001"), "P02", f"u{number}")
        bank.app.paid_services.record_usage(bank.user("C001"), "P02", f"u{number}")

    bank.move_clock(utc(2027, 1, 2))
    bank.app.paid_services.bill_month(bank.user("ADMIN1"), "2026-12")
    bank.app.paid_services.bill_month(bank.user("ADMIN1"), "2026-12")

    assert before - bank.booked("C001") == 15 * ILS


# ---------------------------------------------------------------- 32. limits

def test_f32_first_window_is_cumulative_and_allows_equality(bank):
    statuses = [bank.transfer("C001", "C002", 400 * ILS)["status"], bank.transfer("C001", "C003", 600 * ILS)["status"]]

    with pytest.raises(LimitExceeded) as refusal:
        bank.send("C001", "C002", 1)

    assert (statuses, refusal.value.details["limit"]) == (["POSTED", "POSTED"], "first_window")


def test_f32_first_window_ends_after_24_hours(bank):
    bank.transfer("C001", "C002", 1_000 * ILS)
    bank.move_clock(timedelta(hours=24))

    assert bank.send("C001", "C002", 2_000 * ILS)["status"] == "PENDING_RECIPIENT"


def test_f32_new_year_does_not_shorten_the_first_window(bank):
    bank.move_clock(utc(2026, 12, 31, 20))
    bank.transfer("C001", "C002", 1_000 * ILS)
    bank.move_clock(utc(2027, 1, 1, 8))

    with pytest.raises(LimitExceeded):
        bank.send("C001", "C002", 100)


def test_f32_live_holds_count_towards_the_window(bank):
    waiting = bank.send("C001", "C002", 1_000 * ILS)

    with pytest.raises(LimitExceeded):
        bank.send("C001", "C003", 100)

    bank.app.transfers.cancel(bank.user("C001"), waiting["operation_id"])

    assert bank.send("C001", "C003", 1_000 * ILS)["status"] == "PENDING_RECIPIENT"


def test_f32_daily_limit_resets_at_midnight_in_israel(bank):
    bank.past_first_window("C001")  # 27 December, 10:00 in Israel
    bank.transfer("C001", "C002", 7_000 * ILS)
    bank.move_clock(utc(2026, 12, 27, 21, 59))

    with pytest.raises(LimitExceeded) as refusal:
        bank.send("C001", "C002", 100)

    bank.move_clock(utc(2026, 12, 27, 22, 0))

    assert (refusal.value.details["limit"], bank.send("C001", "C002", 100)["status"]) == ("daily_send", "PENDING_RECIPIENT")


def test_f32_monthly_limit(bank):
    bank.past_first_window("C001")
    bank.transfer("C001", "C002", 7_000 * ILS)
    bank.move_clock(timedelta(days=1))
    bank.transfer("C001", "C002", 1_299 * ILS)  # with the first 1 ILS this is exactly 8,300

    with pytest.raises(LimitExceeded) as refusal:
        bank.send("C001", "C002", 1)

    assert refusal.value.details["limit"] == "monthly_send"


def test_f32_annual_receive_limit_does_not_disclose_the_recipient(bank):
    bank.received_this_year("C002", 9_999_900)

    with pytest.raises(LimitExceeded) as refusal:
        bank.send("C001", "C002", 101)

    assert (refusal.value.details["limit"], "remaining_agorot" in refusal.value.details) == ("annual_receive", False)


def test_f32_parallel_transfers_cannot_pass_a_limit_together(bank):
    drafts = [bank.draft("C001", recipient, 600 * ILS) for recipient in ("C002", "C003", "C004")]
    answers = outcomes(*[lambda draft=draft: bank.app.transfers.confirm(bank.user("C001"), draft["operation_id"], draft["row_version"], 600 * ILS) for draft in drafts])

    assert sorted(type(answer).__name__ for answer in answers) == ["LimitExceeded", "LimitExceeded", "dict"]


def test_f32_two_senders_cannot_pass_the_recipients_limit(bank):
    bank.received_this_year("C002", 9_999_000)
    drafts = [bank.draft(sender, "C002", 600) for sender in ("C001", "C003")]
    answers = outcomes(*[lambda draft=draft: bank.app.transfers.confirm(bank.user(draft["customer_id"]), draft["operation_id"], draft["row_version"], 600) for draft in drafts])

    assert sorted(type(answer).__name__ for answer in answers) == ["LimitExceeded", "dict"]


def test_f32_capacity_counts_held_money_once_and_deposit_interest(bank):
    booked = bank.booked("C001")
    open_deposit(bank)
    bank.send("C001", "C002", 100 * ILS)

    assert bank.app.queries.room(bank.user("C001"))["total_funds_left_agorot"] == 50_000 * ILS - booked - 300


def test_f32_limit_is_checked_again_before_posting(bank):
    waiting = bank.send("C001", "C002", 1_000 * ILS)

    with bank.db.transaction() as conn:
        conn.execute("UPDATE activity_limits SET annual_receive_agorot = 100")

    before = bank.booked("C002")

    assert (bank.approve("C002", waiting["operation_id"])["status"], bank.booked("C002"), bank.app.queries.balance(bank.user("C001"))["held_agorot"]) == ("REJECTED", before, 0)


# ---------------------------------------------------------------- answers given through the tool, and late invoices
def test_f22_answers_through_the_tool_keep_the_date_and_the_covering_operation(bank):
    waiting = bank.send("C001", "C002", 1_000 * ILS)
    update_liquidity_preferences(bank.app, bank.user("C001"), True, 2_500 * ILS, 90, 1_000 * ILS, "2026-12-30T09:00:00+02:00", waiting["operation_id"])

    assert offer_deposit(bank, "C001", "DP030", 1_000 * ILS)["calculation"]["known_obligation_agorot"] == 0


def test_f22_covering_operation_must_belong_to_the_customer(bank):
    foreign = bank.send("C002", "C001", 100 * ILS)

    with pytest.raises(InvalidInput):
        update_liquidity_preferences(bank.app, bank.user("C001"), True, 0, 90, 1_000 * ILS, None, foreign["operation_id"])


def test_f31_invoice_created_after_its_due_time_is_collected_at_once(bank, monkeypatch):
    attempts = []
    bank.app.advance_clock(bank.user("ADMIN1"), datetime(2027, 1, 6, 9, tzinfo=timezone.utc))
    monkeypatch.setattr(bank.app.fees, "collect_due", lambda principal: attempts.append(principal.user_id))
    bank.app.invoice_month(bank.user("ADMIN1"), "2026-12")

    assert attempts == ["ADMIN1"]


def test_f31_clock_waits_for_a_running_step(bank):
    """A transfer that read a December time commits before January begins, so December's invoices miss nothing."""
    with ThreadPoolExecutor(1) as pool:
        with bank.db.transaction() as conn:
            clock.now(conn)
            moving = pool.submit(bank.app.advance_clock, bank.user("ADMIN1"), datetime(2027, 1, 1, 9, tzinfo=timezone.utc))

            with pytest.raises(TimeoutError):
                moving.result(timeout=0.5)

        assert moving.result(timeout=10)["status"] == "ADVANCED"
