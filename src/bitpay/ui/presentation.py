"""Turns tool answers into Hebrew text and table rows for the screens."""
from __future__ import annotations

from html import escape

from ..clock import readable as when
from ..money import format_ils
from ..names import TYPE_NAMES, reasons

STATUS_NAMES = {
    "AWAITING_CONFIRMATION": "טיוטה, טרם אושרה", "PENDING_RECIPIENT": "ממתינה לאישור המקבל", "REVIEW_REQUIRED": "בבדיקת בודק", "BLOCKED": "נחסמה", "POSTED": "הושלמה",
    "REJECTED": "נדחתה", "CANCELLED": "בוטלה", "EXPIRED": "פג תוקפה", "PENDING_GATEWAY": "ממתינה לחברת הכרטיס", "GATEWAY_CONFIRMED": "הכרטיס חויב, הזיכוי בתהליך",
    "RECONCILIATION_REQUIRED": "תוצאת החיוב לא ידועה, נדרש בירור", "PENDING_PAYER": "ממתינה לאישור המשלם", "PENDING_REP_APPROVAL": "ממתינה לאישור נציג",
    "REP_APPROVED": "ממתינה להחלטת הלקוח", "AWAITING_TRANSFER": "המשלם אישר, נותר אישור המקבל", "PAID": "שולמה", "NOT_COMPLETED": "לא הושלמה", "CUSTOMER_ACCEPTED": "הלקוח קיבל", "CUSTOMER_DECLINED": "הלקוח סירב", "NO_RESPONSE": "פג תוקפה ללא תשובה", "SUPERSEDED": "הוחלפה בהצעה חדשה", "DECLINED": "סורבה", "REP_REJECTED": "הנציג דחה", "OPEN": "פתוח", "MATURED": "נפדה",
    "WAITING_CONTACT_PERMISSION": "ממתין לרשות לפנות"}
WHO_ACTS = {
    "OWNER_CONFIRMATION": "יוזם הפעולה צריך לאשר את הסכום", "RECIPIENT_APPROVAL": "המקבל צריך לאשר את הסכום והעמלה", "FRAUD_REVIEW": "בודק מורשה צריך להחליט", "PAYER_APPROVAL": "המשלם צריך לאשר",
    "REPRESENTATIVE_APPROVAL": "נציג צריך לאשר את ההצעה", "CUSTOMER_DECISION": "הלקוח צריך להחליט", "RECONCILE_GATEWAY": "יש לברר מול חברת הכרטיס", "GATEWAY_RESULT": "ממתינים לחברת הכרטיס",
    "COMPLETE_POSTING": "הזיכוי יושלם בבירור"}
ERROR_HINTS = {"STALE_VERSION": "הפרטים השתנו מאז שהוצגו. רעננו ובדקו שוב.", "FORBIDDEN": "הפעולה אינה מותרת למשתמש הזה.", "EXPIRED": "יש ליצור פעולה חדשה."}
SOURCE_NAMES = {"WALLET": "יתרת הארנק", "CARD": "כרטיס מדומה", "MATURED_DEPOSIT": "פיקדון שהבשיל", "LOCKED_DEPOSIT": "פיקדון נעול"}


def money(agorot: int | None) -> str:
    return "—" if agorot is None else format_ils(agorot)


def status(name: str | None) -> str:
    return STATUS_NAMES.get(name or "", name or "—")


def failure(answer: dict) -> str:
    hint = ERROR_HINTS.get(answer.get("error", ""), "")
    questions = " ".join(answer.get("details", {}).get("questions", []))

    return " ".join(part for part in (f"**הפעולה לא בוצעה.** {answer.get('message', '')}", questions, hint) if part)


def operation(answer: dict) -> str:
    """Whether money moved stands first, then who must act and until when."""
    moved = "**הכסף עבר.**" if answer.get("money_moved") else "**הכסף עדיין לא עבר.**" if answer.get("next_action") not in (None, "NONE") else "**לא עבר כסף.**"
    parts = [moved, f"{status(answer['status'])}, {money(answer.get('amount_agorot'))}."]
    parts += [answer["explanation"]] if answer.get("explanation") else []
    parts += [WHO_ACTS[answer["next_action"]] + "."] if answer.get("next_action") in WHO_ACTS else []
    parts += [f"בתוקף עד {when(answer['expires_at'])}."] if answer.get("expires_at") and answer.get("next_action") != "NONE" else []
    parts += [f"חסרים בארנק {money(answer['funding_gap_agorot'])}. אפשר לטעון מכרטיס במסך מקור המימון."] if answer.get("funding_gap_agorot") else []

    return " ".join(parts) + f"\n\nמזהה: `{answer['operation_id']}`"


def incoming(answer: dict) -> str:
    return (f"**{money(answer['credit_agorot'])}** מאת {answer['customer_id']}. יזוכו במלואם.\n\n"
            f"עמלת קבלה: **{money(answer['recipient_fee_agorot'])}** (שיעור {float(answer['recipient_fee_rate']):.2%} על {money(answer['taxable_agorot'])} שמעל הסף החודשי). "
            f"העמלה תיגבה בסוף החודש ולא מהסכום הזה. הצעת עמלה גרסה {answer['fee_quote_version']}, בתוקף עד {when(answer['expires_at'])}.")


def offer(answer: dict) -> str:
    figures = answer["calculation"]

    if answer["offer_kind"] == "SERVICE_PLAN":
        terms = (f"מעבר מ־{answer['current_plan_id']} ל־**{answer['proposed_plan_id']}** במוצר {answer['product_id']}.\n\nבשימוש של {figures['quantity']} יחידות בחודש: היום "
                 f"{money(figures['current_cost_agorot'])}, בתוכנית המוצעת **{money(figures['proposed_cost_agorot'])}**.")
    else:
        terms = (f"פיקדון {answer['product_id']}: קרן **{money(answer['principal_agorot'])}** ל־{figures['term_days']} ימים. ריבית צפויה בסוף התקופה: "
                 f"{money(figures['expected_interest_agorot'])}. הכסף נעול עד אז.")

    return (f"{terms}\n\n{' '.join(answer['assumptions'])}\n\n{status(answer['status'])}. גרסה {answer['offer_version']}, בתוקף עד {when(answer['expires_at'])}. "
            f"מקור התנאים: {', '.join(answer['source_document_ids'])}. מזהה: `{answer['offer_id']}`")


def review_case(answer: dict) -> str:
    score = "המודל אינו תומך בסוג הפעולה הזה, ולכן אין ציון." if answer["model_score"] is None else f"ציון המודל: **{answer['model_score']:.3f}**. זה ציון לדירוג, לא הסתברות."

    return (f"{TYPE_NAMES[answer['operation_type']]} על סך **{money(answer['amount_agorot'])}**, מ־{answer['customer_id']} אל {answer['counterparty_customer_id'] or 'יעד חיצוני מדומה'}.\n\n{score}\n\n"
            f"סיבות: {reasons(answer['reason_codes'])}. שלב: {answer['assessment_phase']}. מודל: {answer['model_version'] or 'לא הופעל'}. גרסת מאפיינים: {answer['feature_schema_version'] or 'לא חושבו'}.\n\n"
            f"יש להחליט עד {when(answer['expires_at'])}. אישור הבודק אינו מחליף את אישור המקבל ואינו מאריך את התוקף.")


def table(title: str, headers: list[str], rows: list[list[str]], empty: str) -> str:
    """Plain HTML, because the table component of Gradio draws rows left to right under right-to-left headers. Every cell is escaped."""
    head = "".join(f"<th scope='col'>{escape(name)}</th>" for name in headers)
    body = "".join(f"<tr>{''.join(f'<td>{escape(str(cell)).replace(' ₪', '&nbsp;₪')}</td>' for cell in row)}</tr>" for row in rows)
    content = f"<div class='table-scroll'><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>" if rows else f"<p>{escape(empty)}</p>"

    return f"<section class='rows'><h3>{escape(title)}</h3>{content}</section>"


def movement_table(rows: list[dict]) -> str:
    return table("כל פעולה פעם אחת", ["מועד", "סוג", "מול", "סכום", "מצב", "שינוי בארנק"], [[when(row["posted_at"] or row["created_at"]), row["type_name"], row["counterparty_customer_id"] or "", money(row["amount_agorot"]), status(row["status"]),
             money(row["wallet_change_agorot"]) if row["money_moved"] else "לא עבר כסף"] for row in rows], "אין עדיין פעולות.")


def deposit_table(rows: list[dict]) -> str:
    return table("פיקדונות", ["מזהה", "מוצר", "קרן", "מועד סיום", "ריבית צפויה", "ריבית ששולמה", "מצב"], [[row["deposit_position_id"], row["deposit_product_id"], money(row["principal_agorot"]), when(row["matures_at"]), money(row["expected_interest_agorot"]), money(row["paid_interest_agorot"]),
             "ניתן לפדיון" if row["redeemable"] else status(row["status"])] for row in rows], "אין פיקדונות. אפשר לבקש פיקדון במסך הצעות וקשר.")


def source_table(rows: list[dict]) -> str:
    return table("מקורות אפשריים", ["מקור", "מזהה", "זמין", "מועד סיום"], [[SOURCE_NAMES.get(row["source"], row["source"]), row.get("card_id") or row.get("deposit_position_id") or "", money(row["available_agorot"]),
             when(row["matures_at"]) if row.get("matures_at") else ""] for row in rows], "לא נמצאו מקורות.")
