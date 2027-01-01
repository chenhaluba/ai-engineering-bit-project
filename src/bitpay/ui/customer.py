"""The customer's screens: wallet, funding, history, transfers, offers."""
from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import gradio as gr

from ..client import BitpayClient
from ..clock import ISRAEL
from ..errors import InvalidInput
from ..identity import CUSTOMER
from . import presentation as show
from .parts import DraftForm, Screen, agorot, call, items, message_for, on_pick, picker, picker_update, show_choice

OWNERS = frozenset({CUSTOMER})
PERMISSIONS = [("אפשר לפנות אליי", "ALLOWED"), ("לא לפנות אליי", "DENIED"), ("לא החלטתי", "UNKNOWN")]
CUSTOMER_LABEL = "מזהה לקוח"


def _wallet_text(balance: dict, room: dict) -> tuple[str, str]:
    lead = f"<span class='lead-number'>{show.money(balance['available_agorot'])}</span>\n\nזמין לשימוש נכון ל־{show.when(balance['as_of'])}"
    details = (f"רשום בארנק: {show.money(balance['booked_agorot'])}. שמור לפעולות ממתינות: {show.money(balance['held_agorot'])}.\n\n"
               f"נעול בפיקדונות: {show.money(balance['deposit_principal_agorot'])}. ריבית צפויה: {show.money(balance['expected_interest_agorot'])}. עמלות שנצברו: {show.money(balance['accrued_fee_debt_agorot'])}.\n\n"
               f"נותר לשלוח היום {show.money(room['daily_send_left_agorot'])}, והחודש {show.money(room['monthly_send_left_agorot'])}. נותר לקבל השנה {show.money(room['annual_receive_left_agorot'])}.")

    return lead, details


def wallet(session: gr.State) -> Screen:
    with gr.Tab("הארנק שלי", id="wallet", visible=False) as tab:
        with gr.Row():
            lead = gr.Markdown(elem_classes="lead")
            details = gr.Markdown()

        deposits = gr.HTML()
        gr.Markdown("### משיכה\nהיעד מדומה. המודל אינו תומך במשיכות, ולכן כל משיכה עוברת לבודק.")
        amount = gr.Textbox(label="סכום למשיכה בשקלים", placeholder="100.00")
        withdrawal = DraftForm(session, ("prepare_withdrawal", "confirm_withdrawal"), {}, amount)

    async def refresh(client: BitpayClient) -> list:
        balance, room = await call(client, "get_balance"), await call(client, "get_activity_room")
        failed = next((answer for answer in (balance, room) if answer["status"] == "ERROR"), None)
        texts = (message_for(failed), "") if failed else _wallet_text(balance, room)

        return [*texts, show.deposit_table(items(await call(client, "get_deposits")))]

    screen = Screen(tab, OWNERS, refresh, [lead, details, deposits])
    withdrawal.confirmed.then(refresh, session, screen.outputs)

    return screen


def funding(session: gr.State) -> Screen:
    with gr.Tab("מקור מימון", id="funding", visible=False) as tab:
        gr.Markdown("### כמה צריך?")
        needed = gr.Textbox(label="סכום בשקלים", placeholder="250.00")
        find = gr.Button("הצגת מקורות")
        summary, sources = gr.Markdown(), gr.HTML()
        gr.Markdown("### טעינה מכרטיס מדומה\nהארנק מזוכה רק אחרי שחברת הכרטיס אישרה את החיוב.")
        card = gr.Dropdown([], label="כרטיס", interactive=True)
        charge = DraftForm(session, ("prepare_card_funding", "confirm_card_funding"), {"card_id": card}, gr.Textbox(label="סכום לטעינה בשקלים", placeholder="100.00"))
        gr.Markdown("### פדיון פיקדון שהבשיל")
        matured = picker("פיקדון")
        redeem, redeemed = gr.Button("החזרת הקרן והריבית לארנק"), gr.Markdown()

    async def find_sources(client: BitpayClient, text: str) -> tuple:
        try:
            answer = await call(client, "get_funding_sources", amount_agorot=agorot(text))
        except InvalidInput as problem:
            answer = {"status": "ERROR", **problem.as_dict()}

        return message_for(answer, lambda found: f"חסרים בארנק **{show.money(found['funding_gap_agorot'])}**. {found['note']}"), show.source_table(answer.get("sources", []))

    async def redeem_one(client: BitpayClient, position: dict) -> str:
        return message_for(await call(client, "redeem_deposit", deposit_position_id=position["deposit_position_id"]))

    async def refresh(client: BitpayClient) -> list:
        found = await call(client, "get_funding_sources", amount_agorot=1)
        cards = [(f"{row['card_id']} (פנוי {show.money(row['available_agorot'])})", row["card_id"]) for row in found.get("sources", []) if row["source"] == "CARD"]
        ready = [row for row in items(await call(client, "get_deposits")) if row["redeemable"]]

        return [gr.update(choices=cards, value=cards[0][1] if cards else None),
                *picker_update(ready, "deposit_position_id", lambda row: f"{row['deposit_position_id']}, קרן {show.money(row['principal_agorot'])}")]

    find.click(find_sources, [session, needed], [summary, sources])
    screen = Screen(tab, OWNERS, refresh, [card, *matured.outputs])
    on_pick(session, redeem, matured, redeemed, redeem_one).then(refresh, session, screen.outputs)
    charge.confirmed.then(refresh, session, screen.outputs)

    return screen


def history(session: gr.State) -> Screen:
    with gr.Tab("היסטוריה", id="history", visible=False) as tab:
        rows = gr.HTML()
        chosen = picker("פעולה להסבר")

        with gr.Row():
            explain, cancel, reconcile = gr.Button("הסבר הפעולה", variant="primary"), gr.Button("ביטול הפעולה"), gr.Button("בירור חיוב כרטיס")

        message = gr.Markdown()

    def by_tool(tool: str):
        async def run(client: BitpayClient, row: dict) -> str:
            return message_for(await call(client, tool, operation_id=row["operation_id"]))

        return run

    async def refresh(client: BitpayClient) -> list:
        found = items(await call(client, "get_transactions"))

        return [show.movement_table(found), *picker_update(found, "operation_id", lambda row: f"{row['type_name']}, {show.money(row['amount_agorot'])}, {show.status(row['status'])}, {row['operation_id']}")]

    screen = Screen(tab, OWNERS, refresh, [rows, *chosen.outputs])
    on_pick(session, explain, chosen, message, by_tool("explain_operation"))
    on_pick(session, cancel, chosen, message, by_tool("cancel_operation")).then(refresh, session, screen.outputs)
    on_pick(session, reconcile, chosen, message, by_tool("reconcile_card_funding")).then(refresh, session, screen.outputs)

    return screen


def transfers(session: gr.State) -> Screen:
    with gr.Tab("העברה ובקשת תשלום", id="transfers", visible=False) as tab:
        room = gr.Markdown()

        with gr.Row():
            with gr.Column():
                gr.Markdown("### שליחת כסף\nעמלת השולח היא 0. הכסף עובר רק אחרי שהמקבל מאשר.")
                recipient = gr.Textbox(label=CUSTOMER_LABEL, placeholder="C002")
                sending = DraftForm(session, ("prepare_transfer", "confirm_transfer"), {"recipient_id": recipient}, gr.Textbox(label="סכום בשקלים", placeholder="50.00"))

            with gr.Column():
                gr.Markdown("### העברות שמחכות לאישור שלי")
                arriving = picker("העברה")
                quote = gr.Markdown("אין העברות שמחכות לאישור.")

                with gr.Row():
                    approve, reject = gr.Button("אישור הסכום והעמלה", variant="primary"), gr.Button("דחייה")

                arrival_message = gr.Markdown()

        with gr.Row():
            with gr.Column():
                gr.Markdown("### בקשת תשלום\nבקשה אינה מחייבת ואינה שומרת כסף.")
                payer, asked, note = gr.Textbox(label=CUSTOMER_LABEL, placeholder="C002"), gr.Textbox(label="סכום בשקלים", placeholder="50.00"), gr.Textbox(label="הערה")
                ask, asked_message, key = gr.Button("שליחת הבקשה"), gr.Markdown(), gr.State(lambda: uuid4().hex)

            with gr.Column():
                gr.Markdown("### בקשות שהתקבלו")
                requests = picker("בקשה")

                with gr.Row():
                    pay, refuse = gr.Button("אישור התשלום"), gr.Button("דחיית הבקשה")

                request_message = gr.Markdown()

    async def approve_one(client: BitpayClient, row: dict) -> str:
        return message_for(await call(client, "approve_incoming_transfer", operation_id=row["operation_id"], fee_quote_version=row["fee_quote_version"], approved_amount_agorot=row["amount_agorot"]))

    async def reject_one(client: BitpayClient, row: dict) -> str:
        return message_for(await call(client, "reject_incoming_transfer", operation_id=row["operation_id"]))

    async def pay_one(client: BitpayClient, row: dict) -> str:
        return message_for(await call(client, "approve_payment_request", payment_request_id=row["operation_id"], approved_amount_agorot=row["amount_agorot"]))

    async def refuse_one(client: BitpayClient, row: dict) -> str:
        return message_for(await call(client, "reject_payment_request", payment_request_id=row["operation_id"]))

    async def ask_for(client: BitpayClient, other: str, text: str, words: str, attempt: str) -> tuple[str, str]:
        try:
            answer = await call(client, "request_payment", payer_id=other.strip().upper(), amount_agorot=agorot(text), idempotency_key=f"{attempt}:{other}:{text}", note=words)
        except InvalidInput as problem:
            answer = {"status": "ERROR", **problem.as_dict()}

        return message_for(answer), attempt if answer["status"] == "ERROR" else uuid4().hex

    async def refresh(client: BitpayClient) -> list:
        left = await call(client, "get_activity_room")
        text = message_for(left, lambda found: f"נותר לשלוח היום **{show.money(found['daily_send_left_agorot'])}**, והחודש **{show.money(found['monthly_send_left_agorot'])}**.")
        waiting, asked_of_me = items(await call(client, "get_pending_incoming_transfers")), items(await call(client, "get_payment_requests"))

        return [text, *picker_update(waiting, "operation_id", lambda row: f"{show.money(row['amount_agorot'])} מאת {row['customer_id']}"), show.incoming(waiting[0]) if waiting else "אין העברות שמחכות לאישור.",
                *picker_update(asked_of_me, "operation_id", lambda row: f"{show.money(row['amount_agorot'])} עבור {row['requester_customer_id']} {row['note'] or ''}")]

    screen = Screen(tab, OWNERS, refresh, [room, *arriving.outputs, quote, *requests.outputs])
    show_choice(arriving, quote, show.incoming, "אין העברות שמחכות לאישור.")
    ask.click(ask_for, [session, payer, asked, note, key], [asked_message, key])
    sending.confirmed.then(refresh, session, screen.outputs)

    for button, chosen, message, run in ((approve, arriving, arrival_message, approve_one), (reject, arriving, arrival_message, reject_one), (pay, requests, request_message, pay_one),
                                         (refuse, requests, request_message, refuse_one)):
        on_pick(session, button, chosen, message, run).then(refresh, session, screen.outputs)

    return screen


def offers(session: gr.State) -> Screen:
    with gr.Tab("הצעות וקשר", id="offers", visible=False) as tab:
        with gr.Row():
            with gr.Column():
                gr.Markdown("### הצעות עבורי")
                chosen = picker("הצעה")
                terms = gr.Markdown("אין הצעות כרגע.")
                accept = gr.Button("קבלת ההצעה", variant="primary")
                reason, permission = gr.Textbox(label="סיבת הסירוב (לא חובה)"), gr.Radio([("בלי לשנות את הבחירה הקודמת", ""), *PERMISSIONS], value="", label="האם לפנות שוב בעתיד?")
                decline, decision = gr.Button("סירוב להצעה"), gr.Markdown()

            with gr.Column():
                gr.Markdown("### בקשה לפתיחת פיקדון\nהפיקדון ייפתח אחרי אישור נציג וקבלה שלך.")
                product = gr.Radio(["DP007", "DP030", "DP090"], value="DP030", label="מוצר")
                principal = gr.Textbox(label="קרן בשקלים", placeholder="1000.00")
                request, request_message, key = gr.Button("בקשת הצעה לפיקדון"), gr.Markdown(), gr.State(lambda: uuid4().hex)

        with gr.Accordion("העדפות נזילות, קשר ועמלות", open=False), gr.Row():
            with gr.Column():
                lock, minimum = gr.Checkbox(label="מותר לנעול כסף בפיקדון"), gr.Textbox("0", label="יתרה נזילה מינימלית בשקלים")
                days, obligation = gr.Number(30, precision=0, label="ימי נעילה לכל היותר"), gr.Textbox("0", label="הוצאה ידועה בשקלים, או 0")
                due_on, covering = gr.Textbox(label="מועד ההוצאה (לא חובה)", placeholder="2027-01-05"), gr.Textbox(label="מזהה פעולה שכבר שומרת את הכסף (לא חובה)")
                save_liquidity = gr.Button("שמירת העדפות נזילות")

            with gr.Column():
                contact = gr.Radio(PERMISSIONS, value="UNKNOWN", label="פניות המשך")
                never, marketing = gr.Checkbox(label="לא ליצור איתי קשר כלל"), gr.Checkbox(label="הסכמה לפניות שיווקיות")
                save_contact = gr.Button("שמירת העדפות קשר")
                method, card = gr.Radio([("מהיתרה", "BALANCE"), ("מכרטיס", "CARD")], value="BALANCE", label="גביית עמלות קבלה"), gr.Textbox(label="מזהה כרטיס, אם נבחר כרטיס")
                save_method = gr.Button("אישור אופן הגבייה")

        saved = gr.Markdown()

    async def accept_one(client: BitpayClient, row: dict) -> str:
        return message_for(await call(client, "accept_offer_by_customer", offer_id=row["offer_id"], offer_version=row["offer_version"]), show.offer)

    async def decline_one(client: BitpayClient, row: dict, why: str, again: str) -> str:
        return message_for(await call(client, "decline_offer", offer_id=row["offer_id"], offer_version=row["offer_version"], reason=why or None, follow_up_permission=again or None), show.offer)

    async def ask_deposit(client: BitpayClient, code: str, text: str, attempt: str) -> tuple[str, str]:
        try:
            answer = await call(client, "open_deposit", product_id=code, principal_agorot=agorot(text), idempotency_key=f"{attempt}:{code}:{text}")
        except InvalidInput as problem:
            answer = {"status": "ERROR", **problem.as_dict()}

        return message_for(answer, show.offer), attempt if answer["status"] == "ERROR" else uuid4().hex

    async def store_liquidity(client: BitpayClient, allowed: bool, least: str, longest: int, due: str, day: str, held_by: str) -> str:
        try:
            due_at = datetime.fromisoformat(day.strip()).replace(tzinfo=ISRAEL).isoformat() if day.strip() else None
            answer = await call(client, "update_liquidity_preferences", allow_locked_deposit=allowed, minimum_liquid_balance_agorot=agorot(least), max_lock_days=int(longest),
                                known_upcoming_obligation_agorot=agorot(due), known_obligation_due_at=due_at, obligation_operation_id=held_by.strip() or None)
        except InvalidInput as problem:
            answer = {"status": "ERROR", **problem.as_dict()}
        except ValueError:
            answer = {"status": "ERROR", **InvalidInput("יש לכתוב מועד בתבנית 2027-01-05").as_dict()}

        return message_for(answer, lambda _: "העדפות הנזילות נשמרו.")

    async def store_contact(client: BitpayClient, again: str, stop: bool, consent: bool) -> str:
        return message_for(await call(client, "set_contact_permission", follow_up_permission=again, do_not_contact=stop, marketing_consent=consent), lambda _: "העדפות הקשר נשמרו.")

    async def store_method(client: BitpayClient, way: str, number: str) -> str:
        return message_for(await call(client, "authorize_fee_collection", collection_method=way, card_id=number.strip() or None), lambda _: "אופן הגבייה אושר.")

    async def refresh(client: BitpayClient) -> list:
        found = items(await call(client, "get_offers"))

        return [*picker_update(found, "offer_id", lambda row: f"{row['product_id']}, {show.status(row['status'])}, {row['offer_id'][-6:]}"), show.offer(found[0]) if found else "אין הצעות כרגע."]

    screen = Screen(tab, OWNERS, refresh, [*chosen.outputs, terms])
    show_choice(chosen, terms, show.offer, "אין הצעות כרגע.")
    on_pick(session, accept, chosen, decision, accept_one).then(refresh, session, screen.outputs)
    on_pick(session, decline, chosen, decision, decline_one, [reason, permission]).then(refresh, session, screen.outputs)
    request.click(ask_deposit, [session, product, principal, key], [request_message, key]).then(refresh, session, screen.outputs)
    save_liquidity.click(store_liquidity, [session, lock, minimum, days, obligation, due_on, covering], saved)
    save_contact.click(store_contact, [session, contact, never, marketing], saved)
    save_method.click(store_method, [session, method, card], saved)

    return screen
