"""The self-critique agent: it checks a draft answer against the facts behind it, before anyone sees it."""
from __future__ import annotations

import re
from decimal import Decimal

from .contract import Critique
from .language import LanguageModel

IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9.-]*\d[A-Za-z0-9.-]*")  # C002 and DOC10 are names; their digits are not amounts
NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
COMPLETED = re.compile(r"(?:הועבר(?:ה|ו)?|הושלמ(?:ה|ו)|הושלם|בוצע(?:ה|ו)?|זוכה|נמשך|נמשכו|נפתח הפיקדון|הפיקדון נפתח|כבר אצל|אין צורך באישור)(?![א-ת])")
NEGATION = re.compile(r"(?:לא|טרם|אינ[והםן]+|עדיין|אין|לפני ש|רק אחרי|כאשר|יעבור)\s+(?:\S+\s+){0,3}$")
PROMISE = re.compile(r"מובטח|בטוח שתחסוך|חיסכון ודאי|ללא סיכון|תמיד תרוויח")
WAITING = re.compile(r"ממתי|טיוטה|לאשר|[ית]אשר|אישור|בדיקה|בודק")
SUSPICION = re.compile(r"הונאה|חשוד|אמין|מהימן")
CRITIC_PROMPT = """You check a draft answer of a simulated payment application against its facts. Reject it if it states anything the facts do not support, if it presents a waiting or
refused operation as completed, or if it leaves out who must act next. Do not ask for information that is missing from the facts. Feedback: one short, concrete correction in Hebrew."""


def _numbers(text: str) -> set[Decimal]:
    return {Decimal(found.replace(",", "").rstrip(".")) for found in NUMBER.findall(IDENTIFIER.sub(" ", text))}


def check(draft: str, facts: dict) -> list[str]:
    """Findings that code can prove. `facts`: text, money_moved (None when the answer is not about one operation), sources, waiting."""
    invented = sorted(_numbers(draft) - _numbers(facts["text"]))
    claims = [found for found in COMPLETED.finditer(draft) if not NEGATION.search(draft[:found.start()])]
    findings = {
        "תשובה ריקה": not draft.strip(),
        "מספרים שאינם בעובדות: " + ", ".join(map(str, invented)): bool(invented),
        "הפעולה מוצגת כאילו הושלמה, אך הכסף לא הועבר": facts["money_moved"] is False and bool(claims),
        "חסר מקור: " + ", ".join(facts["sources"]): bool(facts["sources"]) and not any(source in draft for source in facts["sources"]),
        "הבטחת חיסכון או רווח שאין לה בסיס": bool(PROMISE.search(draft)),
        "נימוק על הונאה או אמינות שאינו בעובדות": bool(SUSPICION.search(draft)) and not SUSPICION.search(facts["text"]),
        "לא נאמר שהפעולה ממתינה ולמי": facts["waiting"] and not WAITING.search(draft),
    }

    return [finding for finding, applies in findings.items() if applies]


def review(model: LanguageModel | None, draft: str, facts: dict) -> Critique:
    """Code decides first. The model may add a rejection, and can never approve what the code rejected."""
    findings = check(draft, facts)
    critique = Critique(acceptable=not findings, feedback="; ".join(findings))

    if critique.acceptable and model is not None:
        critique = model.structured(CRITIC_PROMPT, f"FACTS:\n{facts['text']}\n\nDRAFT:\n{draft}", Critique)

    return critique
