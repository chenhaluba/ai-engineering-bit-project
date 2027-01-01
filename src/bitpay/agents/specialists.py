"""The domain agents. Each one runs tools as the person who asked, and passes a structured result to the next agent."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from ..app import App
from ..errors import InvalidInput
from ..identity import CUSTOMER, FRAUD_REVIEWER, REP, Principal
from ..money import ils_to_agorot
from ..tools import registry
from . import wording
from .contract import AgentResult, Request

HISTORY_ROWS = 5
WAITING_ACTIONS = frozenset({"OWNER_CONFIRMATION", "RECIPIENT_APPROVAL", "PAYER_APPROVAL", "FRAUD_REVIEW", "REPRESENTATIVE_APPROVAL", "CUSTOMER_DECISION"})
ALLOWED_TOOLS = frozenset({
    "get_balance", "get_activity_room", "get_transactions", "explain_operation", "get_pending_incoming_transfers", "get_payment_requests", "get_funding_sources", "prepare_transfer",
    "request_payment", "prepare_withdrawal", "get_customer_insights", "get_customer_relations", "search_product_documents", "prepare_offer", "open_deposit", "get_fraud_review_queue"})


@dataclass(frozen=True)
class Turn:
    """One question: who asks, what was understood, and a stable id so a repeated call makes no second draft."""
    app: App
    principal: Principal
    message: str
    request_id: str

    def use(self, tool: str, **arguments: object) -> dict:
        """Agents reach only reading and drafting tools. Confirming, approving and asking the agents again are not among them."""
        if tool not in ALLOWED_TOOLS:
            raise PermissionError(f"agents may not use {tool}")

        return registry.call(self.app, self.principal, tool, **arguments)


def _result(agent: str, tools: list[str], answer: dict, lines: list[str], **output: object) -> AgentResult:
    failed = answer["status"] == "ERROR"

    return AgentResult(agent, {"lines": wording.error_lines(answer) if failed else lines, "failed": failed, "error": answer.get("error"), "answer": answer, **output},
                       {"tools": tools, "correlation_id": answer["correlation_id"], "as_of": answer.get("as_of"), "sources": []})


def _ask(agent: str, question: str) -> AgentResult:
    return AgentResult(agent, {"lines": [question], "failed": True, "error": "NEEDS_INFORMATION"}, {"tools": [], "sources": []})


def _amount(request: Request) -> int | None:
    try:
        agorot = ils_to_agorot(request.amount_ils) if request.amount_ils else None
    except InvalidInput:
        agorot = None

    return agorot


# ------------------------------------------------------------------ payments

def payments(turn: Turn, request: Request) -> AgentResult:
    """Reads the wallet or prepares a draft. Missing details become one question."""
    needs = {"TRANSFER": ("amount_ils", "customer_id"), "REQUEST_PAYMENT": ("amount_ils", "customer_id"), "WITHDRAW": ("amount_ils",), "FUNDING": ("amount_ils",)}
    questions = {"amount_ils": "מה הסכום בשקלים?", "customer_id": "לאיזה לקוח? כתבו מזהה, למשל C002."}
    missing = [name for name in needs.get(request.intent, ()) if getattr(request, name) is None or (name == "amount_ils" and _amount(request) is None)]
    handlers: dict[str, Callable[[Turn, Request], AgentResult]] = {"BALANCE": _balance, "HISTORY": _history, "PENDING": _pending, "EXPLAIN": _explain, "FUNDING": _funding}

    return _ask("payments", " ".join(questions[name] for name in missing)) if missing else handlers.get(request.intent, _draft)(turn, request)


def _balance(turn: Turn, _: Request) -> AgentResult:
    answer = turn.use("get_balance")
    room = turn.use("get_activity_room") if answer["status"] == "OK" else {}

    return _result("payments", ["get_balance", "get_activity_room"], answer, [] if answer["status"] == "ERROR" else wording.balance_lines(answer, room))


def _history(turn: Turn, _: Request) -> AgentResult:
    answer = turn.use("get_transactions", limit=HISTORY_ROWS)

    return _result("payments", ["get_transactions"], answer, wording.history_lines(answer.get("items", [])))


def _pending(turn: Turn, _: Request) -> AgentResult:
    incoming = turn.use("get_pending_incoming_transfers")
    requests = turn.use("get_payment_requests")
    lines = wording.pending_lines(incoming.get("items", []), requests.get("items", []))

    return _result("payments", ["get_pending_incoming_transfers", "get_payment_requests"], incoming, lines, waiting=bool(incoming.get("items") or requests.get("items")))


def _funding(turn: Turn, request: Request) -> AgentResult:
    answer = turn.use("get_funding_sources", amount_agorot=_amount(request))

    return _result("payments", ["get_funding_sources"], answer, [] if answer["status"] == "ERROR" else wording.funding_lines(answer))


def _explain(turn: Turn, request: Request) -> AgentResult:
    return _operation(turn.use("explain_operation", operation_id=request.operation_id), "explain_operation")


def _draft(turn: Turn, request: Request) -> AgentResult:
    amount, key = _amount(request), turn.request_id
    calls = {"TRANSFER": ("prepare_transfer", {"recipient_id": request.customer_id, "amount_agorot": amount, "idempotency_key": key}),
             "REQUEST_PAYMENT": ("request_payment", {"payer_id": request.customer_id, "amount_agorot": amount, "idempotency_key": key}),
             "WITHDRAW": ("prepare_withdrawal", {"amount_agorot": amount, "idempotency_key": key})}
    tool, arguments = calls[request.intent]

    return _operation(turn.use(tool, **arguments), tool)


def _operation(answer: dict, tool: str) -> AgentResult:
    failed = answer["status"] == "ERROR"

    return _result("payments", [tool], answer, [] if failed else wording.operation_lines(answer), money_moved=False if failed else answer["money_moved"],
                   waiting=answer.get("next_action") in WAITING_ACTIONS)


# ------------------------------------------------------------------ fraud

def fraud(turn: Turn, request: Request, earlier: list[AgentResult]) -> AgentResult:
    """For a reviewer: the open cases. For a money draft: which check comes next. A score is never shown to a customer."""
    if turn.principal.role == FRAUD_REVIEWER or request.intent == "RISK_QUEUE":
        answer = turn.use("get_fraud_review_queue")
        outcome = _result("fraud", ["get_fraud_review_queue"], answer, wording.queue_lines(answer.get("items", [])), waiting=bool(answer.get("items")))
    else:
        operation = earlier[-1].output["answer"]
        supported = operation["operation_type"] == "TRANSFER"
        text = "אחרי האישור תיערך בדיקת סיכון אוטומטית, והיא עשויה להעביר את הפעולה לבודק." if supported else "הבדיקה האוטומטית אינה תומכת בסוג הפעולה הזה, ולכן אחרי האישור יחליט בודק מורשה."
        before_check = operation["status"] == "AWAITING_CONFIRMATION" and operation["operation_type"] in ("TRANSFER", "WITHDRAWAL")
        outcome = AgentResult("fraud", {"lines": [text] if before_check else [], "failed": False, "model_supports_type": supported}, {"tools": [], "sources": [], "operation_id": operation["operation_id"]})

    return outcome


# ------------------------------------------------------------------ insights and products

def insights(turn: Turn, request: Request) -> AgentResult:
    """Rules over usage and cost, with contact restrictions from the graph. A customer's own deposit request starts from liquidity answers."""
    own = turn.principal.role == CUSTOMER

    if not own and request.customer_id is None:
        outcome = _ask("insights", "על איזה לקוח מדובר? כתבו מזהה, למשל C003.")
    elif own:
        relations = turn.use("get_customer_relations", query_id="deposits_liquidity")
        outcome = _result("insights", ["get_customer_relations"], relations, [], rules=[], blockers=[], liquidity=relations.get("items", []))
    else:
        fired = turn.use("get_customer_insights", customer_id=request.customer_id)
        blockers = turn.use("get_customer_relations", query_id="blockers", customer_id=request.customer_id) if fired["status"] == "OK" else fired
        outcome = _result("insights", ["get_customer_insights", "get_customer_relations"], blockers, wording.insight_lines(fired.get("items", []), blockers.get("items", [])),
                          rules=fired.get("items", []), blockers=blockers.get("items", []))

    return outcome


def products(turn: Turn, request: Request, earlier: list[AgentResult]) -> AgentResult:
    """Answers from documents, or an offer draft that builds on what the insights agent passed on."""
    handlers = {"PRODUCT_QUESTION": _documents, "DEPOSIT": _deposit}

    return handlers[request.intent](turn, request) if request.intent in handlers else _service_offer(turn, request, earlier)


def _documents(turn: Turn, request: Request) -> AgentResult:
    answer = turn.use("search_product_documents", question=turn.message, product_id=None)
    outcome = _result("products", ["search_product_documents"], answer, [] if answer["status"] == "ERROR" else wording.passage_lines(answer), abstained=answer["status"] == "ABSTAINED")
    outcome.metadata["sources"] = [passage["document_id"] for passage in answer.get("passages", [])[:1]]

    return outcome


def _deposit(turn: Turn, request: Request) -> AgentResult:
    amount = _amount(request)

    if turn.principal.role != CUSTOMER:
        outcome = _ask("products", "פיקדון לבקשת הלקוח נפתח מהחשבון שלו. נציג מכין הצעה במסך ההצעות.")
    elif amount is None or not (request.product_id or "").startswith("DP"):
        outcome = _ask("products", "באיזה פיקדון מדובר (DP007, DP030 או DP090) ובאיזה סכום?")
    else:
        outcome = _offer(turn.use("open_deposit", product_id=request.product_id, principal_agorot=amount, idempotency_key=turn.request_id), "open_deposit")

    return outcome


def _service_offer(turn: Turn, request: Request, earlier: list[AgentResult]) -> AgentResult:
    """The product comes from the rule that fired. Without such a rule there is no offer, whatever the message says."""
    cheaper = [rule["product_id"] for rule in earlier[-1].output.get("rules", []) if rule["rule"] == "CHEAPER_PLAN"]
    chosen = [product for product in cheaper if request.product_id in (None, product)]

    if turn.principal.role != REP or not chosen:
        outcome = AgentResult("products", {"lines": ["לא נמצאה הצעה מתאימה לפי הכללים והתנאים התקפים, ולכן לא הוכנה הצעה."], "failed": False, "abstained": True}, {"tools": [], "sources": []})
    else:
        answer = turn.use("prepare_offer", customer_id=request.customer_id, product_id=chosen[0], idempotency_key=turn.request_id, new_reason=request.reason)
        outcome = _offer(answer, "prepare_offer")

    return outcome


def _offer(answer: dict, tool: str) -> AgentResult:
    failed = answer["status"] == "ERROR"
    outcome = _result("products", [tool], answer, [] if failed else wording.offer_lines(answer), money_moved=False, waiting=answer.get("next_action") in WAITING_ACTIONS)
    outcome.metadata["sources"] = answer.get("source_document_ids") or []

    return outcome
