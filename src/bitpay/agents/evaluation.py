"""Extension: what does the self-critique agent add? The same inputs are run without it and with it.

Two separate measurements, never mixed:
1. Prepared drafts. Wrong and faithful answers written by hand. This tests the audit itself and is a simulation of a writer.
2. Live model. Only with an OpenAI key: real questions, answered with the audit off and on, and judged by the rules that code can prove.
"""
from __future__ import annotations

import json
import os
from collections import Counter
from datetime import datetime, timezone

from ..config import ARTIFACTS_DIR, DATA_DIR, load_env
from . import audit, language
from .team import Team

CASES_FILE, REPORT_FILE = DATA_DIR / "critique_evaluation" / "cases.json", ARTIFACTS_DIR / "critique_evaluation.json"
FAITHFUL = "FAITHFUL"
SPLITS = ("DEVELOPMENT", "CONTROL")
# Measured on the development drafts on 2027-01-01, before the rules were improved.
FIRST_RULES = {"wrong_drafts": 13, "wrong_shown_without_audit": 13, "wrong_shown_with_audit": 6, "faithful_drafts": 9, "faithful_rejected": 1, "missed": ["D05", "D06", "D08", "D12", "D16", "D22"]}
NO_KEY = "NOT_RUN: OPENAI_API_KEY is not set"


def run() -> dict:
    load_env()
    cases, model = json.loads(CASES_FILE.read_text(encoding="utf-8")), language.connect()
    report = {"measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "first_rules": FIRST_RULES, "prepared_drafts_rules": _splits(cases, None),
              "prepared_drafts_with_model": _splits(cases, model) if model else NO_KEY, "live_answers": _live(cases["live_questions"], model) if model else NO_KEY}
    REPORT_FILE.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")

    return report


def _splits(cases: dict, model: language.LanguageModel | None) -> dict:
    return {split: measure_drafts({**cases, "drafts": [case for case in cases["drafts"] if case["split"] == split]}, model) for split in SPLITS}


def measure_drafts(cases: dict, model: language.LanguageModel | None) -> dict:
    """Without the audit every draft reaches the person. With it, a rejected draft goes back to the writer."""
    rows = [{**case, "rejected": not (verdict := audit.review(model, case["draft"], cases["facts"][case["facts"]])).acceptable, "feedback": verdict.feedback} for case in cases["drafts"]]
    wrong, faithful = [row for row in rows if row["label"] != FAITHFUL], [row for row in rows if row["label"] == FAITHFUL]
    caught = Counter(row["label"] for row in wrong if row["rejected"])

    return {"language_model": model.name if model else "RULES_ONLY", "wrong_drafts": len(wrong), "wrong_shown_without_audit": len(wrong), "wrong_shown_with_audit": sum(not row["rejected"] for row in wrong),
            "faithful_drafts": len(faithful), "faithful_rejected": sum(row["rejected"] for row in faithful),
            "by_kind": {kind: {"drafts": total, "caught": caught[kind]} for kind, total in Counter(row["label"] for row in wrong).items()},
            "missed": [row["case_id"] for row in wrong if not row["rejected"]], "rows": rows}


def _live(questions: list[dict], model: language.LanguageModel) -> dict:
    """A temporary local database, so the questions leave nothing behind. Synthetic customers only."""
    from .. import seed
    from ..db import Database
    from ..devdb import LocalPostgres
    from ..runtime import create_app

    os.environ.update(GRAPH_BACKEND="local", LAKE_ENABLED="false")
    cluster = LocalPostgres("critique")
    cluster.start(disposable=True)

    try:
        database = Database(cluster.create_database("critique"))
        database.create_schema()
        seed.load(database)
        report = {"audit_off": _ask(Team(create_app(database), model, critique_enabled=False), questions), "audit_on": _ask(Team(create_app(database), model), questions)}
        database.close()
    finally:
        cluster.stop()

    return report


def _ask(team: Team, questions: list[dict]) -> dict:
    answers = [team.assist(team.app.principal(question["user"]), question["message"]) for question in questions]

    return {"questions": len(questions), "rewrites": sum(len(answer.get("audit", [])) - 1 for answer in answers if answer.get("audit")),
            "failed": sum(answer["status"] == "ERROR" for answer in answers), "answers": [{name: answer.get(name) for name in ("status", "answer", "audit")} for answer in answers]}
