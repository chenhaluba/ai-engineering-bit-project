"""The LangGraph team: router, specialists, writer, audit and failure handling. One question in, one checked answer out."""
from __future__ import annotations

import logging
import operator
from typing import Annotated, TypedDict
from uuid import uuid4

from langgraph.graph import END, START, StateGraph

from ..app import App
from ..identity import Principal
from . import audit, language, specialists, wording
from .contract import AgentResult, Critique, Request
from .specialists import Turn

log = logging.getLogger(__name__)
MAX_REWRITES = 2
STEP_LIMIT = 20  # far above the longest path, so a wiring mistake stops instead of looping
PAYMENT_INTENTS = frozenset({"BALANCE", "HISTORY", "PENDING", "TRANSFER", "REQUEST_PAYMENT", "WITHDRAW", "FUNDING", "EXPLAIN"})
RISK_RELEVANT = frozenset({"TRANSFER", "WITHDRAW", "EXPLAIN"})
INSIGHT_INTENTS = frozenset({"OFFER", "INSIGHTS", "DEPOSIT"})
CLARIFY = "לא הבנתי את הבקשה. אפשר לשאול על יתרה או היסטוריה, להכין העברה, משיכה או פיקדון, או לשאול על תנאי מוצר."


class State(TypedDict, total=False):
    turn: Turn
    request: Request
    results: Annotated[list[AgentResult], operator.add]
    draft: str
    critique: Critique
    attempts: Annotated[list[dict], operator.add]


class Team:
    """`critique_enabled=False` exists only to measure what the audit adds; the application always runs with it."""

    def __init__(self, app: App, model: language.LanguageModel | None = None, critique_enabled: bool = True):
        self.app = app
        self.model = model
        self.critique_enabled = critique_enabled
        self._graph = self._build()

    def _build(self):
        graph = StateGraph(State)

        for name in ("router", "payments", "fraud", "insights", "products", "writer", "audit", "failure"):
            graph.add_node(name, getattr(self, f"_{name}"))

        graph.add_edge(START, "router")
        graph.add_conditional_edges("router", self._after_router, ["payments", "fraud", "insights", "products", "failure"])
        graph.add_conditional_edges("payments", self._after_payments, ["fraud", "writer", "failure"])
        graph.add_conditional_edges("insights", self._after_insights, ["products", "writer", "failure"])
        graph.add_conditional_edges("products", self._after_last_specialist, ["writer", "failure"])
        graph.add_conditional_edges("fraud", self._after_last_specialist, ["writer", "failure"])
        graph.add_edge("writer", "audit")
        graph.add_conditional_edges("audit", self._after_audit, ["writer", END])
        graph.add_edge("failure", END)

        return graph.compile()

    # -------------------------------------------------------------- entry
    def assist(self, principal: Principal, message: str, request_id: str | None = None) -> dict:
        """A failure of the model or of the orchestration is reported as a failure. Money states stay in the database either way."""
        turn = Turn(self.app, principal, message.strip(), request_id or uuid4().hex)

        try:
            state = self._graph.invoke({"turn": turn, "results": [], "attempts": []}, {"recursion_limit": STEP_LIMIT})
            answer = self._describe(principal, state)
            self.app.memory.remember_turn(principal, turn.message, answer["answer"])
        except Exception:
            log.exception("assistant failed, correlation %s", principal.correlation_id)
            answer = {"status": "ERROR", "error": "ASSISTANT_UNAVAILABLE", "answer": "העוזר אינו זמין כעת. שום פעולה לא אושרה; אפשר להשתמש במסכים הרגילים או לפנות לנציג.", "agents": []}

        return {"correlation_id": principal.correlation_id, "language_model": self.model.name if self.model else "RULES_ONLY", **answer}

    def _describe(self, principal: Principal, state: State) -> dict:
        results = state["results"]
        answers = [result.output["answer"] for result in results if result.output.get("answer", {}).get("operation_id")]
        latest = answers[-1] if answers else {}
        envelope = {name: latest.get(name) for name in ("operation_id", "operation_type", "row_version", "next_action", "expires_at")}
        failed = any(result.output.get("failed") for result in results)
        status = "NEEDS_ATTENTION" if failed else "WAITING" if any(result.output.get("waiting") for result in results) else "ANSWERED"

        return {"status": status, "operation_status": latest.get("status"), **envelope, "answer": state["draft"], "intent": state["request"].intent,
                "agents": [result.agent_name for result in results], "sources": wording.facts_of(results)["sources"], "audit": state["attempts"],
                "results": [{"agent_name": result.agent_name, "metadata": result.metadata, "error": result.output.get("error")} for result in results], "operation": latest or None,
                "role": principal.role}

    # -------------------------------------------------------------- nodes
    def _router(self, state: State) -> State:
        return {"request": language.parse(self.model, state["turn"].message)}

    def _payments(self, state: State) -> State:
        return {"results": [specialists.payments(state["turn"], state["request"])]}

    def _fraud(self, state: State) -> State:
        return {"results": [specialists.fraud(state["turn"], state["request"], state["results"])]}

    def _insights(self, state: State) -> State:
        return {"results": [specialists.insights(state["turn"], state["request"])]}

    def _products(self, state: State) -> State:
        return {"results": [specialists.products(state["turn"], state["request"], state["results"])]}

    def _writer(self, state: State) -> State:
        """After too many rejected drafts the fact sentences themselves are the answer."""
        facts = wording.facts_of(state["results"])
        rejected = [attempt for attempt in state["attempts"] if not attempt["acceptable"]]

        if self.model is None or len(rejected) > MAX_REWRITES:
            draft = facts["text"]
        else:
            corrections = "".join(f"\n\nREJECTED DRAFT:\n{attempt['draft']}\nCORRECTION NEEDED:\n{attempt['feedback']}" for attempt in rejected)
            draft = self.model.write(wording.WRITER_PROMPT, f"QUESTION:\n{state['turn'].message}\n\nFACTS:\n{facts['text']}{corrections}")

        return {"draft": draft}

    def _audit(self, state: State) -> State:
        facts, draft = wording.facts_of(state["results"]), state["draft"]
        checked = self.critique_enabled and draft != facts["text"]
        critique = audit.review(self.model, draft, facts) if checked else Critique(acceptable=True, feedback="FACT_SENTENCES" if self.critique_enabled else "AUDIT_DISABLED")

        return {"critique": critique, "attempts": [{"draft": draft, "acceptable": critique.acceptable, "feedback": critique.feedback}]}

    def _failure(self, state: State) -> State:
        """A question back, or a plain error with what to do next. Nothing here sounds like success."""
        lines = [line for result in state["results"] if result.output.get("failed") for line in result.output["lines"]]

        return {"draft": "\n".join(lines) or CLARIFY, **({} if lines else {"results": [AgentResult("failure", {"lines": [CLARIFY], "failed": True, "error": "UNCLEAR"}, {"tools": [], "sources": []})]})}

    # -------------------------------------------------------------- routes
    @staticmethod
    def _after_router(state: State) -> str:
        intent = state["request"].intent
        routes = {"payments": intent in PAYMENT_INTENTS, "fraud": intent == "RISK_QUEUE", "insights": intent in INSIGHT_INTENTS, "products": intent == "PRODUCT_QUESTION"}

        return next((agent for agent, chosen in routes.items() if chosen), "failure")

    @staticmethod
    def _after_payments(state: State) -> str:
        failed = state["results"][-1].output["failed"]

        return "failure" if failed else "fraud" if state["request"].intent in RISK_RELEVANT else "writer"

    @staticmethod
    def _after_insights(state: State) -> str:
        failed = state["results"][-1].output["failed"]

        return "failure" if failed else "writer" if state["request"].intent == "INSIGHTS" else "products"

    @staticmethod
    def _after_last_specialist(state: State) -> str:
        return "failure" if state["results"][-1].output["failed"] else "writer"

    @staticmethod
    def _after_audit(state: State) -> str:
        return END if state["critique"].acceptable else "writer"
