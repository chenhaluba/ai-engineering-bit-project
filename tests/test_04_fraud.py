"""Families 14, 15 and 17: the trained model inside the flow, freshness, missing facts and the contact-count experiment.

The FRxx workflow cases use prepared answers and test states only. They say nothing about the model's quality.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from conftest import ILS, Bank, ScriptedRisk

from bitpay import fraud, fraud_training
from bitpay.fraud import CONTACTS, FEATURES, FeatureBuilder, ModelRiskEngine, PastTransfer, TrayHistory, UnusableFeatures

CANDIDATE = {"operation_id": "OP-X", "operation_type": "TRANSFER", "customer_id": "C001", "counterparty_customer_id": "C002", "amount_agorot": 20_000}


class Trays:
    """A semantic layer that answers with given rows and a given watermark."""

    def __init__(self, transfers=(), watermark=None):
        self.history = TrayHistory(list(transfers), watermark or datetime.now(timezone.utc))

    def outgoing(self, customer_id, since, until):
        return self.history


def features_of(bank, operation=None, trays=None, at=None):
    with bank.db.transaction() as conn:
        return FeatureBuilder(trays).build(conn, {**CANDIDATE, **(operation or {})}, at or bank.now())[0]


def assessments(bank):
    return bank.db.fetch("SELECT assessment_phase, decision, model_score, model_version, reason_codes, feature_snapshot FROM fraud_risk_assessments ORDER BY evaluated_at, assessment_phase")


@pytest.fixture
def modelled(db):
    return Bank(db, ModelRiskEngine())


# ---------------------------------------------------------------- 14. the model in the flow

def test_f14_trained_model_scores_both_phases(modelled):
    waiting = modelled.send("C008", "C001", 100 * ILS)

    if waiting["status"] == "REVIEW_REQUIRED":
        case = modelled.app.review_queue(modelled.user("FRAUD1"))[0]
        modelled.app.review(modelled.user("FRAUD1"), case["review_id"], "ALLOW", "נבדק")

    modelled.approve("C001", waiting["operation_id"])
    rows = assessments(modelled)

    assert [(row["assessment_phase"], row["model_score"] is not None, row["model_version"]) for row in rows] == [
        ("INITIATION", True, fraud.FraudModel().version), ("PRE_COMMIT", True, fraud.FraudModel().version)]


def test_f14_own_hold_is_not_deducted_in_the_second_phase(modelled):
    waiting = modelled.send("C008", "C001", 100 * ILS)

    if waiting["status"] == "REVIEW_REQUIRED":
        case = modelled.app.review_queue(modelled.user("FRAUD1"))[0]
        modelled.app.review(modelled.user("FRAUD1"), case["review_id"], "ALLOW", "נבדק")

    modelled.approve("C001", waiting["operation_id"])
    first, second = [row["feature_snapshot"] for row in assessments(modelled)]

    assert {name: first[name] for name in FEATURES} == {name: second[name] for name in FEATURES}


@pytest.mark.parametrize(("decisions", "approve", "status", "posted"), [
    pytest.param(["ALLOW"], False, "PENDING_RECIPIENT", 0, id="FR01"), pytest.param(["ALLOW", "ALLOW"], True, "POSTED", 1, id="FR02"),
    pytest.param(["ALLOW", "REVIEW"], True, "REVIEW_REQUIRED", 0, id="FR03-FR06"), pytest.param(["ALLOW", "BLOCK"], True, "BLOCKED", 0, id="FR04"),
    pytest.param(["BLOCK"], False, "BLOCKED", 0, id="blocked-at-initiation")])
def test_f14_workflow_scenarios_with_prepared_decisions(db, decisions, approve, status, posted):
    bank = Bank(db, ScriptedRisk(*decisions))
    answer = bank.send("C001", "C002", 200 * ILS)
    answer = bank.approve("C002", answer["operation_id"]) if approve else answer
    held = bank.app.queries.balance(bank.user("C001"))["held_agorot"]

    assert (answer["status"], bank.count("fee_accruals"), held == 0) == (status, posted, status in ("POSTED", "BLOCKED"))


def test_f14_fr07_low_risk_does_not_replace_the_funds_check(bank):
    waiting = bank.send("C001", "C002", 200 * ILS)

    with bank.db.transaction() as conn:  # a correcti    with bank.db.transaction() as conn:  # another reservation now takes everything else
        conn.execute("INSERT INTO wallet_holds VALUES ('HOLD-OTHER', 'OP-OPEN-C001-20260901', 'W-C001', %s, 'ACTIVE', %s, %s, NULL, NULL)",
                     (bank.booked("C001") - 100 * ILS, bank.now(), bank.now() + timedelta(days=1)))

    answer = bank.approve("C002", waiting["operation_id"])

    assert (answer["status"], answer["status_reason"]) == ("REJECTED", "INSUFFICIENT_FUNDS")


# ---------------------------------------------------------------- 15. freshness and missing facts

def test_f15_future_snapshot_is_not_used(bank):
    with bank.db.transaction() as conn:
        later = bank.now() + timedelta(seconds=1)
        conn.execute("INSERT INTO device_contact_snapshots VALUES ('LATE', 'C001', 1, 'OBSERVED', 'TEST', %s, %s)", (later, later))

    assert features_of(bank)[CONTACTS] == 146


def test_f15_snapshot_that_arrived_late_is_not_used(bank):
    with bank.db.transaction() as conn:
        at = bank.now()
        conn.execute("INSERT INTO device_contact_snapshots VALUES ('LATE', 'C001', 1, 'OBSERVED', 'TEST', %s, %s)", (at - timedelta(days=1), at + timedelta(days=1)))

    assert features_of(bank)[CONTACTS] == 146


def test_f15_missing_model_sends_to_review(db, tmp_path):
    bank = Bank(db, ModelRiskEngine(model_file=tmp_path / "none", card_file=tmp_path / "none"))
    waiting = bank.send("C001", "C002", 200 * ILS)

    assert (waiting["status"], assessments(bank)[0]["reason_codes"], assessments(bank)[0]["model_score"]) == ("REVIEW_REQUIRED", ["MODEL_UNAVAILABLE"], None)


def test_f15_changed_model_file_is_not_loaded(tmp_path):
    changed = tmp_path / "model.joblib"
    changed.write_bytes(fraud.MODEL_FILE.read_bytes() + b"x")

    with pytest.raises(ValueError, match="does not match"):
        fraud.FraudModel(changed)


def test_f15_stale_trays_send_to_review(db):
    bank = Bank(db, ModelRiskEngine(FeatureBuilder(Trays(watermark=datetime(2026, 1, 1, tzinfo=timezone.utc)))))

    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET created_at = now() - interval '1 hour'")

    assert (bank.send("C001", "C002", 200 * ILS)["status"], assessments(bank)[0]["reason_codes"]) == ("REVIEW_REQUIRED", ["TRAY_DATA_STALE"])


def test_f15_event_in_tray_and_database_is_counted_once(bank):
    done = bank.transfer("C001", "C002", 100 * ILS)
    bank.move_clock(timedelta(minutes=5))
    row = bank.db.fetch("SELECT operation_id, posted_at, counterparty_customer_id, amount_agorot FROM operations WHERE operation_id = %s", (done["operation_id"],))[0]

    assert features_of(bank, trays=Trays([PastTransfer(*row.values())]))["outgoing_count_24h"] == 1


@pytest.mark.parametrize(("minutes", "expected"), [(0, (1, 1, 10_000, 1)), (1, (1, 1, 10_000, 1)), (60, (1, 1, 10_000, 1)), (61, (0, 1, 10_000, 1)), (1440, (0, 1, 10_000, 1)), (1441, (0, 0, 0, 0))])
def test_f15_windows_include_their_start_and_the_same_instant(bank, minutes, expected):
    bank.transfer("C001", "C002", 100 * ILS)
    bank.move_clock(timedelta(minutes=minutes))
    features = features_of(bank)

    assert tuple(features[name] for name in ("outgoing_count_1h", "outgoing_count_24h", "outgoing_amount_24h_agorot", "distinct_recipients_24h")) == expected


def test_f15_only_business_rejections_are_counted(bank):
    first, second = bank.send("C001", "C002", 100 * ILS), bank.send("C001", "C002", 100 * ILS)
    bank.app.transfers.reject(bank.user("C002"), first["operation_id"])
    bank.app.transfers.cancel(bank.user("C001"), second["operation_id"])
    bank.move_clock(timedelta(minutes=1))

    assert features_of(bank)["rejected_attempts_24h"] == 1


# ---------------------------------------------------------------- 17. input contract and the experiment

GOOD = dict.fromkeys(FEATURES, 1)


@pytest.mark.parametrize("bad", [{CONTACTS: -1}, {CONTACTS: 2.5}, {CONTACTS: True}, {"amount_agorot": -5}, {"account_age_days": None}])
def test_f17_invalid_reading_is_refused(bad):
    with pytest.raises(UnusableFeatures):
        fraud.validate({**GOOD, **bad})


@pytest.mark.parametrize("count", [None, 0])
def test_f17_missing_and_zero_are_both_valid(count):
    assert fraud.validate({**GOOD, CONTACTS: count}) is None


@pytest.mark.parametrize(("customer", "expected"), [("C002", None), ("C006", None), ("C003", 0)])
def test_f17_refused_and_unavailable_stay_missing_and_zero_stays_zero(bank, customer, expected):
    assert features_of(bank, {"customer_id": customer})[CONTACTS] is expected or features_of(bank, {"customer_id": customer})[CONTACTS] == expected


def test_f17_model_tells_zero_from_missing():
    model = fraud.FraudModel()

    assert model.score({**GOOD, CONTACTS: 0}) != model.score({**GOOD, CONTACTS: None})


def test_f17_variant_without_contacts_ignores_the_count():
    model = fraud.FraudModel()

    assert model.score({**GOOD, CONTACTS: 0}, "without_contacts") == model.score({**GOOD, CONTACTS: None}, "without_contacts")


def test_f17_contact_count_alone_never_blocks(monkeypatch):
    engine = ModelRiskEngine()
    monkeypatch.setattr(fraud.FraudModel, "score", lambda self, features, variant="with_contacts": 0.99 if variant == "with_contacts" else 0.0)
    monkeypatch.setattr(fraud.FraudModel, "thresholds", lambda self, variant="with_contacts": {"review": 0.5, "block": 0.9})

    assert engine._judge({**GOOD, CONTACTS: 0}, datetime.now(timezone.utc)).decision == "REVIEW"


@pytest.fixture(scope="module")
def card():
    return json.loads(fraud.CARD_FILE.read_text(encoding="utf-8"))


def test_f17_splits_are_used_as_supplied():
    assert {name: len(part) for name, part in fraud_training.load_splits().items()} == {"TRAIN": 1440, "VALIDATION": 480, "TEST": 480}


def test_f17_contacts_were_known_before_the_decision():
    for part in fraud_training.load_splits().values():
        assert ((part["phone_contacts_observed_at"] <= part["phone_contacts_available_at"]) & (part["phone_contacts_available_at"] <= part["feature_cutoff_at"])).all()


@pytest.mark.parametrize("variant", ["with_contacts", "without_contacts"])
def test_f17_saved_model_reproduces_its_reported_test_result(card, variant):
    part = fraud_training.load_splits()["TEST"]
    score = fraud.FraudModel().pipelines[variant].predict_proba(part[card["variants"][variant]["features"]])[:, 1]
    measured = fraud_training.measure(part[fraud.TARGET].to_numpy(), score, card["variants"][variant]["thresholds"])

    assert (measured["confusion"], measured["pr_auc"]) == (card["variants"][variant]["test"]["confusion"], pytest.approx(card["variants"][variant]["test"]["pr_auc"]))


def test_f17_report_shows_false_alerts_for_low_counts(card):
    assert {row["contacts"]: row["honest_customers"] > 0 for row in card["honest_customers_by_contacts"]} == dict.fromkeys(["missing", "zero", "1-10", "11-100", "over 100"], True)
