"""One way to run any tool: uniform answers, typed errors, and no failure that looks like a success."""
from __future__ import annotations

import inspect
import logging
from collections.abc import Callable

from ..app import App
from ..errors import DomainError, InvalidInput
from ..identity import Principal
from ..journal import jsonable
from . import knowledge, payments, relationship, wallet

log = logging.getLogger(__name__)
TOOLS: dict[str, Callable[..., dict]] = {tool.__name__: tool for group in (wallet, payments, relationship, knowledge) for tool in group.TOOLS}
ENVELOPE = ("operation_id", "operation_type", "status", "row_version", "next_action", "expires_at")
READS = ("get_", "explain_", "search_")
CONTEXT_PARAMETERS = 2  # app and principal come from the server, never from the caller


def is_read_only(name: str) -> bool:
    return name.startswith(READS)


def public_signature(tool: Callable[..., dict]) -> inspect.Signature:
    signature = inspect.signature(tool, eval_str=True)

    return signature.replace(parameters=list(signature.parameters.values())[CONTEXT_PARAMETERS:])


def call(app: App, principal: Principal, name: str, **arguments: object) -> dict:
    """Run a tool for an authenticated caller. Every answer carries the envelope, and an error keeps its stable code."""
    try:
        if name not in TOOLS:
            raise InvalidInput("הכלי אינו מוכר", tool=name)

        answer = {"status": "OK", **TOOLS[name](app, principal, **arguments)}

        if not is_read_only(name):
            app.memory.remember_result(principal, answer)
    except DomainError as refusal:
        answer = {"status": "ERROR", **refusal.as_dict()}
    except Exception:
        log.exception("tool %s failed, correlation %s", name, principal.correlation_id)
        answer = {"status": "ERROR", "error": "INTERNAL", "message": "הפעולה לא הושלמה עקב תקלה. בדקו את מצבה לפני ניסיון נוסף.", "details": {}}

    return jsonable({**dict.fromkeys(ENVELOPE), **answer, "correlation_id": answer.get("correlation_id") or principal.correlation_id, "tool": name})
