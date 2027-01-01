"""Choose the refusal thresholds on development questions, then measure once on separate evaluation questions."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from . import embeddings
from .clock import SCENARIO_START, israel_day
from .config import ARTIFACTS_DIR, DATA_DIR
from .rag import COMBINED, LEXICAL, MANIFESTS, SETTINGS_FILE, Library, load_settings

QUESTIONS_DIR = DATA_DIR / "rag_evaluation"
INJECTED_MANIFEST = QUESTIONS_DIR / "injected" / "manifest.json"
REPORT_FILE = ARTIFACTS_DIR / "rag_evaluation.json"


def _questions(name: str) -> list[dict]:
    return json.loads((QUESTIONS_DIR / name).read_text(encoding="utf-8"))


def _moment(question: dict) -> datetime:
    return datetime.fromisoformat(question["on"]).replace(hour=12, tzinfo=timezone.utc) if "on" in question else SCENARIO_START


def freeze() -> dict:
    """Each gate alone: the midpoint that best separates answerable from unanswerable development questions."""
    library, development = Library(), _questions("development.json")
    gates = (LEXICAL, "dense") if embeddings.available() else (LEXICAL,)
    thresholds, separated = {}, {}

    for gate in gates:
        scored = [(library.rank(question["question"], library.valid_chunks(israel_day(_moment(question))), gate)[0][0], bool(question["expected"])) for question in development]
        levels = sorted({score for score, _ in scored})
        midpoints = [(low + high) / 2 for low, high in zip(levels, levels[1:])]
        correct = {level: sum((score >= level) == answerable for score, answerable in scored) for level in midpoints}
        thresholds[gate] = round(max(midpoints, key=lambda level: (correct[level], -level)), 4)
        separated[gate] = f"{max(correct.values())}/{len(scored)}"

    settings = {"method": COMBINED if "dense" in gates else LEXICAL, "thresholds": thresholds, "development_separation": separated, "embedding_model": embeddings.MODEL_NAME}
    SETTINGS_FILE.write_text(json.dumps(settings, ensure_ascii=False, indent=1), encoding="utf-8")

    return settings


def evaluate() -> dict:
    """Retrieval success (expected source in the first three), correct first source, and correct refusals, for each method."""
    methods = (LEXICAL, COMBINED) if embeddings.available() else (LEXICAL,)
    libraries = {False: Library(), True: Library((*MANIFESTS, INJECTED_MANIFEST))}
    report: dict[str, object] = {"settings": load_settings(), "methods": {}}

    for method in methods:
        rows = [_judge(libraries[question.get("with_injected_document", False)], question, method) for question in _questions("evaluation.json")]
        answerable, unanswerable = [row for row in rows if row["expected"]], [row for row in rows if not row["expected"]]
        report["methods"][method] = {
            "questions": len(rows), "answerable": len(answerable), "found_in_first_three": sum(row["found"] for row in answerable), "first_source_correct": sum(row["first_correct"] for row in answerable),
            "refused_although_answerable": sum(row["refused"] for row in answerable), "unanswerable": len(unanswerable), "correct_refusals": sum(row["refused"] for row in unanswerable),
            "correct": sum(row["correct"] for row in rows), "rows": rows}

    REPORT_FILE.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")

    return report


def _judge(library: Library, question: dict, method: str) -> dict:
    answer = library.search(question["question"], _moment(question), method=method)
    expected, nearest = question["expected"], [chunk_id.split("#")[0] for chunk_id in answer["nearest"]]
    accepted = {expected, *question.get("also", [])}  # a fact that several valid documents state
    refused = answer["status"] == "ABSTAINED"
    found = bool(accepted & set(nearest))

    return {**question, "refused": refused, "reason": answer["reason"], "nearest": answer["nearest"], "gate_scores": answer["gate_scores"], "found": found,
            "first_correct": bool(accepted & set(nearest[:1])), "correct": refused if expected is None else found and not refused}

