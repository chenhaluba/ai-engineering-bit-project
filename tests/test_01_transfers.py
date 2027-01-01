"""Families 1-13: loading, input, holds, atomic posting, versions, races, permissions, restart and accounting."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import psycopg
import pytest
from conftest import ILS, Bank

from bitpay import seed
from bitpay.db import Database
from bitpay.errors import DomainError, Forbidden, IdempotencyConflict, InsufficientFunds, InvalidInput, StaleVersion, WrongState
from bitpay.money import ils_to_agorot
from bitpay.tools.wallet import get_operation_status


def outcomes(*steps):
    """Run steps at the same time; a refusal is returned as its error."""
    def attempt(step):
        try:
            answer = step()
        except DomainError as refusal:
            answer = refusal

        return answer

    with ThreadPoolExecutor(len(steps)) as pool:
        return list(pool.map(attempt, steps))


# ---------------------------------------------------------------- 1. loading

def test_f01_second_load_changes_nothing(bank):
    before = (bank.count("operations"), bank.count("ledger_entries"), bank.count("outbox"))
    seed.load(bank.db)

    assert (bank.count("operations"), bank.count("ledger_entries"), bank.count("outbox")) == before


@pytest.mark.parametrize(("operation_type", "expected"), [("SERVICE_CHARGE", 500), ("TRANSFER", 90), ("WALLET_OPENING", 10)])
def test_f01_history_is_loaded_once(bank, operation_type, expected):
    assert bank.db.fetch("SELECT count(*) AS n FROM operations WHERE operation_type = %s", (operation_type,))[0]["n"] == expected


def test_f01_historical_charges_total_4115_shekels(bank):
    assert bank.db.fetch("SELECT sum(amount_agorot)::bigint AS n FROM ledger_entries WHERE account_id = 'SYS-SERVICE-FEES'")[0]["n"] == 4115 * ILS


def test_f01_billing_summaries_match_but_charge_nothing(bank):
    rows = bank.db.fetch("""SELECT b.billing_id FROM billing_history_report b JOIN (SELECT customer_id, product_id, billing_period, sum(charged_agorot) AS charged
                            FROM service_usage GROUP BY 1, 2, 3) u USING (customer_id, product_id, billing_period) WHERE u.charged <> b.total_charge_agorot""")

    assert rows == []


def test_f01_history_creates_no_accrual_or_counter(bank):
    assert (bank.count("fee_accruals"), bank.count("activity_counters")) == (0, 0)


# ---------------------------------------------------------------- 2. input

@pytest.mark.parametrize("amount", [0, -100, 10.5, "100", True, None])
def test_f02_bad_amount_is_refused(bank, amount):
    with pytest.raises(InvalidInput):
        bank.draft("C001", "C002", amount)


@pytest.mark.parametrize("amount", ["1.005", "abc", 1.5, "NaN"])
def test_f02_fraction_of_an_agora_is_refused(amount):
    with pytest.raises(InvalidInput):
        ils_to_agorot(amount)


@pytest.mark.parametrize("recipient", ["", None, "C001", "C999"])
def test_f02_missing_self_or_unknown_recipient_is_refused(bank, recipient):
    with pytest.raises(InvalidInput):
        bank.draft("C001", recipient, 100)


def test_f02_missing_funds_report_the_maximum(bank):
    bank.past_first_window("C007")
    spendable = bank.available("C007")

    with pytest.raises(InsufficientFunds) as refusal:
        bank.send("C007", "C002", spendable + 1)

    assert refusal.value.details["maximum_agorot"] == spendable


# ---------------------------------------------------------------- 3-4. before and after the recipient's approval

def test_f03_principal_is_held_before_approval(bank):
    before = bank.booked("C001")
    bank.send("C001", "C002", 200 * ILS)
    balance = bank.app.queries.balance(bank.user("C001"))

    assert (balance["booked_agorot"], balance["held_agorot"], balance["available_agorot"]) == (before, 200 * ILS, before - 200 * ILS)


def test_f03_recipient_gets_nothing_before_approval(bank):
    before = bank.booked("C002")
    bank.send("C001", "C002", 200 * ILS)

    assert (bank.booked("C002"), bank.count("fee_accruals"), bank.count("activity_counters")) == (before, 0, 0)


def test_f04_posting_moves_the_exact_principal(bank):
    sender, recipient = bank.booked("C001"), bank.booked("C002")
    bank.transfer("C001", "C002", 200 * ILS)

    assert (bank.booked("C001"), bank.booked("C002")) == (sender - 200 * ILS, recipient + 200 * ILS)


def test_f04_posting_writes_every_effect_together(bank):
    operation_id = bank.transfer("C001", "C002", 200 * ILS)["operation_id"]
    row = bank.db.fetch("""SELECT (SELECT status FROM wallet_holds WHERE operation_id = o.operation_id) AS hold,
                             (SELECT status FROM fee_accruals WHERE source_operation_id = o.operation_id) AS accrual,
                             (SELECT count(*) FROM activity_counters) AS counters,
                             (SELECT count(*) FROM audit_log WHERE subject_id = o.operation_id AND action = 'POSTED') AS audits,
                             (SELECT count(*) FROM outbox WHERE event->>'operation_id' = o.operation_id AND event->>'status' = 'POSTED') AS events
                           FROM operations o WHERE operation_id = %s""", (operation_id,))[0]

    assert row == {"hold": "CONSUMED", "accrual": "NO_FEE", "counters": 3, "audits": 1, "events": 1}


def test_f04_failure_inside_posting_leaves_no_trace(bank, monkeypatch):
    waiting = bank.send("C001", "C002", 200 * ILS)
    monkeypatch.setattr(bank.app.transfers, "_accrue", lambda *arguments: 1 / 0)
    before = (bank.booked("C001"), bank.booked("C002"), bank.count("ledger_entries"), bank.count("activity_counters"))

    with pytest.raises(ZeroDivisionError):
        bank.approve("C002", waiting["operation_id"])

    assert (bank.booked("C001"), bank.booked("C002"), bank.count("ledger_entries"), bank.count("activity_counters")) == before


# ---------------------------------------------------------------- 5. rejection, cancellation, expiry

def end_by_rejection(bank, operation_id):
    return bank.app.transfers.reject(bank.user("C002"), operation_id)


def end_by_cancellation(bank, operation_id):
    return bank.app.transfers.cancel(bank.user("C001"), operation_id)


def end_by_expiry(bank, operation_id):
    bank.move_clock(timedelta(hours=24))
    bank.app.run_due_work(bank.user("ADMIN1"))

    return bank.app.queries.status(bank.user("C001"), operation_id)


@pytest.mark.parametrize(("end", "status"), [(end_by_rejection, "REJECTED"), (end_by_cancellation, "CANCELLED"), (end_by_expiry, "EXPIRED")])
def test_f05_ending_releases_the_hold_without_money_or_fee(bank, end, status):
    before = bank.available("C001")
    operation_id = bank.send("C001", "C002", 300 * ILS)["operation_id"]
    answers = [end(bank, operation_id)["status"], end(bank, operation_id)["status"]]
    released = bank.db.fetch("SELECT status FROM wallet_holds WHERE operation_id = %s", (operation_id,))

    assert (answers, released, bank.available("C001"), bank.count("fee_accruals")) == ([status] * 2, [{"status": "RELEASED"}], before, 0)


# ---------------------------------------------------------------- 6. wrong approval

def test_f06_another_customer_cannot_approve(bank):
    waiting = bank.send("C001", "C002", 200 * ILS)

    with pytest.raises(Forbidden):
        bank.app.transfers.approve_incoming(bank.user("C003"), waiting["operation_id"], 1, 200 * ILS)


@pytest.mark.parametrize(("quote_version", "amount"), [(1, 199 * ILS), (2, 200 * ILS), (0, 200 * ILS)])
def test_f06_changed_amount_or_version_is_refused(bank, quote_version, amount):
    waiting = bank.send("C001", "C002", 200 * ILS)

    with pytest.raises(StaleVersion):
        bank.app.transfers.approve_incoming(bank.user("C002"), waiting["operation_id"], quote_version, amount)


def test_f06_late_approval_does_not_post(bank):
    waiting = bank.send("C001", "C002", 200 * ILS)
    bank.move_clock(timedelta(hours=24))

    assert bank.approve("C002", waiting["operation_id"])["status"] == "EXPIRED"


def test_f06_sender_confirms_only_the_shown_amount(bank):
    draft = bank.draft("C001", "C002", 200 * ILS)

    with pytest.raises(StaleVersion):
        bank.app.transfers.confirm(bank.user("C001"), draft["operation_id"], draft["row_version"], 100 * ILS)


# ---------------------------------------------------------------- 7-8. concurrency

def test_f07_two_transfers_cannot_spend_the_same_money(bank):
    bank.past_first_window("C007")
    amount = bank.available("C007") * 2 // 3
    drafts = [bank.draft("C007", recipient, amount) for recipient in ("C001", "C002")]
    answers = outcomes(*[lambda draft=draft: bank.app.transfers.confirm(bank.user("C007"), draft["operation_id"], draft["row_version"], amount) for draft in drafts])

    assert sorted(type(answer).__name__ for answer in answers) == ["InsufficientFunds", "dict"]


def test_f07_opposite_transfers_do_not_deadlock(bank):
    first, second = bank.send("C001", "C002", 100 * ILS), bank.send("C002", "C001", 100 * ILS)
    answers = outcomes(lambda: bank.approve("C002", first["operation_id"]), lambda: bank.approve("C001", second["operation_id"]))

    assert [answer["status"] for answer in answers] == ["POSTED", "POSTED"]


def test_f08_double_approval_posts_once(bank):
    before, waiting = bank.booked("C002"), bank.send("C001", "C002", 200 * ILS)
    outcomes(*[lambda: bank.approve("C002", waiting["operation_id"])] * 4)

    assert (bank.booked("C002"), bank.count("fee_accruals")) == (before + 200 * ILS, 1)


def test_f08_approval_against_cancellation_has_one_winner(bank):
    before, waiting = bank.booked("C002"), bank.send("C001", "C002", 200 * ILS)
    outcomes(lambda: bank.approve("C002", waiting["operation_id"]), lambda: bank.app.transfers.cancel(bank.user("C001"), waiting["operation_id"]))
    status = bank.app.queries.status(bank.user("C001"), waiting["operation_id"])["status"]

    assert (status, bank.booked("C002") - before) in [("POSTED", 200 * ILS), ("CANCELLED", 0)]


def test_f08_lost_answer_returns_the_same_operation(bank):
    first, again = bank.draft("C001", "C002", 200 * ILS, "key-1"), bank.draft("C001", "C002", 200 * ILS, "key-1")

    assert first["operation_id"] == again["operation_id"]


def test_f08_same_key_for_other_terms_is_refused(bank):
    bank.draft("C001", "C002", 200 * ILS, "key-1")

    with pytest.raises(IdempotencyConflict):
        bank.draft("C001", "C002", 201 * ILS, "key-1")


def test_f08_repeated_confirmation_holds_once(bank):
    draft = bank.draft("C001", "C002", 200 * ILS)
    outcomes(*[lambda: bank.app.transfers.confirm(bank.user("C001"), draft["operation_id"], draft["row_version"], 200 * ILS)] * 3)

    assert bank.app.queries.balance(bank.user("C001"))["held_agorot"] == 200 * ILS


# ---------------------------------------------------------------- 9. own hold

def test_f09_own_hold_does_not_block_completion(bank):
    bank.past_first_window("C007")
    spend_down = bank.available("C007") - 100 * ILS
    bank.transfer("C007", "C002", spend_down)
    waiting = bank.send("C007", "C002", 70 * ILS)
    available_while_waiting = bank.available("C007")

    assert (available_while_waiting, bank.approve("C002", waiting["operation_id"])["status"], bank.booked("C007")) == (30 * ILS, "POSTED", 30 * ILS)


# ---------------------------------------------------------------- 10. payment request

def test_f10_request_reserves_nothing(bank):
    before = bank.available("C001")
    bank.app.payment_requests.request(bank.user("C002"), "C001", 50 * ILS, "r1")

    assert bank.available("C001") == before


def test_f10_payer_approval_still_waits_for_the_recipient(bank):
    request = bank.app.payment_requests.request(bank.user("C002"), "C001", 50 * ILS, "r1")
    before = bank.booked("C002")
    answer = bank.app.payment_requests.approve(bank.user("C001"), request["operation_id"], 50 * ILS)

    assert (answer["status"], bank.booked("C002")) == ("PENDING_RECIPIENT", before)


def test_f10_request_is_paid_only_when_posted(bank):
    request = bank.app.payment_requests.request(bank.user("C002"), "C001", 50 * ILS, "r1")
    transfer = bank.app.payment_requests.approve(bank.user("C001"), request["operation_id"], 50 * ILS)
    before = bank.db.fetch("SELECT status FROM payment_requests")[0]["status"]
    bank.approve("C002", transfer["operation_id"])

    assert (before, bank.db.fetch("SELECT status FROM payment_requests")[0]["status"]) == ("AWAITING_TRANSFER", "PAID")


def test_f10_requester_cannot_approve_for_the_payer(bank):
    request = bank.app.payment_requests.request(bank.user("C002"), "C001", 50 * ILS, "r1")

    with pytest.raises(Forbidden):
        bank.app.payment_requests.approve(bank.user("C002"), request["operation_id"], 50 * ILS)


def test_f10_repeated_payer_approval_creates_one_transfer(bank):
    request = bank.app.payment_requests.request(bank.user("C002"), "C001", 50 * ILS, "r1")
    answers = [bank.app.payment_requests.approve(bank.user("C001"), request["operation_id"], 50 * ILS)["operation_id"] for _ in range(2)]

    assert answers[0] == answers[1]


# ---------------------------------------------------------------- 11. permissions in the services (the MCP side is in test_06)

def test_f11_customer_cannot_read_another_balance(bank):
    with pytest.raises(Forbidden):
        bank.app.queries.balance(bank.user("C001"), "C002")


def test_f11_representative_is_limited_to_the_branch(bank):
    with pytest.raises(Forbidden):
        bank.app.queries.balance(bank.user("R001"), "C006")


@pytest.mark.parametrize("user_id", ["R001", "FRAUD1", "ADMIN1"])
def test_f11_staff_cannot_approve_for_a_customer(bank, user_id):
    waiting = bank.send("C001", "C002", 200 * ILS)

    with pytest.raises(Forbidden):
        bank.app.transfers.approve_incoming(bank.user(user_id), waiting["operation_id"], 1, 200 * ILS)


def test_f11_recipient_does_not_see_an_unconfirmed_draft(bank):
    draft = bank.draft("C001", "C002", 200 * ILS)

    with pytest.raises(Forbidden):
        bank.app.queries.status(bank.user("C002"), draft["operation_id"])


# ---------------------------------------------------------------- 12. restart

def test_f12_a_new_process_continues_a_waiting_transfer(bank):
    waiting = bank.send("C001", "C002", 200 * ILS)
    restarted = Bank(Database(bank.db.url))

    try:
        assert (restarted.app.queries.balance(restarted.user("C001"))["held_agorot"], restarted.approve("C002", waiting["operation_id"])["status"]) == (200 * ILS, "POSTED")
    finally:
        restarted.db.close()


def test_f12_killed_connection_leaves_no_debit_without_credit(bank):
    entries = bank.count("ledger_entries")
    conn = psycopg.connect(bank.db.url)
    conn.execute("INSERT INTO ledger_transactions SELECT 'LTX-X', operation_id, now() FROM operations LIMIT 0")
    conn.execute("INSERT INTO ledger_entries SELECT ledger_transaction_id, 99, 'W-C001', 'PRINCIPAL_DEBIT', -100, 'ILS' FROM ledger_transactions LIMIT 1")
    bank.db.fetch("SELECT pg_terminate_backend(%s)", (conn.info.backend_pid,))

    assert bank.count("ledger_entries") == entries


# ---------------------------------------------------------------- 13. accounting

def test_f13_every_transaction_balances(bank):
    bank.transfer("C001", "C002", 200 * ILS)

    assert bank.db.fetch("SELECT 1 FROM ledger_entries GROUP BY ledger_transaction_id HAVING sum(amount_agorot) <> 0") == []


def test_f13_database_refuses_an_unbalanced_entry(bank):
    with pytest.raises(psycopg.errors.RaiseException, match="not balanced"), bank.db.transaction() as conn:
        conn.execute("INSERT INTO ledger_entries SELECT ledger_transaction_id, 99, 'W-C001', 'PRINCIPAL_DEBIT', -100, 'ILS' FROM ledger_transactions LIMIT 1")


@pytest.mark.parametrize("change", ["UPDATE ledger_entries SET amount_agorot = 1", "DELETE FROM ledger_entries", "UPDATE audit_log SET action = 'X'", "DELETE FROM approvals"])
def test_f13_ledger_audit_and_approvals_are_append_only(bank, change):
    bank.transfer("C001", "C002", 200 * ILS)

    with pytest.raises(psycopg.errors.RaiseException, match="append-only"), bank.db.transaction() as conn:
        conn.execute(change)


def test_f13_final_state_never_changes(bank):
    done = bank.transfer("C001", "C002", 200 * ILS)

    with pytest.raises(WrongState):
        bank.app.transfers.cancel(bank.user("C001"), done["operation_id"])


def test_f11_representative_does_not_see_the_risk_score(bank):
    waiting = bank.send("C001", "C002", 100 * ILS)

    assert "risk" not in get_operation_status(bank.app, bank.user("R001"), waiting["operation_id"])


def test_f11_recipients_branch_does_not_see_an_unconfirmed_draft(bank):
    draft = bank.app.transfers.prepare(bank.user("C001"), "C006", 100 * ILS, "draft")

    with pytest.raises(Forbidden):
        get_operation_status(bank.app, bank.user("R003"), draft["operation_id"])
