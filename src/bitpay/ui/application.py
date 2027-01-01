"""Puts the screens together: sign in, show the tabs of the signed-in role, and keep them fresh."""
from __future__ import annotations

from uuid import uuid4

import gradio as gr

from ..client import BitpayClient, LoginFailed
from ..identity import ADMIN, CUSTOMER, FRAUD_REVIEWER, REP
from . import customer, staff
from .parts import CONNECTION_PROBLEM, Screen, call, message_for
from .theme import CSS, theme

EVERYONE = frozenset({CUSTOMER, REP, FRAUD_REVIEWER, ADMIN})
FIRST_TAB = {CUSTOMER: "wallet", REP: "representative", FRAUD_REVIEWER: "reviewer", ADMIN: "manager"}
ROLE_NAMES = {CUSTOMER: "לקוח", REP: "נציג", FRAUD_REVIEWER: "בודק הונאה", ADMIN: "מנהל"}
NO_MODEL = "RULES_ONLY"


def assistant(session: gr.State) -> Screen:
    with gr.Tab("עוזר", id="assistant", visible=False) as tab:
        gr.Markdown("### שאלה או בקשה במילים שלך\nהעוזר מסביר ומכין טיוטות. הוא אינו מאשר פעולות במקומך.")
        question = gr.Textbox(label="מה לעשות?", placeholder="תעביר 50 ₪ ל-C002, או: מה קרה עם הפעולה האחרונה?")
        send, reply = gr.Button("שליחה", variant="primary"), gr.Markdown()

        with gr.Accordion("מי טיפל בבקשה ומה נבדק", open=False):
            trace = gr.JSON()

    async def ask(client: BitpayClient, text: str) -> tuple[str, dict]:
        answer = await call(client, "assist_customer", message=text, request_id=uuid4().hex)
        label = "נוסח קבוע, ללא מודל שפה" if answer.get("language_model") == NO_MODEL else f"נוסח מודל השפה {answer.get('language_model')}"
        words = f"{answer['answer']}\n\n{label}." if "answer" in answer else message_for(answer)

        return words, {name: answer.get(name) for name in ("intent", "agents", "operation_id", "operation_status", "sources", "audit", "results", "correlation_id")}

    async def refresh(_: BitpayClient) -> list:
        return ["", None]

    gr.on([send.click, question.submit], ask, [session, question], [reply, trace])

    return Screen(tab, EVERYONE, refresh, [reply, trace])


def _guarded(screen: Screen):
    """Screens of other roles are not loaded at all. The server would refuse them anyway."""
    async def load(client: BitpayClient | None) -> list:
        return await screen.refresh(client) if client is not None and client.role in screen.roles else [gr.skip()] * len(screen.outputs)

    return load


def build(server_url: str) -> gr.Blocks:
    with gr.Blocks(title="מערכת תשלומים מדומה", analytics_enabled=False) as blocks:
        session = gr.State(None)
        gr.Markdown("# מערכת תשלומים מדומה\nכל האנשים, הכסף והכרטיסים כאן בדיוניים.", elem_classes="masthead")

        with gr.Row(elem_classes="sign-in"):
            user, password, enter = gr.Textbox(label="משתמש", placeholder="C001"), gr.Textbox(label="סיסמה", type="password"), gr.Button("כניסה", variant="primary")
            reload = gr.Button("רענון הנתונים", interactive=False)

        greeting = gr.Markdown("יש להיכנס כדי לראות נתונים.")

        with gr.Tabs() as tabs:
            screens = [build_screen(session) for build_screen in (customer.wallet, customer.funding, customer.history, customer.transfers, customer.offers, staff.representative, staff.reviewer,
                                                                  staff.manager, assistant)]

        async def sign_in(name: str, secret: str) -> list:
            try:
                client, text = await BitpayClient.login(server_url, name, secret), ""
            except LoginFailed as refusal:
                client, text = None, f"**הכניסה נכשלה.** {refusal}"
            except Exception:  # the server is down or unreachable
                client, text = None, CONNECTION_PROBLEM

            role = client.role if client else None

            return [client, text or f"נכנסת בתור **{client.user_id}**, {ROLE_NAMES[role]}.", "", gr.update(interactive=client is not None),
                    gr.update(selected=FIRST_TAB.get(role)), *[gr.update(visible=role in screen.roles) for screen in screens]]

        entered = gr.on([enter.click, password.submit], sign_in, [user, password], [session, greeting, password, reload, tabs, *[screen.tab for screen in screens]])

        for screen in screens:
            load = _guarded(screen)
            entered.then(load, session, screen.outputs)
            screen.tab.select(load, session, screen.outputs)
            reload.click(load, session, screen.outputs)

    return blocks


def launch(server_url: str, port: int, *, block: bool = True) -> gr.Blocks:
    blocks = build(server_url)
    blocks.launch(server_name="127.0.0.1", server_port=port, theme=theme(), css=CSS, prevent_thread_lock=not block, quiet=True, footer_links=[])

    return blocks
