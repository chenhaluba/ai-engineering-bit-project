"""Families 23 and 24, without containers: the event contract, the relay, the reference projection and the semantic client.

These tests do not prove Kafka, Flink, Iceberg, Doris, Cube or Superset. Those checks are in test_10_lake_containers.py.
"""
from __future__ import annotations

import json
import random
import re
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from conftest import ILS, Bank, ScriptedRisk

from bitpay.config import ROOT, read_env_file
from bitpay.errors import Forbidden, InvalidInput, Unavailable
from bitpay.fraud import FeatureBuilder, ModelRiskEngine
from bitpay.lake import recovery, relay
from bitpay.lake.dashboards import CHARTS, DATASETS, leaks
from bitpay.lake.projection import Message, Projection
from bitpay.lake.reconcile import differences, event_totals, ledger_totals
from bitpay.lake.verify import event_reader, ledger_reader, shaped, trace
from bitpay.scenario import OPERATION_TYPES, Scenario
from bitpay.semantic import REPORTS, CubeClient, CubeMetrics

SECRET = "cube-test-secret-that-is-long-enough-0000"


@pytest.fixture
def bank(db):
    return Bank(db)


def published(db):
    return [Message(row["topic"], row["message_key"], relay.message(row["event"])) for row in db.fetch("SELECT * FROM outbox ORDER BY outbox_id")]


class BrokenProducer:
    """Accepts messages and confirms only the first `confirmed` of them, like a broker that stops answering."""

    def __init__(self, confirmed):
        self.confirmed = confirmed

    def produce(self, topic, value, key, on_delivery):
        self.confirmed -= 1
        on_delivery(None if self.confirmed >= 0 else "timed out", None)

    def flush(self, timeout):
        return 0


# ---------------------------------------------------------------- 23. events to lake

def test_f23_six_operation_types_keep_id_amount_status_and_profile(bank):
    posted, lake = Scenario(bank.app).run(), recovery.LocalLake()
    recovery.catch_up(bank.db, lake)
    rows = trace(posted, {"ledger": ledger_reader(bank.db), "event": event_reader(bank.db), "projection": lambda operation_id: shaped(lake.read_operation(operation_id))})

    assert {row["operation_type"]: row["agree"] for row in rows} == dict.fromkeys(OPERATION_TYPES, True)


def test_f23_totals_from_events_equal_the_ledger(bank):
    Scenario(bank.app).run()

    assert recovery.catch_up(bank.db, recovery.LocalLake())["differences"] == {}


def test_f23_operation_is_pending_before_it_is_published(bank):
    operation_id, lake = bank.transfer("C001", "C002", 50 * ILS)["operation_id"], recovery.LocalLake()

    assert trace({"TRANSFER": operation_id}, {"projection": lambda wanted: shaped(lake.read_operation(wanted))})[0]["stages"] == {"projection": "PENDING"}


def test_f23_repeated_publishing_adds_nothing(bank):
    lake = recovery.LocalLake()
    bank.transfer("C001", "C002", 50 * ILS)
    first = recovery.catch_up(bank.db, lake)["found"]

    assert recovery.catch_up(bank.db, lake, repeat=True)["found"] == first


def test_f23_late_versions_do_not_overwrite_newer_ones(bank):
    bank.transfer("C001", "C002", 50 * ILS)

    assert recovery.rebuild(bank.db, recovery.LocalLake(), "newest_first")["differences"] == {}


@pytest.mark.parametrize("shuffle_seed", range(5))
def test_f23_any_arrival_order_gives_the_same_state(bank, shuffle_seed):
    bank.transfer("C001", "C002", 50 * ILS)
    messages = published(bank.db)
    expected = Projection().receive(messages)
    random.Random(shuffle_seed).shuffle(messages)

    assert Projection().receive(messages).operations == expected.operations


def test_f23_two_ledger_lines_are_one_transfer(bank):
    before = event_totals(Projection().receive(published(bank.db)))
    bank.transfer("C001", "C002", 50 * ILS)
    after = event_totals(Projection().receive(published(bank.db)))

    assert {name: after[name] - before[name] for name in ("posted_transfers", "posted_transfer_agorot", "ledger_lines")} == {"posted_transfers": 1, "posted_transfer_agorot": 5_000, "ledger_lines": 2}


def test_f23_same_id_with_other_content_is_rejected(bank):
    first = published(bank.db)[0]
    changed = Message(first.topic, first.key, relay.message({**json.loads(first.payload), "correlation_id": "COR-OTHER"}))

    assert Projection().receive([first, changed]).rejected[0][1] == "conflicting_duplicate_event_id"


@pytest.mark.parametrize(("change", "reason"), [
    ({"schema_version": "9"}, "unsupported_schema_version"), ({"event_id": None}, "missing_field"), ({"occurred_at": "yesterday"}, "bad_timestamp"),
    ({"operation_type": "GIFT"}, "unknown_operation_type"), ({"operation_version": 0}, "bad_version"), ({"amounts_agorot": {"principal": -5}}, "bad_amount"),
    ({"amounts_agorot": {"principal": 1.5}}, "bad_amount"), ({"ledger_transaction_id": None}, "posting_without_ledger"), ({"operation_id": "OP-OTHER"}, "bad_message_key")])
def test_f23_damaged_operation_is_set_aside_with_a_reason(bank, change, reason):
    original = next(message for message in published(bank.db) if message.topic == "payment-operations")
    damaged = Message(original.topic, original.key, relay.message({**json.loads(original.payload), **change}))

    assert Projection().receive([damaged]).rejected[0][1] == reason


def test_f23_text_that_is_not_json_is_set_aside():
    assert Projection().receive([Message("business-entities", "X", b"{broken")]).rejected == [(None, "invalid_json")]


def test_f23_every_event_of_a_full_run_is_valid(bank):
    Scenario(bank.app).run()

    assert Projection().receive(published(bank.db)).rejected == []


def test_f23_every_business_event_names_its_customer(bank):
    """Without it the record would disappear from every branch report."""
    Scenario(bank.app).run()
    silent = {json.loads(message.payload)["entity_type"] for message in published(bank.db) if message.topic == "business-entities" and not json.loads(message.payload)["payload"].get("customer_id")}

    assert silent == {"ACTIVITY_LIMITS"}


def test_f23_expired_review_is_published_as_closed(db):
    bank = Bank(db, ScriptedRisk("REVIEW"))
    bank.send("C001", "C002", 50 * ILS)
    bank.move_clock(timedelta(days=8))
    bank.app.run_due_work(bank.user("ADMIN1"))
    reviews = [event for (kind, _), event in Projection().receive(published(db)).entities.items() if kind == "FRAUD_REVIEW"]

    assert [review["payload"]["review_status"] for review in reviews] == ["CLOSED_UNRESOLVED"]


def test_f23_unconfirmed_draft_is_not_a_difference(bank):
    bank.app.transfers.prepare(bank.user("C001"), "C002", 50 * ILS, "draft-only")

    assert recovery.catch_up(bank.db, recovery.LocalLake())["differences"] == {}


# ---------------------------------------------------------------- relay

def test_f23_unconfirmed_events_stay_in_the_outbox(bank):
    waiting = bank.count("outbox")

    with pytest.raises(ConnectionError):
        relay.Relay(bank.db, BrokenProducer(3)).drain()

    assert bank.db.fetch("SELECT count(*) AS waiting FROM outbox WHERE published_at IS NULL")[0]["waiting"] == waiting - 3


def test_f23_confirmed_events_are_not_sent_again(bank):
    recovery.catch_up(bank.db, recovery.LocalLake())

    assert recovery.catch_up(bank.db, recovery.LocalLake())["events_published"] == 0


# ---------------------------------------------------------------- recovery extension

def test_recovery_restores_a_damaged_lake(bank):
    lake = recovery.LocalLake()
    Scenario(bank.app).run()
    recovery.catch_up(bank.db, lake)
    lake.projection.operations.popitem()
    lake.projection.ledger_lines.clear()
    damaged = differences(ledger_totals(bank.db), lake.totals())
    repaired = recovery.rebuild(bank.db, lake)

    assert (bool(damaged), repaired["differences"]) == (True, {})


def test_recovery_changes_nothing_in_the_ledger(bank):
    bank.transfer("C001", "C002", 50 * ILS)
    before = bank.db.fetch("SELECT * FROM ledger_entries ORDER BY ledger_transaction_id, line_no")
    recovery.rebuild(bank.db, recovery.LocalLake())

    assert bank.db.fetch("SELECT * FROM ledger_entries ORDER BY ledger_transaction_id, line_no") == before


def test_recovery_reports_a_missing_event(bank):
    bank.transfer("C001", "C002", 50 * ILS)
    lost = [message for message in published(bank.db) if b'"TRANSFER_POSTED"' not in message.payload]

    assert "posted_transfer_agorot" in differences(ledger_totals(bank.db), event_totals(Projection().receive(lost)))


# ---------------------------------------------------------------- 24. reports through the semantic layer

class CubeAnswers:
    """Prepared HTTP answers. Keeps the requests, so a test can read the signed scope."""

    def __init__(self, *bodies):
        self.bodies = list(bodies)
        self.requests = []

    def post(self, _, **request):
        self.requests.append(request)
        body = self.bodies.pop(0)

        return type("Answer", (), {"json": staticmethod(lambda: body)})()

    def claims(self):
        return jwt.decode(self.requests[0]["headers"]["Authorization"], SECRET, algorithms=["HS256"])


def rows(**columns):
    return {"data": [{f"PaymentsTray.{name}": content for name, content in columns.items()}]}


def fresh(instant="2026-12-26T08:00:00.000"):
    return {"data": [{"Freshness.newest_recorded_at": instant}]}


def metrics(db, *bodies):
    http = CubeAnswers(*bodies)

    return CubeMetrics(db, CubeClient("http://cube", SECRET, http)), http


OPERATIONS_ROW = {"operation_type": "TRANSFER", "status": "POSTED", "pricing_profile": "BIT_P2P", "operations": "2", "principal": "12345"}


@pytest.mark.parametrize(("user_id", "expected"), [("ADMIN1", {"role": "admin"}), ("R002", {"role": "branch", "branch_id": "B001"}), ("R004", {"role": "branch", "branch_id": "B002"})])
def test_f24_scope_is_signed_from_the_server_identity(bank, user_id, expected):
    source, http = metrics(bank.db, rows(**OPERATIONS_ROW), fresh())
    source.report(bank.user(user_id), "operations")

    assert {name: claim for name, claim in http.claims().items() if name != "exp"} == expected


@pytest.mark.parametrize(("user_id", "report"), [("C001", "operations"), ("R002", "fraud"), ("FRAUD1", "operations")])
def test_f24_report_outside_the_role_is_refused(bank, user_id, report):
    with pytest.raises(Forbidden):
        metrics(bank.db)[0].report(bank.user(user_id), report)


def test_f24_unknown_report_is_refused(bank):
    with pytest.raises(InvalidInput):
        metrics(bank.db)[0].report(bank.user("ADMIN1"), "everything")


def test_f24_amounts_are_shown_in_shekels(bank):
    source, _ = metrics(bank.db, rows(**OPERATIONS_ROW), fresh())

    assert source.report(bank.user("ADMIN1"), "operations")["items"][0]["קרן"] == "123.45 ₪"


def test_f24_report_says_how_many_events_are_missing(bank):
    source, _ = metrics(bank.db, rows(**OPERATIONS_ROW), fresh("2020-01-01T00:00:00.000"))

    assert source.report(bank.user("ADMIN1"), "operations")["pending_events"] == bank.count("outbox")


def test_f24_slow_answer_is_waited_for(bank, monkeypatch):
    monkeypatch.setattr("bitpay.semantic.WAIT_SECONDS", 0)
    source, _ = metrics(bank.db, {"error": "Continue wait"}, rows(**OPERATIONS_ROW), fresh())

    assert len(source.report(bank.user("ADMIN1"), "operations")["items"]) == 1


@pytest.mark.parametrize("bodies", [({"error": "denied"},), (rows(**OPERATIONS_ROW), {"data": []})])
def test_f24_missing_answer_is_never_an_empty_report(bank, bodies):
    with pytest.raises(Unavailable):
        metrics(bank.db, *bodies)[0].report(bank.user("ADMIN1"), "operations")


def test_f24_features_read_only_the_senders_history(bank):
    now = datetime(2026, 12, 26, 8, tzinfo=timezone.utc)
    source, http = metrics(bank.db, rows(operation_id="OP-1", posted_at="2026-12-20T10:00:00.000", recipient_id="C002", principal_agorot="700"), fresh())
    history = source.outgoing("C001", now - timedelta(days=30), now)

    assert (http.claims()["customer_id"], history.transfers[0].amount_agorot) == ("C001", 700)


def test_f24_quiet_bank_is_not_stale(bank):
    """Everything arrived, and then an hour passed without events. The tray is current."""
    bank.db.fetch("UPDATE outbox SET created_at = created_at - interval '1 hour', event = jsonb_set(event, '{recorded_at}', to_jsonb('2026-12-01T00:00:00.123456Z'::text)) RETURNING 1")
    source, _ = metrics(bank.db, {"data": []}, fresh("2026-12-01T00:00:00.123"))
    ready = Bank(bank.db, ModelRiskEngine(FeatureBuilder(source)))
    ready.send("C001", "C002", 50 * ILS)

    assert "TRAY_DATA_STALE" not in bank.db.fetch("SELECT reason_codes FROM fraud_risk_assessments")[0]["reason_codes"]


# ---------------------------------------------------------------- definitions that containers will read

def tray_members():
    """The member names that each public tray includes, read from the model text."""
    text = (ROOT / "cube/model/bitpay.js").read_text(encoding="utf-8")
    shared = set(re.findall(r"^  (?:\w+: .*?, )?(\w+): [dk]", text[text.index("const recordDimensions"):text.index("// ----")], re.M)) | {"entity_id", "customer_id", "branch_id", "business_month"}
    bodies = {name: body for name, body in re.findall(r"cube\('(\w+)', \{(.*?)\n\}\);", text, re.S)}

    return {view: set(re.findall(r"(\w+): (?:d\(|key\(|count\(|sum\(|\{ sql)", bodies[base])) | (shared if "recordDimensions()" in bodies[base] else set())
            for view, base in re.findall(r"view\('(\w+)'.*?join_path: (\w+)", text, re.S)}


TRAYS = tray_members()
REQUIRED_TRAYS = {"CustomerTray", "DeviceContactsTray", "PaymentsTray", "BalanceTray", "UsageTray", "BillingTray", "CustomerProductTray", "ServiceTray", "DepositTray", "RiskTray", "OfferTray",
                  "FeeTray", "ActivityLimitsTray"}


def test_f24_all_trays_are_defined():
    assert REQUIRED_TRAYS <= set(TRAYS)


@pytest.mark.parametrize("name", sorted(REPORTS))
def test_f24_report_columns_exist_in_the_tray(name):
    assert {*REPORTS[name].dimensions, *REPORTS[name].measures} <= TRAYS[REPORTS[name].tray]


@pytest.mark.parametrize("name", sorted(DATASETS))
def test_f24_dashboard_columns_exist_in_the_tray(name):
    assert {*DATASETS[name].dimensions, *DATASETS[name].measures} <= TRAYS[DATASETS[name].tray]


@pytest.mark.parametrize("chart", CHARTS, ids=lambda chart: chart.dataset)
def test_f24_chart_uses_only_its_dataset(chart):
    used = {*chart.groups, *(re.search(r"\((\w+)\)", sql).group(1) for sql in chart.metrics.values())}

    assert used <= {*DATASETS[chart.dataset].dimensions, *DATASETS[chart.dataset].measures}


def test_f24_every_tray_row_is_limited_by_branch():
    views = re.findall(r"view\('(\w+)'(.*?)\}\);", (ROOT / "cube/model/bitpay.js").read_text(encoding="utf-8"), re.S)

    assert [name for name, body in views if "securityContext.branch_id" not in body] == ["Freshness"]


def test_f24_export_with_a_secret_is_refused():
    assert leaks({"databases/cube.yaml": b"password: s3cret", "charts/a.yaml": b"ok"}, ["s3cret"]) == ["databases/cube.yaml"]


def test_compose_settings_all_come_from_the_example():
    wanted = set(re.findall(r"\$\{(\w+)", (ROOT / "compose.yaml").read_text(encoding="utf-8")))

    assert wanted <= set(read_env_file(ROOT / "env.example"))


def test_compose_publishes_only_on_this_computer():
    ports = re.findall(r"- '([^']*:\d+)'$", (ROOT / "compose.yaml").read_text(encoding="utf-8"), re.M)

    assert ports and all(port.startswith("127.0.0.1:") for port in ports)
