"""Evaluation charts, drawn from the saved measurements. Nothing is measured here."""
from __future__ import annotations

import json
import re
from pathlib import Path

import matplotlib
import matplotlib.pyplot as plt

from .agents.evaluation import REPORT_FILE as CRITIQUE_FILE
from .config import EVIDENCE_DIR
from .fraud import CARD_FILE

matplotlib.use("Agg")
ORANGE, NAVY, GRAY, CREAM = "#F54B1E", "#1E1928", "#8C8282", "#F5EBE1"
MIRRORED = str.maketrans("()", ")(")
LATIN_RUN = re.compile(r"[0-9A-Za-z.,%+\-]+")
CONTACT_GROUPS = {"missing": "חסר", "zero": "אפס", "1-10": "1-10", "11-100": "11-100", "over 100": "מעל 100"}
plt.rcParams.update({"font.family": ["Calibri", "DejaVu Sans"], "font.size": 12, "text.color": NAVY, "axes.labelcolor": NAVY, "xtick.color": NAVY, "ytick.color": NAVY, "axes.edgecolor": GRAY,
                     "axes.spines.top": False, "axes.spines.right": False})


def rtl(text: str) -> str:
    """matplotlib writes left to right, so Hebrew is reversed and the numbers inside it are turned back."""
    return LATIN_RUN.sub(lambda run: run[0][::-1], text[::-1].translate(MIRRORED))


def draw(folder: Path = EVIDENCE_DIR / "charts") -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    card, critique = json.loads(CARD_FILE.read_text(encoding="utf-8")), json.loads(CRITIQUE_FILE.read_text(encoding="utf-8"))

    return [_precision_recall(card, folder / "fraud_precision_recall.png"), _contact_groups(card, folder / "fraud_false_alerts_by_contacts.png"),
            _reliability(card, folder / "fraud_reliability.png"), _critique(critique, folder / "critique_before_after.png")]


def _canvas(title: str, across: str, up: str):
    figure, axes = plt.subplots(figsize=(7.2, 4.2), dpi=160)
    axes.set_title(rtl(title), loc="right", fontsize=14, fontweight="bold", pad=14)
    axes.set_xlabel(rtl(across))
    axes.set_ylabel(rtl(up))

    return figure, axes


def _save(figure, file: Path) -> Path:
    figure.tight_layout()
    figure.savefig(file)
    plt.close(figure)

    return file


def _precision_recall(card: dict, file: Path) -> Path:
    figure, axes = _canvas("ספירת אנשי הקשר כמעט לא שינתה את המודל", "שיעור גילוי", "דיוק חיובי")

    for variant, title, color, style in (("with_contacts", "עם ספירה", ORANGE, "-"), ("without_contacts", "בלי ספירה", NAVY, "--")):
        test = card["variants"][variant]["test"]
        curve = card["variants"][variant]["test_curve"]
        axes.plot(curve["recall"], curve["precision"], style, color=color, linewidth=1.8, label=f"{test['pr_auc']:.3f} {rtl(title)}")

    prevalence = card["variants"]["with_contacts"]["test"]["prevalence"]
    axes.axhline(prevalence, color=GRAY, linewidth=1, linestyle=":")
    axes.annotate(rtl(f"שכיחות {prevalence:.1%}"), (1, prevalence), textcoords="offset points", xytext=(0, 5), ha="right", fontsize=10)
    axes.set(xlim=(0, 1), ylim=(0, 1))
    axes.legend(title="PR-AUC", frameon=False)

    return _save(figure, file)


def _contact_groups(card: dict, file: Path) -> Path:
    groups = card["honest_customers_by_contacts"]
    figure, axes = _canvas("לקוחות תקינים עם מעט אנשי קשר נעצרו יותר", "מספר אנשי קשר (מספר הלקוחות התקינים במבחן)", "שיעור שהופנה לבדיקה בטעות")

    for shift, field, title, color in ((-0.2, "false_alert_rate_without_contacts", "בלי ספירה", NAVY), (0.2, "false_alert_rate_with_contacts", "עם ספירה", ORANGE)):
        bars = axes.bar([place + shift for place in range(len(groups))], [group[field] for group in groups], 0.36, color=color, label=rtl(title))
        axes.bar_label(bars, fmt=lambda share: f"{share:.0%}", fontsize=10, padding=2)

    axes.set_xticks(range(len(groups)), [f"{rtl(CONTACT_GROUPS[group['contacts']])}\n({group['honest_customers']})" for group in groups])
    axes.yaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1))
    axes.set_ylim(0, 0.75)
    axes.legend(frameon=False, loc="upper right")

    return _save(figure, file)


def _reliability(card: dict, file: Path) -> Path:
    bands = [band for band in card["reliability"] if band["rows"] >= card["threshold_rule"]["block_minimum_cases"]]
    figure, axes = _canvas("הציון נמוך מהשכיחות בפועל, ולכן אינו הסתברות", "ציון ממוצע בקבוצה", "שיעור ההונאה בפועל")
    axes.plot([0, 1], [0, 1], ":", color=GRAY, linewidth=1)
    axes.plot([band["mean_score"] for band in bands], [band["fraud_rate"] for band in bands], "o-", color=ORANGE, linewidth=1.8)

    for band in bands:
        axes.annotate(f"n={band['rows']}", (band["mean_score"], band["fraud_rate"]), textcoords="offset points", xytext=(8, -12), fontsize=10)

    axes.set(xlim=(0, 1), ylim=(0, 1))

    return _save(figure, file)


def _critique(report: dict, file: Path) -> Path:
    runs = [("לפני השיפור", report["first_rules"]), ("אחרי השיפור", report["prepared_drafts_rules"]["DEVELOPMENT"]), ("טיוטות בקרה", report["prepared_drafts_rules"]["CONTROL"])]
    figure, axes = _canvas("הביקורת העצמית עצרה את רוב הטיוטות השגויות", "הרצה", "טיוטות שגויות שהגיעו למשתמש")

    for shift, field, title, color in ((-0.2, "wrong_shown_without_audit", "בלי ביקורת", NAVY), (0.2, "wrong_shown_with_audit", "עם ביקורת", ORANGE)):
        axes.bar_label(axes.bar([place + shift for place in range(len(runs))], [run[field] for _, run in runs], 0.36, color=color, label=rtl(title)), fontsize=11, padding=2)

    axes.set_xticks(range(len(runs)), [rtl(name) for name, _ in runs])
    axes.legend(frameon=False, loc="upper right")
    axes.set_ylim(0, 16)

    return _save(figure, file)
