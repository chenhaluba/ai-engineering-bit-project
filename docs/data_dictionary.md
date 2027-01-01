# מילון נתונים

ההגדרות של קובצי המקור נמצאות ב־`data/base_data/data_dictionary.csv`, ב־`data/data_extension/data_dictionary.csv` וב־`data/fraud_data/fraud_feature_dictionary.csv`. כאן מתוארים המסד, המגשים והמאפיינים שהמערכת בונה.

סכומים: מספר שלם באגורות, בשדות שמסתיימים ב־`_agorot`. זמנים: UTC.

## טבלאות המסד

הסכימה המלאה, כולל אילוצים: `src/bitpay/sql/001_schema.sql`.

| נושא | טבלאות | מפתח או כלל |
|---|---|---|
| זהות | `customers`, `app_users`, `branches`, `representatives` | תפקיד וסניף נקבעים כאן |
| כסף | `accounts`, `ledger_transactions`, `ledger_entries` | הוספה בלבד. כל תנועה מסתכמת לאפס |
| פעולות | `operations`, `transfer_details`, `wallet_holds`, `payment_requests`, `approvals` | `operation_id`. מפתח בקשה ייחודי למשתמש |
| כרטיס | `cards`, `card_charges`, `simulated_gateway_charges` | הטבלה האחרונה מייצגת את הסולק החיצוני |
| עמלות ומגבלות | `fee_policies`, `fee_accruals`, `fee_invoices`, `fee_collection_authorizations`, `activity_limits`, `activity_counters` | צבירה אחת להעברה, חשבון אחד לחודש |
| פיקדונות | `deposit_products`, `deposit_positions`, `liquidity_preferences` | פדיון אחד לפיקדון |
| סיכון | `fraud_risk_assessments`, `fraud_reviews`, `device_contact_snapshots` | ציון ריק למשיכה |
| מוצרים ושירות | `products`, `pricing_plans`, `customer_products`, `service_usage`, `service_bills`, `billing_history_report` | היסטוריה וחיוב חדש בנפרד |
| קשר | `offers`, `plan_change_orders`, `service_cases`, `retention_cases`, `customer_interactions`, `follow_up_tasks`, `conversation_memory` | החלטה נשמרת עם הגרסה |
| תשתית | `exercise_clock`, `audit_log`, `outbox` | האירוע נכתב יחד עם השינוי |

חשבונות: `W-C001` ארנק, `DEP-C001` פיקדונות, `SYS-…` חשבונות מערכת.

## האגם

מוגדר ב־`flink/tables.sql`. לא הורץ.

| טבלה | שורה אחת לכל |
|---|---|
| `raw_messages` | הודעה שהתקבלה, גם כפולה |
| `rejected_records` | הודעה שנדחתה, עם הסיבה |
| `operation_events` | גרסה של פעולה |
| `operation_current` | פעולה, בגרסתה האחרונה |
| `ledger_entries` | שורת ספר |
| `entity_current` | רשומה עסקית, בגרסתה האחרונה |

## המגשים

מוגדרים ב־`cube/model/bitpay.js`. לא הורצו.

| מגש | שורה אחת לכל |
|---|---|
| `PaymentsTray` | פעולה |
| `BalanceTray` | ארנק, נכון לעכשיו. אין לסכם לאורך זמן |
| `CustomerTray` | לקוח |
| `DeviceContactsTray` | צילום ספירה |
| `UsageTray`, `BillingTray` | שימוש בשירות; חשבון שירות חודשי |
| `CustomerProductTray` | שיוך מוצר בטווח תוקף |
| `ServiceTray` | פנייה, שיחה או משימת המשך |
| `OfferTray` | הצעה |
| `DepositTray` | פיקדון |
| `RiskTray` | הערכה או תיק בדיקה |
| `FeeTray` | צבירה או חשבון עמלה |
| `ActivityLimitsTray` | מונה מגבלה |
| `Freshness` | זמן הנתונים האחרון |

שיעור השלמה, קבלה וחסימה: המכנה הוא פעולות או הצעות שהגיעו להכרעה, ולא כל מה שנוצר.

## מאפייני מודל ההונאה

סדר הקלט קבוע. גרסה: `fraud-features-2`.

| מאפיין | מקור | הגדרה |
|---|---|---|
| `amount_agorot` | PaymentsTray.candidate | סכום הקרן המבוקש בפעולה הנוכחית, באגורות; עמלה אינה נכללת כאן. |
| `available_before_agorot` | BalanceTray.current | יכולת התשלום לפני שמירת כסף עבור המועמד: יתרה רשומה פחות החזקות של פעולות אחרות. |
| `outgoing_count_1h` | PaymentsTray.posted | מספר העברות יוצאות שהושלמו בשעה האחרונה. |
| `outgoing_count_24h` | PaymentsTray.posted | מספר העברות יוצאות שהושלמו ביממה האחרונה. |
| `outgoing_amount_24h_agorot` | PaymentsTray.posted | סכום הקרנות של העברות יוצאות שהושלמו ביממה האחרונה. |
| `outgoing_count_30d` | PaymentsTray.posted | מספר העברות יוצאות שהושלמו ב-30 הימים האחרונים. |
| `avg_outgoing_amount_30d_agorot` | PaymentsTray.posted | ממוצע סכום קרן באגורות בחלון 30 יום, מעוגל לאגורה; 0 כשאין היסטוריה. |
| `distinct_recipients_24h` | PaymentsTray.posted | מספר מקבלים שונים בהעברות שהושלמו ביממה האחרונה. |
| `recipient_seen_before` | PaymentsTray.relationship | 1 אם קיימת העברה קודמת שהושלמה לאותו מקבל בחלון 30 יום; אחרת 0. |
| `account_age_days` | CustomerTray | מספר ימים שלמים מאז יצירת חשבון השולח. |
| `rejected_attempts_24h` | PaymentsTray.attempts | מספר ניסיונות קודמים שהסתיימו בדחייה עסקית או בדחיית מקבל ביממה האחרונה. |
| `phone_contacts_count` | DeviceContactsTray | מספר אנשי קשר שנצפה בצילום סינתטי של המכשיר; מספר שלם לא שלילי. אפס הוא מדידה תקפה, וריק הוא מידע חסר. |

העיבוד המקדים מוסיף יחס לסכום הממוצע, יחס ליתרה הזמינה ודגל חוסר לספירת אנשי הקשר.
