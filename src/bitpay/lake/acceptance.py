"""The checks that only the running containers can answer. Writes evidence/lake_acceptance.json. NOT RUN YET in this repository."""
from __future__ import annotations

import json

from .. import journal
from ..config import EVIDENCE_DIR
from ..db import Database
from ..runtime import create_app
from ..scenario import OPERATION_TYPES, Scenario
from . import recovery, stack
from .verify import event_reader, ledger_reader, shaped, trace

EVIDENCE_FILE = EVIDENCE_DIR / "lake_acceptance.json"


def run(db: Database) -> dict:
    """Needs a seeded database. The first run produces the six operations; later runs follow the same ones."""
    operation_ids, lake = _six_operations(db), recovery.StackLake(db)
    stages = {"ledger": ledger_reader(db), "event": event_reader(db), "lake table": lambda wanted: shaped(lake.read_operation(wanted)), "tray": lambda wanted: shaped(lake.read_tray(wanted))}
    evidence = {"before_arrival": trace(operation_ids, stages), "first_load": recovery.catch_up(db, lake), "repeated_publishing": recovery.catch_up(db, lake, repeat=True),
                "restarted_consumer": _restart(db, lake), "after_arrival": trace(operation_ids, stages)}
    summary = {"six_operations_agree": all(row["agree"] for row in evidence["after_arrival"]),
               "totals_reconciled": all(evidence[name]["reconciled"] for name in ("first_load", "repeated_publishing", "restarted_consumer"))}
    EVIDENCE_DIR.mkdir(exist_ok=True)
    EVIDENCE_FILE.write_text(json.dumps(journal.jsonable({"summary": summary, **evidence}), ensure_ascii=False, indent=1), encoding="utf-8")

    return summary


def _restart(db: Database, lake: recovery.StackLake) -> dict:
    """The new job reads both topics from the start and must end with the same rows."""
    stack.cancel_job()
    stack.submit_job()

    return recovery.catch_up(db, lake)


def _six_operations(db: Database) -> dict[str, str]:
    rows = db.fetch("""SELECT DISTINCT ON (operation_type) operation_type, operation_id FROM operations WHERE status = 'POSTED' AND pricing_profile = 'BIT_P2P' AND operation_type = ANY(%s)
                       ORDER BY operation_type, posted_at DESC, operation_id""", (list(OPERATION_TYPES),))
    found = {row["operation_type"]: row["operation_id"] for row in rows}

    return found if len(found) == len(OPERATION_TYPES) else Scenario(create_app(db)).run()
