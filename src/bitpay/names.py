"""Hebrew names of stored codes, for the screens and for the sentences of the agents. Tools and reports keep the codes."""
from __future__ import annotations

TYPE_NAMES = {"WALLET_OPENING": "יתרת פתיחה", "TRANSFER": "העברה", "WITHDRAWAL": "משיכה", "CARD_FUNDING": "טעינה מכרטיס", "DEPOSIT_OPEN": "פתיחת פיקדון",
              "DEPOSIT_REDEMPTION": "פדיון פיקדון", "FEE_COLLECTION": "גביית עמלת קבלה", "SERVICE_CHARGE": "חיוב שירות"}
REASON_NAMES = {
    "UNSUPPORTED_OPERATION": "המודל אינו תומך בסוג הפעולה", "MODEL_SCORE_ALLOW": "ציון המודל נמוך מסף הבדיקה", "MODEL_SCORE_REVIEW": "ציון המודל מעל סף הבדיקה",
    "MODEL_SCORE_BLOCK": "ציון המודל מעל סף החסימה", "MODEL_UNAVAILABLE": "המודל אינו זמין", "TRAY_DATA_STALE": "הנתונים במגשים ישנים מדי", "ESSENTIAL_FEATURE_MISSING": "חסר נתון חיוני",
    "CONTACT_COUNT_MISSING": "אין מידע על מספר אנשי קשר", "CONTACT_COUNT_ALONE_CANNOT_BLOCK": "מספר אנשי הקשר לבדו אינו עילה לחסימה", "REVIEWER_BLOCK": "הבודק חסם את הפעולה",
}


def reasons(codes: list[str]) -> str:
    """A code without a name is shown as it is, so nothing disappears."""
    return ", ".join(REASON_NAMES.get(code, code) for code in codes)
