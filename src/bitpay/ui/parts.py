"""Small building blocks that the screens share."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from uuid import uuid4

import gradio as gr

from ..client import BitpayClient
from ..errors import InvalidInput
from ..money import ils_to_agorot
from . import presentation as show

Refresh = Callable[[BitpayClient], Awaitable[list]]
CONNECTION_PROBLEM = "**השרת אינו זמין כעת.** מצב הפעולה לא ידוע. רעננו ובדקו בהיסטוריה לפני ניסיון נוסף."


@dataclass
class Screen:
    """A tab, who may see it, and how to load it again."""
    tab: gr.Tab
    roles: frozenset[str]
    refresh: Refresh
    outputs: list = field(default_factory=list)


@dataclass
class Picker:
    """A choice among stored rows. The chosen row keeps the version the person saw, and that version is what gets approved."""
    dropdown: gr.Dropdown
    rows: gr.State

    @property
    def outputs(self) -> list:
        return [self.dropdown, self.rows]


def picker(label: str) -> Picker:
    return Picker(gr.Dropdown([], label=label, interactive=True), gr.State({}))


def picker_update(rows: list[dict], key: str, describe: Callable[[dict], str]) -> list:
    chosen = rows[0][key] if rows else None

    return [gr.update(choices=[(describe(row), row[key]) for row in rows], value=chosen), {row[key]: row for row in rows}]


def agorot(text: str) -> int:
    return ils_to_agorot(text.replace(",", "").replace("₪", "").strip())


async def call(client: BitpayClient, tool: str, **arguments: object) -> dict:
    """A lost connection is reported as unknown, never as success or as failure."""
    try:
        answer = await client.call(tool, **arguments)
    except Exception:  # transport errors arrive as exception groups of several libraries
        answer = {"status": "ERROR", "error": "UNREACHABLE", "message": "", "details": {}}

    return answer


def message_for(answer: dict, describe: Callable[[dict], str] = show.operation) -> str:
    refused = answer["status"] == "ERROR"

    return CONNECTION_PROBLEM if answer.get("error") == "UNREACHABLE" else show.failure(answer) if refused else describe(answer)


def items(answer: dict) -> list[dict]:
    """Rows of a list answer. A refusal must not look like an empty list, so it is shown as a warning."""
    if answer["status"] == "ERROR":
        gr.Warning(message_for(answer).replace("**", ""))

    return answer.get("items", [])


class DraftForm:
    """Prepare, look, then confirm. The confirmation repeats the amount and version that were shown."""

    def __init__(self, session: gr.State, tools: tuple[str, str], fields: dict[str, gr.components.Component], amount: gr.Textbox):
        self.prepare_tool, self.confirm_tool = tools
        self.names = list(fields)
        self.draft = gr.State(None)
        self.key = gr.State(lambda: uuid4().hex)

        with gr.Row():
            self.prepare_button = gr.Button("הצגה לפני אישור")
            self.confirm_button = gr.Button("אישור הסכום", variant="primary", interactive=False)

        self.message = gr.Markdown()
        self.prepare_button.click(self._prepare, [session, self.key, amount, *fields.values()], [self.message, self.draft, self.confirm_button])
        self.confirmed = self.confirm_button.click(self._confirm, [session, self.draft, self.key], [self.message, self.draft, self.confirm_button, self.key])

    async def _prepare(self, client: BitpayClient, key: str, amount: str, *entries: object) -> tuple:
        try:
            answer = await call(client, self.prepare_tool, amount_agorot=agorot(amount), idempotency_key=f"{key}:{amount}:{entries}", **dict(zip(self.names, entries, strict=True)))
        except InvalidInput as problem:
            answer = {"status": "ERROR", **problem.as_dict()}

        ready = answer.get("status") == "AWAITING_CONFIRMATION"

        return message_for(answer), answer if ready else None, gr.update(interactive=ready)

    async def _confirm(self, client: BitpayClient, draft: dict, key: str) -> tuple:
        """After a lost answer the same draft stays, so pressing again cannot start a second operation."""
        answer = await call(client, self.confirm_tool, operation_id=draft["operation_id"], expected_row_version=draft["row_version"], approved_amount_agorot=draft["amount_agorot"])
        unknown = answer.get("error") == "UNREACHABLE"

        return message_for(answer), draft if unknown else None, gr.update(interactive=unknown), key if unknown else uuid4().hex


def on_pick(session: gr.State, button: gr.Button, chosen: Picker, message: gr.Markdown, run: Callable[..., Awaitable[str]], extra: list | None = None):
    """Run an action on the chosen row and show its answer."""
    async def handle(client: BitpayClient, key: str | None, rows: dict, *entries: object) -> str:
        return await run(client, rows[key], *entries) if key in rows else "יש לבחור שורה מהרשימה."

    return button.click(handle, [session, *chosen.outputs, *(extra or [])], message)


def show_choice(chosen: Picker, target: gr.Markdown, describe: Callable[[dict], str], empty: str) -> None:
    chosen.dropdown.change(lambda key, rows: describe(rows[key]) if key in rows else empty, chosen.outputs, target)
