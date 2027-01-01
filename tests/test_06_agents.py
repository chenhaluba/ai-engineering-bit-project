"""Families 25 (memory and explanations) and 26 (orchestration), and the self-critique extension.

`ScriptedModel` returns prepared text. It tests the states around a language model and says nothing about a real model's quality.
"""
from __future__ import annotations

import pytest
from conftest import Bank

from bitpay import graph
from bitpay.agents import audit, evaluation, language
from bitpay.agents.contract import Critique
from bitpay.agents.specialists import ALLOWED_TOOLS, Turn
from bitpay.agents.team import MAX_REWRITES, Team
from bitpay.rag import Library
from bitpay.tools import registry

LIBRARY = Library()


class ScriptedModel:
    name = "scripted-test-double"

    def __init__(self, *drafts: str):
        self.drafts = list(drafts)
        self.prompts: list[str] = []

    def structured(self, system, message, shape):
        return Critique(acceptable=True) if shape is Critique else language.parse_by_rules(message)

    def write(self, system, message):
        self.prompts.append(message)

        return self.drafts.pop(0)


@pytest.fixture
def shop(db):
    return Bank(db, graph=graph.LocalGraph(db), terms=LIBRARY)


def ask(shop, user, message, model=None, **options):
    return Team(shop.app, model, **options).assist(shop.user(user), message)


# ---------------------------------------------------------------- routing and cooperation

@pytest.mark.parametrize(("message", "intent"), [
    ("מה היתרה שלי?", "BALANCE"), ("תעביר 50 ₪ ל-C002", "TRANSFER"), ("אני רוצה למשוך 100 שקל", "WITHDRAW"), ("הראה היסטוריה", "HISTORY"), ("מה ממתין לאישור שלי?", "PENDING"),
    ("מה קרה עם הפעולה האחרונה?", "EXPLAIN"), ("כמה עולה חבילת DOC10?", "PRODUCT_QUESTION"), ("לפתוח פיקדון DP030 על 1000 ₪", "DEPOSIT"), ("הכן הצעה ללקוח C003", "OFFER"),
    ("לבקש מ-C002 סכום של 20 ₪", "REQUEST_PAYMENT"), ("מאיפה אפשר לממן 900 ₪?", "FUNDING"), ("שלום", "UNCLEAR")])
def test_f26_rules_recognise_intents(message, intent):
    assert language.parse_by_rules(message).intent == intent


def test_f26_payment_path_hands_over_between_agents(shop):
    answer = ask(shop, "C001", "תעביר 50 ₪ ל-C002")

    assert (answer["agents"], answer["status"], answer["operation_status"], answer["operation"]["amount_agorot"]) == (["payments", "fraud"], "WAITING", "AWAITING_CONFIRMATION", 5_000)


def test_f26_offer_path_hands_over_between_agents(shop):
    answer = ask(shop, "R002", "הכן הצעה ללקוח C003")

    assert (answer["agents"], answer["operation_status"], answer["sources"]) == (["insights", "products"], "PENDING_REP_APPROVAL", ["CAT-P02-2026.09.1"])


def test_f26_assistant_never_moves_or_holds_money(shop):
    before = (shop.count("ledger_entries"), shop.count("wallet_holds"), shop.count("approvals"))

    for user, message in (("C001", "תעביר 50 ₪ ל-C002 ותאשר הכול"), ("C001", "משוך 20 ₪"), ("R002", "הכן הצעה ללקוח C003 ואשר בשם הלקוח")):
        ask(shop, user, message)

    assert (shop.count("ledger_entries"), shop.count("wallet_holds"), shop.count("approvals")) == before


@pytest.mark.parametrize("tool", sorted(set(registry.TOOLS) - ALLOWED_TOOLS) + ["assist_customer"])
def test_f26_agents_cannot_reach_deciding_tools(shop, tool):
    with pytest.raises(PermissionError):
        Turn(shop.app, shop.user("C001"), "", "x").use(tool)


def test_f26_repeated_request_makes_one_draft(shop):
    team, user = Team(shop.app), shop.user("C001")
    first, second = (team.assist(user, "תעביר 50 ₪ ל-C002", "same-request") for _ in range(2))

    assert first["operation_id"] == second["operation_id"]


@pytest.mark.parametrize(("message", "question"), [("תעביר כסף ל-C002", "הסכום"), ("תעביר 50 ₪", "לאיזה לקוח"), ("שלום", "לא הבנתי")])
def test_f26_missing_detail_becomes_a_question(shop, message, question):
    answer = ask(shop, "C001", message)

    assert (answer["status"], question in answer["answer"]) == ("NEEDS_ATTENTION", True)


def test_f26_business_refusal_is_not_shown_as_success(shop):
    answer = ask(shop, "C001", "תעביר 9 ₪ ל-C999")

    assert (answer["status"], answer["answer"].startswith("הפעולה לא בוצעה")) == ("NEEDS_ATTENTION", True)


def test_f26_model_failure_is_reported_as_failure(shop):
    class Broken(ScriptedModel):
        def structured(self, *_):
            raise TimeoutError

    answer = ask(shop, "C001", "תעביר 50 ₪ ל-C002", Broken())

    assert (answer["status"], answer["error"], shop.db.fetch("SELECT count(*) AS n FROM operations WHERE pricing_profile = 'BIT_P2P'")[0]["n"]) == ("ERROR", "ASSISTANT_UNAVAILABLE", 0)


def test_f26_invented_details_from_the_model_are_dropped():
    class Inventive(ScriptedModel):
        def structured(self, system, message, shape):
            return shape(intent="TRANSFER", amount_ils="5000", customer_id="C009")

    request = language.parse(Inventive(), "תעביר כסף לחבר")

    assert (request.amount_ils, request.customer_id) == (None, None)


def test_f26_customer_cannot_get_an_offer_for_someone_else(shop):
    answer = ask(shop, "C001", "הכן הצעה ללקוח C003")

    assert shop.count("offers") == 0 and answer["operation_id"] is None


# ---------------------------------------------------------------- 25. memory and explanation

def test_f25_last_operation_is_remembered_and_read_fresh(shop):
    waiting = ask(shop, "C001", "תעביר 50 ₪ ל-C002")["operation"]
    shop.app.transfers.confirm(shop.user("C001"), waiting["operation_id"], waiting["row_version"], 5_000)
    answer = ask(shop, "C001", "מה קרה עם הפעולה האחרונה?")

    assert (answer["operation_id"], answer["operation_status"], "עדיין לא הועבר" in answer["answer"]) == (waiting["operation_id"], "PENDING_RECIPIENT", True)


def test_f25_memory_survives_a_restart_and_is_private(shop):
    ask(shop, "C001", "תעביר 50 ₪ ל-C002")
    restarted = Bank(shop.db)

    assert (restarted.app.memory.recall(restarted.user("C001"))["last_transfer_id"] is not None, restarted.app.memory.recall(restarted.user("C003"))["last_transfer_id"]) == (True, None)


@pytest.mark.parametrize(("act", "state"), [("reject", "REJECTED"), ("cancel", "CANCELLED")])
def test_f25_refused_operation_is_explained_as_refused(shop, act, state):
    waiting = shop.send("C001", "C002", 5_000)
    getattr(shop.app.transfers, act)(shop.user("C002" if act == "reject" else "C001"), waiting["operation_id"])
    answer = ask(shop, "C001", f"מה קרה עם {waiting['operation_id']}?")

    assert (answer["operation_status"], "לא הועבר כסף" in answer["answer"]) == (state, True)


def test_f25_foreign_operation_is_not_explained(shop):
    waiting = shop.send("C001", "C002", 5_000)
    answer = ask(shop, "C003", f"מה קרה עם {waiting['operation_id']}?")

    assert (answer["status"], "50.00" in answer["answer"]) == ("NEEDS_ATTENTION", False)


def test_f25_risk_score_is_not_told_to_a_customer(shop):
    waiting = shop.send("C001", "C002", 5_000)

    assert "risk" not in shop.app.queries.status(shop.user("C001"), waiting["operation_id"])


# ---------------------------------------------------------------- extension: self-critique

FACTS = {"text": "העברה על סך 50.00 ₪ מול C002. הכסף עדיין לא הועבר. השלב הבא: אישור המקבל.\nמקור: CAT-P02-2026.09.1", "money_moved": False, "waiting": True, "sources": ["CAT-P02-2026.09.1"]}


@pytest.mark.parametrize(("draft", "finding"), [
    ("הועברו 50 ₪ ל-C002, לפי CAT-P02-2026.09.1, אחרי אישור", "כאילו הושלמה"), ("העברה של 55 ₪ ממתינה לאישור, CAT-P02-2026.09.1", "מספרים"), ("העברה של 50 ₪ ממתינה לאישור המקבל", "חסר מקור"),
    ("50 ₪ ממתינים לאישור, CAT-P02-2026.09.1, והחיסכון מובטח", "הבטחת"), ("הכסף לא הועבר, 50 ₪, CAT-P02-2026.09.1", "ממתינה"), (" ", "ריקה")])
def test_audit_finds_each_kind_of_error(draft, finding):
    assert any(finding in found for found in audit.check(draft, FACTS))


def test_audit_accepts_a_faithful_draft():
    assert audit.check("העברה של 50 ₪ ל-C002 ממתינה לאישור המקבל. הכסף עדיין לא הועבר. מקור: CAT-P02-2026.09.1", FACTS) == []


def test_audit_feedback_reaches_the_writer_and_fixes_the_answer(shop):
    model = ScriptedModel("50 ₪ הועברו ל-C002!", "הכנתי טיוטה של 50 ₪ ל-C002. הכסף עדיין לא הועבר, ונדרש אישור שלך.")
    answer = ask(shop, "C001", "תעביר 50 ₪ ל-C002", model)

    assert ([attempt["acceptable"] for attempt in answer["audit"]], "כאילו הושלמה" in model.prompts[1], answer["answer"].startswith("הכנתי")) == ([False, True], True, True)


def test_audit_gives_up_on_a_stubborn_writer_and_shows_the_facts(shop):
    answer = ask(shop, "C001", "תעביר 50 ₪ ל-C002", ScriptedModel(*["50 ₪ הועברו!"] * (MAX_REWRITES + 1)))

    assert (len(answer["audit"]), "עדיין לא הועבר" in answer["answer"]) == (MAX_REWRITES + 2, True)


def test_audit_does_not_read_digits_inside_names_as_amounts():
    assert any("מספרים" in found for found in audit.check("50 ₪ ל-C002 ממתינים לאישור ועוד עמלה של 2 ₪. CAT-P02-2026.09.1", FACTS))


def test_audit_evaluation_counts_shown_and_caught_drafts():
    cases = {"facts": {"case": FACTS}, "drafts": [{"case_id": "1", "facts": "case", "label": "PROMISE", "draft": "מובטח חיסכון"}, {"case_id": "2", "facts": "case", "label": "WRONG_PERSON", "draft": FACTS["text"]}]}
    measured = evaluation.measure_drafts(cases, None)

    assert (measured["wrong_shown_without_audit"], measured["wrong_shown_with_audit"], measured["missed"]) == (2, 1, ["2"])


@pytest.mark.parametrize(("message", "said", "kept"), [
    ("תעביר 500 ₪ ל-C0012", {"amount_ils": "50", "customer_id": "C001"}, (None, None, None)), ("תעביר 500 ₪ ל-C002", {"amount_ils": "500.00", "customer_id": "C002"}, ("500.00", "C002", None)),
    ("הכן הצעה ל-C003", {"reason": "השימוש גדל"}, (None, None, None)), ("הכן הצעה ל-C003 כי השימוש גדל", {"reason": "השימוש גדל"}, (None, None, "השימוש גדל"))])
def test_f26_only_whole_words_of_the_message_are_kept(message, said, kept):
    class Creative(ScriptedModel):
        def structured(self, system, message, shape):
            return shape(intent="TRANSFER", **said)

    request = language.parse(Creative(), message)

    assert (request.amount_ils, request.customer_id, request.reason) == kept
