# ארכיטקטורה וחוזים

```mermaid
flowchart TB
  UI["Gradio"] -->|"MCP + אסימון חתום"| MCP["שרת MCP"]
  NB["מחברת / לקוח אחר"] --> MCP
  MCP --> AG["סוכנים ב־LangGraph: קריאה, טיוטות ובקשות"]
  MCP --> SV["שירותים עסקיים"]
  AG --> SV
  SV --> PG[("PostgreSQL: ספר תנועות, אישורים, תיבת אירועים")]
  SV --> FM["מודל הונאה"]
  AG --> RAG["מסמכי מוצר"]
  SV --> OB["Ontop מעל PostgreSQL"]
  PG -->|"JSON"| KF["Kafka"] --> FL["Flink"] -->|"Iceberg / Parquet"| LK[("MinIO + Polaris")]
  LK --> DR["Doris"] --> CB["Cube"] --> SS["Superset"]
  CB --> SV
```

הקטע מ־Kafka עד Superset, וגם Ontop, מוגדר במאגר ולא הורץ.

## החלטות

- **מסגרת סוכנים: LangGraph 1.3.6.** המצבים והמעברים מפורשים, ולכן אפשר לבדוק שאין רקורסיה ושכשל אינו מוצג כהצלחה. מצב עסקי נשמר ב־PostgreSQL ולא בזיכרון של LangGraph.
- **הסוכן אינו מאשר.** רשימת הכלים שלו כוללת 16 כלים של קריאה, טיוטה ובקשת תשלום. בקשת תשלום נשלחת מיד למשלם, אך אינה מזיזה כסף בלי אישורו ובלי אישור המקבל. אין ברשימה אישור, דחייה או `assist_customer`.
- **זהות מגיעה מהאסימון בלבד.** מזהה לקוח או תפקיד בטיעוני הכלי אינם מעניקים הרשאה.
- **שלושה פורמטים, שלושה תפקידים.** JSON הוא פורמט ההודעה ב־Kafka. Iceberg הוא פורמט הטבלה: צילומי מצב וסכימה. Parquet הוא פורמט הקובץ שבו השורות שמורות.
- **כסף הוא מספר שלם באגורות.** שיעורים מחושבים ב־Decimal. זמנים נשמרים ב־UTC, וגבולות יום, חודש ושנה נקבעים לפי ישראל.

## יתרות ומקורות מימון

| מושג | הגדרה |
|---|---|
| יתרה רשומה | סכום שורות הספר בחשבון `W-` של הלקוח |
| החזקה | סכום שמור לפעולה פתוחה. אינו תנועה |
| זמינה | רשומה פחות החזקות פעילות |
| פיקדון | יתרת החשבון `DEP-`. הקרן כבר יצאה מהארנק |
| מסגרת כרטיס פנויה | מסגרת פחות חיובים ומסגרת שמורה. אינה כסף בארנק |

## מצבי פעולה

```mermaid
stateDiagram-v2
  [*] --> AWAITING_CONFIRMATION
  AWAITING_CONFIRMATION --> PENDING_RECIPIENT: שולח אישר, המודל אפשר
  AWAITING_CONFIRMATION --> REVIEW_REQUIRED: נדרש אדם
  REVIEW_REQUIRED --> PENDING_RECIPIENT: בודק אפשר, טרם אישור מקבל
  REVIEW_REQUIRED --> POSTED: בודק אפשר, כל האישורים קיימים
  REVIEW_REQUIRED --> BLOCKED
  PENDING_RECIPIENT --> REVIEW_REQUIRED: בדיקה חוזרת לפני רישום
  PENDING_RECIPIENT --> POSTED
  PENDING_RECIPIENT --> REJECTED
  AWAITING_CONFIRMATION --> PENDING_GATEWAY: כרטיס
  PENDING_GATEWAY --> RECONCILIATION_REQUIRED: אין תשובה
  PENDING_GATEWAY --> GATEWAY_CONFIRMED
  RECONCILIATION_REQUIRED --> GATEWAY_CONFIRMED
  GATEWAY_CONFIRMED --> POSTED
  PENDING_GATEWAY --> DECLINED
```

פעולה שלא הושלמה יכולה להתבטל או לפוג, חוץ מחיוב שכבר נשלח לסולק: אותו מבררים תחילה. לטיוטה שלא אושרה אין אירוע באגם.

## חוזה כלי

השרת חושף 51 כלים ואת המשאב לקריאה בלבד `catalog://products`. כל תשובה כוללת:

`operation_id, operation_type, status, row_version, next_action, expires_at, correlation_id, tool`

סירוב מוחזר עם `status: ERROR`, קוד קבוע, הודעה בעברית ופרטים. הקודים: `FORBIDDEN`, `INVALID_INPUT`, `INSUFFICIENT_FUNDS`, `LIMIT_EXCEEDED`, `STALE_VERSION`, `WRONG_STATE`, `AWAITING_HUMAN`, `IDEMPOTENCY_CONFLICT`, `NOT_ELIGIBLE`, `NEEDS_INFORMATION`, `NOT_FOUND`, `SOURCE_MISSING`, `UNAVAILABLE`. הרשימה המחייבת נמצאת ב־`src/bitpay/errors.py`.

| קבוצה | כלים |
|---|---|
| ארנק | `get_balance`, `get_activity_room`, `get_transactions`, `get_operation_status`, `explain_operation`, `get_funding_sources`, `get_deposits` |
| העברה ובקשה | `prepare_transfer`, `confirm_transfer`, `get_pending_incoming_transfers`, `approve_incoming_transfer`, `reject_incoming_transfer`, `cancel_operation`, `request_payment`, `get_payment_requests`, `approve_payment_request`, `reject_payment_request` |
| משיכה ומימון | `prepare_withdrawal`, `confirm_withdrawal`, `prepare_card_funding`, `confirm_card_funding`, `reconcile_card_funding`, `redeem_deposit` |
| עמלות ושירותים | `authorize_fee_collection`, `create_fee_invoices`, `use_paid_service`, `bill_paid_services` |
| הצעות ופיקדונות | `prepare_offer`, `open_deposit`, `get_offers`, `approve_offer_by_rep`, `accept_offer_by_customer`, `decline_offer`, `mature_deposits` |
| קשר | `update_liquidity_preferences`, `set_contact_permission`, `get_customers`, `record_interaction`, `get_follow_ups`, `update_follow_up`, `resolve_service_case` |
| בדיקה | `get_fraud_review_queue`, `review_fraud_case` |
| ידע ומדדים | `get_customer_insights`, `get_customer_relations`, `search_product_documents`, `get_business_metrics` |
| ניהול | `create_test_customer`, `advance_exercise_clock`, `get_system_overview` |
| שיחה | `assist_customer` |

הביטול אחיד לכל הסוגים, ולכן `cancel_operation` מחליף את `cancel_transfer` ואת `cancel_withdrawal`. באותו אופן `get_operation_status` מחליף את `get_withdrawal_status`.

## אירוע

האירוע נכתב לתיבת האירועים באותה עסקת מסד שבה השתנה המצב. מזהה הפעולה והגרסה קובעים את המפתח. שידור חוזר או איחור אינם מחליפים גרסה חדשה בישנה. האירוע נושא את שורות הספר, והקרן נספרת מהפעולה ולא מהשורות.
