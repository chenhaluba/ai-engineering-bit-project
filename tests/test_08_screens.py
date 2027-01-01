"""The screens load and act through a real server. This checks their data and wording; how they look was checked in a browser."""
from __future__ import annotations

import asyncio

import gradio as gr
import pytest
from serving import served  # noqa: F401  (a fixture)

from bitpay.client import BitpayClient
from bitpay.ui import application, customer, parts, presentation, staff

SCREENS = {"C001": (customer.wallet, customer.funding, customer.history, customer.transfers, customer.offers), "R002": (staff.representative,), "FRAUD1": (staff.reviewer,),
           "ADMIN1": (staff.manager,)}


def load(bank, user, build):
    """Build one screen and load it as this user."""
    with gr.Blocks(), gr.Tabs():
        screen = build(gr.State(None))

    async def session():
        return await screen.refresh(await BitpayClient.login(bank.url, user, bank.passwords[user]))

    return screen, asyncio.run(session())


@pytest.mark.parametrize(("user", "build"), [(user, build) for user, builds in SCREENS.items() for build in builds])
def test_screen_loads_one_answer_per_component(served, user, build):  # noqa: F811
    screen, loaded = load(served, user, build)

    assert len(loaded) == len(screen.outputs) and "לא בוצעה" not in str(loaded)


def test_pending_transfer_is_not_shown_as_completed(served):  # noqa: F811
    served.send("C001", "C002", 5_000)

    assert all(words in load(served, "C001", customer.history)[1][0] for words in ("ממתינה לאישור המקבל", "לא עבר כסף"))


def test_reviewer_sees_that_a_withdrawal_has_no_score(served):  # noqa: F811
    draft = served.app.withdrawals.prepare(served.user("C001"), 1_000, "w")
    served.app.withdrawals.confirm(served.user("C001"), draft["operation_id"], draft["row_version"], 1_000)

    assert "אינו תומך" in str(load(served, "FRAUD1", staff.reviewer)[1])


def test_draft_form_confirms_exactly_what_was_shown(served):  # noqa: F811
    with gr.Blocks():
        form = parts.DraftForm(gr.State(None), ("prepare_transfer", "confirm_transfer"), {"recipient_id": gr.Textbox()}, gr.Textbox())

    async def session():
        client = await BitpayClient.login(served.url, "C001", served.passwords["C001"])
        shown = await form._prepare(client, "k", "50.00", "C002")

        return shown, await form._confirm(client, shown[1], "k")

    shown, confirmed = asyncio.run(session())

    assert ("50.00" in shown[0], "טרם אושרה" in shown[0], "המקבל צריך לאשר" in confirmed[0], confirmed[1]) == (True, True, True, None)


def test_lost_connection_is_reported_as_unknown_and_keeps_the_draft():
    with gr.Blocks():
        form = parts.DraftForm(gr.State(None), ("prepare_transfer", "confirm_transfer"), {}, gr.Textbox())

    gone = BitpayClient("http://127.0.0.1:9", "token", "CUSTOMER", "C001")
    draft = {"operation_id": "OP-1", "row_version": 1, "amount_agorot": 100}
    message, kept, _, key = asyncio.run(form._confirm(gone, draft, "same-key"))

    assert ("לא ידוע" in message, kept, key) == (True, draft, "same-key")


def test_table_cells_are_escaped():
    assert "<script>" not in presentation.table("t", ["h"], [["<script>alert(1)</script>"]], "")


def test_whole_application_builds():
    assert len(application.build("http://127.0.0.1:9").fns) > 0
