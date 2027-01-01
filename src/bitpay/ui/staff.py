"""Screens for the representative, the fraud reviewer and the manager."""
from __future__ import annotations

import os
from datetime import datetime
from uuid import uuid4

import gradio as gr

from ..client import BitpayClient
from ..clock import ISRAEL
from ..errors import InvalidInput
from ..identity import ADMIN, FRAUD_REVIEWER, REP
from ..names import TYPE_NAMES
from . import presentation as show
from .parts import Screen, agorot, call, items, message_for, on_pick, picker, picker_update, show_choice

YES_NO = {True: "כן", False: "לא"}
PERMISSION_NAMES = {"ALLOWED": "מותר", "DENIED": "אסור", "UNKNOWN": "לא ידוע"}
REPORTS = [("פעולות לפי סוג ומצב", "operations"), ("יתרות והחזקות", "balances"), ("הונאה ובדיקות", "fraud"), ("לקוחות והצעות", "offers"), ("עמלות: צבירה וגבייה", "charges"),
           ("שירותים בתשלום", "services"), ("ניצול מגבלות", "limits"), ("פיקדונות", "deposits")]


def _waiting(events: int) -> str:
    """A report that lags says so, instead of looking current."""
    return f" **{events} אירועים עדיין ממתינים ואינם כלולים.**" if events else " כל האירועים כלולים."


def _customer_table(rows: list[dict]) -> str:
    return show.table("לקוחות הסניף", ["מזהה", "שם", "פניות פתוחות", "הסכמה שיווקית", "פניות המשך", "העדפה מוצהרת"], [[row["customer_id"], row["customer_name"], ", ".join(case["subject"] for case in row["open_cases"] or []), YES_NO[row["marketing_consent"]],
             "לא לפנות" if row["do_not_contact"] else PERMISSION_NAMES[row["follow_up_permission"]], row["declared_preference_text"] or ""] for row in rows], "אין לקוחות בסניף.")


def _insight_text(fired: dict, blockers: dict) -> str:
    rules = [f"- **{rule['rule']}**{' במוצר ' + rule['product_id'] if 'product_id' in rule else ''}: {rule['action']}. ראיות: {', '.join(rule.get('evidence_ids', []))}" for rule in fired.get("items", [])]
    stops = [f"- חסם: **{row['kind']}** ({row['recordId']})" for row in blockers.get("items", [])]

    return "\n".join(rules or ["לא הופעל אף כלל."]) + "\n\n" + "\n".join(stops or ["אין חסמים לפנייה."])


def representative(session: gr.State) -> Screen:
    with gr.Tab("נציג שירות ושימור", id="representative", visible=False) as tab:
        customers = gr.HTML()
        customer = picker("לקוח")

        with gr.Row():
            with gr.Column():
                look, insight = gr.Button("הצגת תובנות וחסמים"), gr.Markdown()
                product, reason = gr.Radio(["P02", "P03"], value="P02", label="הצעת תוכנית שירות"), gr.Textbox(label="סיבה חדשה, אם הלקוח כבר סירב")
                prepare, prepared = gr.Button("הכנת טיוטת הצעה", variant="primary"), gr.Markdown()

            with gr.Column():
                offer, terms = picker("הצעות בסניף"), gr.Markdown("אין הצעות.")
                why = gr.Textbox(label="נימוק")

                with gr.Row():
                    approve, reject = gr.Button("אישור ההצעה ללקוח"), gr.Button("דחיית ההצעה")

                decided = gr.Markdown()

        with gr.Accordion("תיעוד שיחה ומשימות המשך", open=False), gr.Row():
            with gr.Column():
                purpose, channel = gr.Radio([("שירות", "SERVICE"), ("שימור", "RETENTION")], value="SERVICE", label="מטרה"), gr.Radio(["PHONE", "CHAT", "BRANCH"], value="PHONE", label="ערוץ")
                words, record = gr.Textbox(label="סיכום", lines=2), gr.Button("שמירת התיעוד")

            with gr.Column():
                task, outcome = picker("משימת המשך"), gr.Textbox(label="תוצאה")
                close = gr.Button("סגירת המשימה")
                case_summary, resolve = gr.Textbox(label="סיכום הטיפול בפנייה"), gr.Button("סגירת פניית השירות של הלקוח")

        logged = gr.Markdown()

    async def insights(client: BitpayClient, row: dict) -> str:
        fired = await call(client, "get_customer_insights", customer_id=row["customer_id"])
        blockers = await call(client, "get_customer_relations", query_id="blockers", customer_id=row["customer_id"])
        failed = next((answer for answer in (fired, blockers) if answer["status"] == "ERROR"), None)

        return message_for(failed) if failed else _insight_text(fired, blockers)

    async def draft(client: BitpayClient, row: dict, code: str, new_reason: str) -> str:
        return message_for(await call(client, "prepare_offer", customer_id=row["customer_id"], product_id=code, idempotency_key=uuid4().hex, new_reason=new_reason or None), show.offer)

    def decide(decision: str):
        async def run(client: BitpayClient, row: dict, text: str) -> str:
            return message_for(await call(client, "approve_offer_by_rep", offer_id=row["offer_id"], offer_version=row["offer_version"], decision=decision, reason=text or None), show.offer)

        return run

    async def write(client: BitpayClient, row: dict, kind: str, way: str, text: str) -> str:
        return message_for(await call(client, "record_interaction", customer_id=row["customer_id"], purpose=kind, channel=way, summary=text, idempotency_key=uuid4().hex), lambda _: "השיחה תועדה. לא נשלחה הודעה ללקוח.")

    async def close_task(client: BitpayClient, row: dict, text: str) -> str:
        return message_for(await call(client, "update_follow_up", follow_up_id=row["follow_up_id"], expected_row_version=row["row_version"], status="DONE", outcome=text), lambda _: "המשימה נסגרה.")

    async def resolve_case(client: BitpayClient, row: dict, text: str) -> str:
        open_cases = row["open_cases"] or []

        return message_for(await call(client, "resolve_service_case", service_case_id=open_cases[0]["service_case_id"], summary=text), lambda _: "הפנייה נסגרה.") if open_cases else "ללקוח אין פנייה פתוחה."

    async def refresh(client: BitpayClient) -> list:
        people, drafts, tasks = [items(await call(client, tool)) for tool in ("get_customers", "get_offers", "get_follow_ups")]

        return [_customer_table(people), *picker_update(people, "customer_id", lambda row: f"{row['customer_id']}, {row['customer_name']}"),
                *picker_update(drafts, "offer_id", lambda row: f"{row['customer_id']}, {row['product_id']}, {show.status(row['status'])}, {row['offer_id'][-6:]}"), show.offer(drafts[0]) if drafts else "אין הצעות.",
                *picker_update(tasks, "follow_up_id", lambda row: f"{row['customer_id']}, {show.status(row['status'])}, עד {show.when(row['due_at'])}")]

    screen = Screen(tab, frozenset({REP}), refresh, [customers, *customer.outputs, *offer.outputs, terms, *task.outputs])
    show_choice(offer, terms, show.offer, "אין הצעות.")
    on_pick(session, look, customer, insight, insights)

    for button, chosen, message, run, extra in (
            (prepare, customer, prepared, draft, [product, reason]), (approve, offer, decided, decide("APPROVED"), [why]), (reject, offer, decided, decide("REJECTED"), [why]),
            (record, customer, logged, write, [purpose, channel, words]), (close, task, logged, close_task, [outcome]), (resolve, customer, logged, resolve_case, [case_summary])):
        on_pick(session, button, chosen, message, run, extra).then(refresh, session, screen.outputs)

    return screen


def reviewer(session: gr.State) -> Screen:
    empty = "אין תיקים שמחכים לבדיקה."

    with gr.Tab("בודק הונאה", id="reviewer", visible=False) as tab:
        chosen = picker("תיק לבדיקה")

        with gr.Row():
            case, features = gr.Markdown(empty), gr.JSON(label="המאפיינים שהמודל קיבל")

        reason = gr.Textbox(label="נימוק ההחלטה")

        with gr.Row():
            allow, block = gr.Button("אישור המשך הפעולה", variant="primary"), gr.Button("חסימת הפעולה")

        message = gr.Markdown()

    def decide(decision: str):
        async def run(client: BitpayClient, row: dict, text: str) -> str:
            return message_for(await call(client, "review_fraud_case", review_id=row["review_id"], decision=decision, reason=text))

        return run

    async def refresh(client: BitpayClient) -> list:
        found = items(await call(client, "get_fraud_review_queue"))

        return [*picker_update(found, "review_id", lambda row: f"{TYPE_NAMES[row['operation_type']]}, {show.money(row['amount_agorot'])}, עד {show.when(row['expires_at'])}"),
                show.review_case(found[0]) if found else empty, found[0]["feature_snapshot"] if found else None]

    screen = Screen(tab, frozenset({FRAUD_REVIEWER}), refresh, [*chosen.outputs, case, features])
    show_choice(chosen, case, show.review_case, empty)
    chosen.dropdown.change(lambda key, rows: rows[key]["feature_snapshot"] if key in rows else None, chosen.outputs, features)

    for button, decision in ((allow, "ALLOW"), (block, "BLOCK")):
        on_pick(session, button, chosen, message, decide(decision), [reason]).then(refresh, session, screen.outputs)

    return screen


def manager(session: gr.State) -> Screen:
    with gr.Tab("מנהל", id="manager", visible=False) as tab:
        summary = gr.Markdown()

        with gr.Row():
            operations = gr.HTML()
            users = gr.HTML()

        with gr.Row():
            with gr.Column():
                gr.Markdown("### לקוח בדיקה חדש")
                name, branch = gr.Textbox(label="שם בדיוני"), gr.Radio(["B001", "B002"], value="B001", label="סניף")
                opening, key = gr.Textbox("1000.00", label="יתרת פתיחה בשקלים"), gr.State(lambda: uuid4().hex)
                create, created = gr.Button("יצירת הלקוח", variant="primary"), gr.Markdown()

            with gr.Column():
                gr.Markdown("### שעון התרגיל\nהקידום מפקיע פעולות ישנות, מחיל תוכניות וגובה חשבוניות. פיקדון שהבשיל ממתין לבעליו עד הפדיון המתוזמן.")
                target = gr.Textbox(label="מועד חדש בשעון ישראל", placeholder="2027-01-05 09:00")
                advance, mature, advanced = gr.Button("קידום השעון"), gr.Button("פדיון פיקדונות שהבשילו"), gr.Markdown()
                month = gr.Textbox(label="חודש לחיוב", placeholder="2026-12")
                bill, invoice = gr.Button("חיוב שירותים בתשלום"), gr.Button("הפקת חשבוניות עמלה")
                billed = gr.Markdown()

        gr.Markdown(f"### דוחות\n[פתיחת לוח הבקרה ב־Superset]({os.environ.get('SUPERSET_URL', 'http://127.0.0.1:48088')}). הנתונים למטה מגיעים מאותה שכבת מדדים.")

        with gr.Row():
            report, load = gr.Dropdown(REPORTS, value="operations", label="דוח"), gr.Button("טעינת הדוח")

        freshness, metrics = gr.Markdown(), gr.HTML()

    async def create_one(client: BitpayClient, who: str, where: str, text: str, attempt: str) -> tuple[str, str]:
        try:
            answer = await call(client, "create_test_customer", customer_name=who, branch_id=where, opening_agorot=agorot(text), idempotency_key=attempt)
        except InvalidInput as problem:
            answer = {"status": "ERROR", **problem.as_dict()}

        text = message_for(answer, lambda made: f"נוצר הלקוח **{made['customer_id']}** עם {show.money(made['amount_agorot'])}. סיסמה ראשונית, מוצגת פעם אחת: `{made['initial_password'] or 'כבר הוצגה'}`")

        return text, attempt if answer["status"] == "ERROR" else uuid4().hex

    async def move_clock(client: BitpayClient, text: str) -> str:
        try:
            target = datetime.fromisoformat(text.strip()).replace(tzinfo=ISRAEL).isoformat()
        except ValueError:
            message = "יש לכתוב מועד בתבנית 2027-01-05 09:00."
        else:
            message = message_for(await call(client, "advance_exercise_clock", target=target), lambda _: f"השעון קודם ל־{show.when(target)}.")

        return message

    async def mature_all(client: BitpayClient) -> str:
        return message_for(await call(client, "mature_deposits"), lambda answer: f"נפדו {len(answer['items'])} פיקדונות.")

    def monthly(tool: str, argument: str):
        async def run(client: BitpayClient, period: str) -> str:
            return message_for(await call(client, tool, **{argument: period.strip()}), lambda answer: f"טופלו {len(answer['items'])} רשומות. הרצה חוזרת אינה מחייבת שוב.")

        return run

    async def load_report(client: BitpayClient, chosen: str) -> tuple:
        answer = await call(client, "get_business_metrics", report=chosen)
        rows = answer.get("items", [])

        return message_for(answer, lambda found: f"נכון ל־{show.when(found['as_of'])}, מקור {found['source']}." + _waiting(found["pending_events"])), show.table("תוצאות", list(rows[0]) if rows else [], [list(row.values()) for row in rows], "אין שורות להצגה.")

    async def refresh(client: BitpayClient) -> list:
        found = await call(client, "get_system_overview")
        text = message_for(found, lambda seen: f"שעון התרגיל: **{show.when(seen['now'])}**. הפרש בספר החשבונות: **{show.money(seen['ledger_difference_agorot'])}**. אירועים שטרם פורסמו לאגם: {seen['events_not_published']}.")

        activity = [[TYPE_NAMES[row["operation_type"]], show.status(row["status"]), str(row["operations"]), show.money(row["amount_agorot"])] for row in found.get("operations", [])]
        people = [[row["user_id"], row["role"], row["branch_id"] or "", YES_NO[row["active"]]] for row in found.get("users", [])]

        return [text, show.table("פעולות שנוצרו במערכת", ["סוג", "מצב", "פעולות", "סכום"], activity, "אין עדיין פעולות."),
                show.table("משתמשים ותפקידים", ["משתמש", "תפקיד", "סניף", "פעיל"], people, "אין נתונים.")]

    screen = Screen(tab, frozenset({ADMIN}), refresh, [summary, operations, users])
    create.click(create_one, [session, name, branch, opening, key], [created, key]).then(refresh, session, screen.outputs)
    advance.click(move_clock, [session, target], advanced).then(refresh, session, screen.outputs)
    mature.click(mature_all, session, advanced).then(refresh, session, screen.outputs)
    bill.click(monthly("bill_paid_services", "billing_period"), [session, month], billed)
    invoice.click(monthly("create_fee_invoices", "business_month"), [session, month], billed)
    load.click(load_report, [session, report], [freshness, metrics])

    return screen
