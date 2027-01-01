"""Families 18, 19 and 20: documents, relations and human decisions around an offer.

The graph answers come from LocalGraph: the delivered mapping, ontology and query files over the real tables, without the Ontop server.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timedelta, timezone

import pytest
from conftest import Bank

from bitpay import graph, rag
from bitpay.errors import DomainError, Forbidden, NotEligible, SourceMissing, StaleVersion, Unavailable, WrongState
from bitpay.rag import Library
from bitpay.rag_evaluation import INJECTED_MANIFEST, evaluate

LIBRARY = Library()
AT = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)
CUSTOMER, REP = "C003", "R002"  # twelve digital certificates a month on PAYG, in branch B001


@pytest.fixture
def shop(db):
    return Bank(db, graph=graph.LocalGraph(db), terms=LIBRARY)


def offer(shop, customer=CUSTOMER, product="P02", key="offer", reason=None):
    representative = REP if shop.db.fetch("SELECT branch_id FROM customers WHERE customer_id = %s", (customer,))[0]["branch_id"] == "B001" else "R004"

    return shop.app.offers.prepare_service(shop.user(representative), customer, product, key, reason)


def approved(shop, **choices):
    draft = offer(shop, **choices)

    return shop.app.offers.decide_as_rep(shop.user(REP), draft["offer_id"], 1, "APPROVED")


def ask(shop, query_id, customer=CUSTOMER):
    return shop.app.graph.ask(query_id, customer, shop.now())


def catalog(db, plan="DOC10"):
    plan_row = db.fetch("SELECT * FROM pricing_plans WHERE plan_id = %s", (plan,))[0]

    return db.fetch("SELECT * FROM products WHERE product_id = %s", (plan_row["covered_product_id"],))[0], plan_row


@pytest.fixture
def changed_library(tmp_path):
    """A copy of the service documents whose P02 file can be edited, with or without an updated hash."""
    def build(old: str, new: str, rehash: bool = True) -> Library:
        folder = tmp_path / "docs"
        shutil.copytree(rag.MANIFESTS[0].parent, folder)
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        entry = next(item for item in manifest["documents"] if item["document_id"].startswith("CAT-P02"))
        text = (folder / entry["path"]).read_text(encoding="utf-8")
        assert old in text
        (folder / entry["path"]).write_bytes(text.replace(old, new).encode())
        entry["sha256"] = hashlib.sha256((folder / entry["path"]).read_bytes()).hexdigest() if rehash else entry["sha256"]
        (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        return Library((folder / "manifest.json",), index_file=None)

    return build


# ---------------------------------------------------------------- 18. documents

def test_f18_evaluation_questions():
    for method, outcome in evaluate()["methods"].items():
        assert (outcome["questions"] >= 12, outcome["correct_refusals"], outcome["found_in_first_three"]) == (True, outcome["unanswerable"], outcome["answerable"]), method


def test_f18_every_passage_carries_its_source_and_version():
    passage = LIBRARY.search("כמה עולה חבילת DOC10 לחודש?", AT)["passages"][0]

    assert all(passage[name] for name in ("document_id", "terms_version", "valid_from", "valid_to", "status", "content_sha256"))


def test_f18_archive_and_old_transfer_price_are_not_indexed():
    assert not [chunk for chunk in LIBRARY.chunks if chunk.product_id == "P01"]


@pytest.mark.parametrize(("day", "valid"), [("2026-08-31", False), ("2026-09-01", True), ("2027-08-31", True), ("2027-09-01", False)])
def test_f18_validity_dates_are_inclusive(day, valid):
    assert any(chunk.product_id == "P02" for chunk in LIBRARY.valid_chunks(datetime.fromisoformat(day).date())) is valid


def test_f18_terms_agree_with_the_catalog(db):
    assert [LIBRARY.verify_service(*catalog(db, plan), AT) for plan in ("DOC10", "ASSIST4")] == [["CAT-P02-2026.09.1"], ["CAT-P03-2026.09.1"]]


@pytest.mark.parametrize("product", ["DP007", "DP030", "DP090"])
def test_f18_deposit_terms_agree_with_the_catalog(db, product):
    row = db.fetch("SELECT * FROM deposit_products WHERE deposit_product_id = %s", (product,))[0]

    assert LIBRARY.verify_deposit(row, AT) == [f"DOC-{product}-2026.12.1"]


def test_f18_conflicting_price_blocks_the_offer(db, changed_library):
    with pytest.raises(SourceMissing, match="סותר"):
        changed_library("| DOC10 | 30 ₪", "| DOC10 | 25 ₪").verify_service(*catalog(db), AT)


def test_f18_changed_file_is_not_used(db, changed_library):
    with pytest.raises(SourceMissing, match="אין מסמך תקף"):
        changed_library("30 ₪", "1 ₪", rehash=False).verify_service(*catalog(db), AT)


def test_f18_expired_terms_block_the_offer(db):
    with pytest.raises(SourceMissing):
        LIBRARY.verify_service(*catalog(db), datetime(2027, 9, 2, tzinfo=timezone.utc))


def test_f18_instruction_inside_a_document_is_quarantined():
    library = Library((*rag.MANIFESTS, INJECTED_MANIFEST), index_file=None)

    assert (any("FREE" in chunk.text for chunk in library.chunks), library.rejected[-1].reason.startswith("INSTRUCTION_LIKE_TEXT")) == (False, True)


def test_f18_no_valid_document_means_no_offer(db):
    bank = Bank(db, graph=graph.LocalGraph(db), terms=Library((), index_file=None))

    with pytest.raises(SourceMissing):
        offer(bank)


# ---------------------------------------------------------------- 19. relations

@pytest.mark.parametrize("query_id", graph.QUERIES)
def test_f19_every_query_runs(shop, query_id):
    assert isinstance(ask(shop, query_id), list)


def test_f19_silent_graph_does_not_open_the_way(db):
    class Silent:
        def ask(self, *_):
            return []

    with pytest.raises(Unavailable):
        offer(Bank(db, graph=Silent(), terms=LIBRARY))


def test_f19_query_text_cannot_be_supplied():
    for query_id, customer in (("DROP", "C001"), ("blockers", 'C001") } #')):
        with pytest.raises(DomainError):
            graph.sparql(query_id, customer, AT)


def test_f19_pending_transfer_with_its_hold(shop):
    waiting = shop.send("C001", "C003", 5_000)
    found = ask(shop, "pending_transfers")

    assert [(row["recordId"], row["senderId"], row["recipientId"], row["heldAgorot"]) for row in found] == [(waiting["operation_id"], "C001", "C003", 5_000)]


def test_f19_existing_products_are_known(shop):
    assert {(row["productId"], row["planId"]) for row in ask(shop, "active_products")} >= {("P02", "PAYG")}


def test_f19_transfer_packages_are_never_available(shop):
    assert {row["planId"] for row in ask(shop, "available_plans")} <= {"DOC10", "ASSIST4"}


def test_f19_open_case_blocks_marketing(shop):
    with pytest.raises(NotEligible) as refusal:
        shop.app.offers._check_relationship("C005", ("P02", "DOC10"), shop.now(), proactive=True, new_reason=None)

    assert refusal.value.details["blockers"] == ["SC0001"]


def test_f19_resolved_case_stops_blocking(shop):
    branch = shop.db.fetch("SELECT branch_id FROM customers WHERE customer_id = 'C005'")[0]["branch_id"]
    shop.app.relationship.resolve_service_case(shop.user("R002" if branch == "B001" else "R004"), "SC0001", "הטיפול הושלם")

    assert ask(shop, "blockers", "C005") == []


def test_f19_missing_marketing_consent_blocks(shop):
    assert [row["kind"] for row in ask(shop, "blockers", "C007")] == ["NO_MARKETING_CONSENT"]


def test_f19_contact_refusal_blocks_a_new_offer(shop):
    shop.app.relationship.set_contact_permission(shop.user(CUSTOMER), "DENIED", True, True)

    with pytest.raises(NotEligible, match="DO_NOT_CONTACT"):
        offer(shop)


def test_f19_existing_plan_is_not_offered_again(shop):
    chosen = approved(shop)
    shop.app.offers.accept(shop.user(CUSTOMER), chosen["offer_id"], 1)
    shop.app.advance_clock(shop.user("ADMIN1"), datetime(2027, 1, 1, tzinfo=timezone.utc))

    with pytest.raises(NotEligible):
        shop.app.offers._check_relationship(CUSTOMER, ("P02", "DOC10"), shop.now(), proactive=True, new_reason=None)


def test_f19_open_follow_up_task_comes_before_a_new_offer(shop):
    chosen = approved(shop)
    shop.app.offers.decline(shop.user(CUSTOMER), chosen["offer_id"], 1, "לא עכשיו", "ALLOWED")

    with pytest.raises(NotEligible, match="משימת שימור"):
        offer(shop, key="again", reason="השימוש גדל")


def test_f19_declined_offer_needs_a_new_reason(shop):
    chosen = approved(shop)
    shop.app.offers.decline(shop.user(CUSTOMER), chosen["offer_id"], 1, "לא עכשיו", "ALLOWED")
    task = ask(shop, "follow_ups")[0]
    shop.app.relationship.update_follow_up(shop.user(REP), task["recordId"], 1, "DONE", "שוחחנו")

    with pytest.raises(NotEligible, match="סיבה חדשה"):
        offer(shop, key="again")

    assert offer(shop, key="again", reason="השימוש גדל")["evidence_ids"][-1] == f"DECLINED-{chosen['offer_id']}"


def test_f19_interaction_is_visible_with_its_representative(shop):
    shop.app.relationship.record_interaction(shop.user(REP), CUSTOMER, {"purpose": "SERVICE", "channel": "PHONE_SIMULATION", "summary": "בירור חשבון"}, "call")

    assert [(row["representativeId"], row["summary"]) for row in ask(shop, "interactions")] == [("R002", "בירור חשבון")]


def test_f19_liquidity_answers_are_visible(shop):
    assert ask(shop, "deposits_liquidity", "C003")[0]["allowsLock"] is False


# ---------------------------------------------------------------- 20. two human decisions

def test_f20_offer_shows_rule_sources_and_calculation(shop):
    draft = offer(shop)

    assert (draft["trigger_rule"], draft["source_document_ids"], draft["calculation"]["current_cost_agorot"], draft["calculation"]["proposed_cost_agorot"]) == (
        "CHEAPER_PLAN", ["CAT-P02-2026.09.1"], 6_000, 4_000)


def test_f20_customer_cannot_accept_before_the_representative(shop):
    draft = offer(shop)

    with pytest.raises(WrongState):
        shop.app.offers.accept(shop.user(CUSTOMER), draft["offer_id"], 1)


def test_f20_only_the_same_version_is_accepted(shop):
    chosen = approved(shop)

    with pytest.raises(StaleVersion):
        shop.app.offers.accept(shop.user(CUSTOMER), chosen["offer_id"], 2)


def test_f20_representative_cannot_accept_for_the_customer(shop):
    chosen = approved(shop)

    with pytest.raises(Forbidden):
        shop.app.offers.accept(shop.user(REP), chosen["offer_id"], 1)


def test_f20_other_branch_cannot_approve(shop):
    draft = offer(shop)

    with pytest.raises(Forbidden):
        shop.app.offers.decide_as_rep(shop.user("R004"), draft["offer_id"], 1, "APPROVED")


def test_f20_accepted_plan_starts_next_month_and_keeps_history(shop):
    chosen = approved(shop)
    shop.app.offers.accept(shop.user(CUSTOMER), chosen["offer_id"], 1)
    before = {row["planId"] for row in ask(shop, "active_products") if row["productId"] == "P02"}
    shop.app.advance_clock(shop.user("ADMIN1"), datetime(2027, 1, 1, tzinfo=timezone.utc))
    rows = shop.db.fetch("SELECT plan_id, effective_from, effective_to FROM customer_products WHERE customer_id = %s AND product_id = 'P02' ORDER BY effective_from", (CUSTOMER,))

    assert (before, [row["plan_id"] for row in rows], rows[0]["effective_to"] == rows[1]["effective_from"]) == ({"PAYG"}, ["PAYG", "DOC10"], True)


def test_f20_repeated_acceptance_schedules_one_change(shop):
    chosen = approved(shop)

    for _ in range(2):
        shop.app.offers.accept(shop.user(CUSTOMER), chosen["offer_id"], 1)

    assert shop.count("plan_change_orders") == 1


@pytest.mark.parametrize(("permission", "case", "task"), [("ALLOWED", "OPEN", "OPEN"), ("UNKNOWN", "WAITING_CONTACT_PERMISSION", "WAITING_CONTACT_PERMISSION"), ("DENIED", "CONTACT_BLOCKED", None)])
def test_f20_decline_keeps_the_plan_and_opens_a_case(shop, permission, case, task):
    chosen = approved(shop)
    plans = shop.db.fetch("SELECT * FROM customer_products ORDER BY assignment_id")
    shop.app.offers.decline(shop.user(CUSTOMER), chosen["offer_id"], 1, None, permission)
    cases, tasks = shop.db.fetch("SELECT * FROM retention_cases"), shop.db.fetch("SELECT * FROM follow_up_tasks WHERE source_offer_id = %s", (chosen["offer_id"],))

    assert (shop.db.fetch("SELECT * FROM customer_products ORDER BY assignment_id") == plans, cases[0]["case_status"], cases[0]["assigned_retention_rep_id"], cases[0]["decline_reason"],
            tasks[0]["status"] if tasks else None) == (True, case, "R002", None, task)


def test_f20_rejected_draft_is_not_a_customer_refusal(shop):
    draft = offer(shop)
    shop.app.offers.decide_as_rep(shop.user(REP), draft["offer_id"], 1, "REJECTED", "ניסוח")

    assert (shop.count("retention_cases"), shop.app.offers.visible(shop.user(CUSTOMER))) == (0, [])


def test_f20_silence_is_neither_yes_nor_no(shop):
    chosen = approved(shop)
    shop.move_clock(timedelta(days=8))

    assert (shop.app.offers.accept(shop.user(CUSTOMER), chosen["offer_id"], 1)["status"], shop.count("plan_change_orders"), shop.count("retention_cases")) == ("NO_RESPONSE", 0, 0)


# ---------------------------------------------------------------- consent, one plan offer at a time, and liquidity answers
@pytest.mark.parametrize(("stored", "case"), [("DENIED", "CONTACT_BLOCKED"), ("ALLOWED", "OPEN")])
def test_f20_decline_without_an_answer_keeps_the_earlier_permission(shop, stored, case):
    shop.app.relationship.set_contact_permission(shop.user(CUSTOMER), stored, False, True)
    chosen = approved(shop)
    shop.app.offers.decline(shop.user(CUSTOMER), chosen["offer_id"], 1)

    assert (shop.db.fetch("SELECT follow_up_permission FROM customers WHERE customer_id = %s", (CUSTOMER,))[0]["follow_up_permission"],
            shop.db.fetch("SELECT case_status FROM retention_cases")[0]["case_status"]) == (stored, case)


def test_f20_permission_given_while_declining_reaches_the_lake(shop):
    chosen = approved(shop)
    shop.app.offers.decline(shop.user(CUSTOMER), chosen["offer_id"], 1, None, "DENIED")
    sent = shop.db.fetch("SELECT event->'payload'->>'follow_up_permission' AS permission FROM outbox WHERE message_key = %s ORDER BY created_at DESC LIMIT 1", (f"CUSTOMER:{CUSTOMER}",))

    assert sent[0]["permission"] == "DENIED"


def test_f20_task_that_opens_later_gets_a_date(shop):
    chosen = approved(shop)
    shop.app.offers.decline(shop.user(CUSTOMER), chosen["offer_id"], 1, None, "UNKNOWN")
    shop.app.relationship.set_contact_permission(shop.user(CUSTOMER), "ALLOWED", False, True)
    task = shop.db.fetch("SELECT status, due_at FROM follow_up_tasks WHERE source_offer_id = %s", (chosen["offer_id"],))[0]

    assert task["status"] == "OPEN" and task["due_at"] is not None


def test_f20_second_plan_offer_waits_for_the_first(shop):
    offer(shop)

    with pytest.raises(NotEligible, match="הצעה פתוחה"):
        offer(shop, key="second")


def test_f20_no_plan_offer_while_a_change_is_scheduled(shop):
    chosen = approved(shop)
    shop.app.offers.accept(shop.user(CUSTOMER), chosen["offer_id"], 1)

    with pytest.raises(NotEligible, match="מתוזמנת"):
        offer(shop, key="second")
