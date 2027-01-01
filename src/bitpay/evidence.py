"""Runs the tests and writes one table with the result of each of the 32 required families."""
from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree

from .config import EVIDENCE_DIR, ROOT

FAMILY = re.compile(r"test_f(\d\d)_")
TABLE_FILE = EVIDENCE_DIR / "test_families.md"
WORKERS = "8"
TITLES = ("טעינה חוזרת", "קלט", "לפני אישור מקבל", "השלמה אטומית", "דחייה, ביטול ופקיעה", "אישור שגוי", "מקביליות", "מרוץ", "החזקה עצמית", "בקשת תשלום", "קריאה ישירה לשרת", "כשל ואתחול",
          "חשבונאות", "מודל הונאה בפועל", "רעננות", "החלטת בודק", "הערכת מודל", "מסמכים", "אונטולוגיה", "אישור אנושי", "חיובי שירות", "פיקדון", "אירועים ואגם", "דוחות דרך שכבת המדדים",
          "ממשק וזיכרון", "תזמור", "משיכה", "מרוץ משיכה, העברה ופיקדון", "כרטיס מדומה", "מימון מפיקדון", "עמלות", "מגבלות")
LIMITS = {19: "נבדק מול אותו מיפוי ב־Python. Ontop עצמו לא אומת", 23: "נבדק מול היטל ייחוס ב־Python. Kafka, Flink ו־Iceberg לא אומתו",
          24: "נבדקו ההרשאה, ההתאמה וההגדרות. Cube, Doris ו־Superset לא אומתו"}


def run() -> dict:
    with tempfile.TemporaryDirectory() as folder:
        report = Path(folder) / "tests.xml"
        finished = subprocess.run([sys.executable, "-m", "pytest", "-q", "-n", WORKERS, f"--junitxml={report}"], cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                                  errors="replace")
        families = collect(report)

    EVIDENCE_DIR.mkdir(exist_ok=True)
    TABLE_FILE.write_text(table(families), encoding="utf-8")

    return {"exit_code": finished.returncode, "summary": finished.stdout.strip().splitlines()[-1], "table": str(TABLE_FILE.relative_to(ROOT))}


def collect(report: Path) -> dict[int, Counter]:
    """Outcomes by family. Family 0 holds the tests of the extensions and of the configuration."""
    families: dict[int, Counter] = defaultdict(Counter)

    for case in ElementTree.parse(report).iter("testcase"):
        found = FAMILY.search(case.get("name", ""))
        outcome = next((kind for kind in ("failure", "error", "skipped") if case.find(kind) is not None), "passed")
        families[int(found[1]) if found else 0][outcome] += 1

    return families


def table(families: dict[int, Counter]) -> str:
    lines = [f"# תוצאות לפי 32 משפחות הבדיקה\n\nנוצר ב־{datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC בפקודה `uv run bitpay evidence`. בדיקה שדילגו עליה אינה בדיקה שעברה.\n",
             "| מספר | משפחה | עברו | נכשלו | דולגו | הערה |", "|---|---|---|---|---|---|"]

    for number, title in [*enumerate(TITLES, 1), (0, "הרחבות ותצורה")]:
        count = families.get(number, Counter())
        lines.append(f"| {number or '—'} | {title} | {count['passed']} | {count['failure'] + count['error']} | {count['skipped']} | {LIMITS.get(number, '')} |")

    return "\n".join(lines) + "\n"
