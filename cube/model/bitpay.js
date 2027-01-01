// The trays. Business definitions live here and only here; Flink supplies facts and Doris executes.
// Every tray carries branch_id, and the row filter of the access policy is applied by Cube, not by a dashboard filter.

const L = 'lake.bitpay';
const text = (path) => `get_json_string(e.content, '$.${path}')`;
const whole = (path) => `CAST(get_json_string(e.content, '$.${path}') AS BIGINT)`;
const moment = (path) => `CAST(REPLACE(REPLACE(get_json_string(e.content, '$.${path}'), 'T', ' '), 'Z', '') AS DATETIME(6))`;
const israel = (column, pattern) => `DATE_FORMAT(CONVERT_TZ(${column}, 'UTC', 'Asia/Jerusalem'), '${pattern}')`;

const CUSTOMERS = `(SELECT e.entity_id AS customer_id, ${text('customer_name')} AS customer_name, ${text('branch_id')} AS branch_id,
  ${text('assigned_representative_id')} AS representative_id, ${text('account_status')} AS account_status, ${text('marketing_consent')} AS marketing_consent,
  ${text('do_not_contact')} AS do_not_contact, ${text('follow_up_permission')} AS follow_up_permission, e.occurred_at
  FROM ${L}.entity_current e WHERE e.entity_type = 'CUSTOMER')`;

// One row per record of a type, with the branch of its customer. The customer side has one row per key, so nothing multiplies.
const recordRows = (type, columns) => `SELECT e.entity_id, e.entity_version, e.customer_id, c.branch_id, e.occurred_at, ${columns}
  FROM ${L}.entity_current e LEFT JOIN ${CUSTOMERS} c ON c.customer_id = e.customer_id WHERE e.entity_type IN (${type.map((name) => `'${name}'`).join(', ')})`;

const d = (sql, type, title, extra) => ({ sql: () => sql, type, title, description: title, ...(extra || {}) });
const key = (sql, title) => d(sql, 'string', title, { primaryKey: true, public: true });
const count = (title, filter) => ({ type: 'count', title, description: title, ...(filter ? { filters: [{ sql: () => filter }] } : {}) });
const sum = (sql, title, filter) => ({ sql: () => sql, type: 'sum', title, description: `${title}, באגורות`, ...(filter ? { filters: [{ sql: () => filter }] } : {}) });

const HIDDEN = [{ group: '*', member_level: { includes: [] } }]; // a cube without a policy would be open to any signed token
const fresh = { refreshKey: { every: '1 second' } };
// Each view repeats its policy in full: Cube resolves securityContext only when it is written inside the view itself.
const recordDimensions = () => ({
  entity_id: key('entity_id', 'מזהה רשומה'), entity_version: d('entity_version', 'number', 'גרסה'), customer_id: d('customer_id', 'string', 'מזהה לקוח'),
  branch_id: d('branch_id', 'string', 'סניף'), occurred_at: d('occurred_at', 'time', 'זמן העדכון'),
  business_month: d(israel('occurred_at', '%Y-%m'), 'string', 'חודש עסקי בישראל'),
});

// ------------------------------------------------------------------ PaymentsTray: one row per operation, at its newest version
cube('PaymentsBase', {
  public: false, ...fresh, access_policy: HIDDEN,
  sql: () => `SELECT o.*, c.branch_id, r.branch_id AS recipient_branch_id, ${israel('COALESCE(o.posted_at, o.created_at)', '%Y-%m')} AS business_month
    FROM ${L}.operation_current o LEFT JOIN ${CUSTOMERS} c ON c.customer_id = o.sender_id LEFT JOIN ${CUSTOMERS} r ON r.customer_id = o.recipient_id`,
  dimensions: {
    operation_id: key('operation_id', 'מזהה פעולה'), operation_type: d('operation_type', 'string', 'סוג פעולה'), operation_version: d('operation_version', 'number', 'גרסה'),
    pricing_profile: d('pricing_profile', 'string', 'פרופיל תמחור'), status: d('status', 'string', 'מצב'), status_reason: d('status_reason', 'string', 'סיבה'),
    sender_id: d('sender_id', 'string', 'בעל הפעולה'), recipient_id: d('recipient_id', 'string', 'מקבל'), branch_id: d('branch_id', 'string', 'סניף השולח'),
    recipient_branch_id: d('recipient_branch_id', 'string', 'סניף המקבל'), business_month: d('business_month', 'string', 'חודש עסקי בישראל'),
    ledger_transaction_id: d('ledger_transaction_id', 'string', 'מזהה בספר'), principal_agorot: d('principal_agorot', 'number', 'קרן באגורות'),
    created_at: d('created_at', 'time', 'נוצרה'), posted_at: d('posted_at', 'time', 'הושלמה'), recorded_at: d('recorded_at', 'time', 'נרשמה'),
  },
  measures: {
    operations: count('מספר פעולות'),
    posted_transfers: count('העברות שהושלמו', "operation_type = 'TRANSFER' AND status = 'POSTED'"),
    posted_transfer_agorot: sum('principal_agorot', 'קרן העברות שהושלמו', "operation_type = 'TRANSFER' AND status = 'POSTED'"),
    waiting: count('ממתינות', "status IN ('PENDING_RECIPIENT', 'REVIEW_REQUIRED', 'PENDING_GATEWAY', 'RECONCILIATION_REQUIRED')"),
    rejected: count('נדחו', "status = 'REJECTED'"), expired: count('פגו', "status = 'EXPIRED'"), blocked: count('נחסמו', "status = 'BLOCKED'"),
    withdrawal_agorot: sum('principal_agorot', 'משיכות שהושלמו', "operation_type = 'WITHDRAWAL' AND status = 'POSTED'"),
    card_funding_agorot: sum('principal_agorot', 'טעינות כרטיס שהושלמו', "operation_type = 'CARD_FUNDING' AND status = 'POSTED'"),
    decided_transfers: count('העברות שהגיעו להכרעה', "operation_type = 'TRANSFER' AND status IN ('POSTED', 'REJECTED', 'EXPIRED', 'BLOCKED', 'CANCELLED')"),
    principal: sum('principal_agorot', 'קרן בכל המצבים'),
    completion_rate: { sql: () => `1.0 * ${posted_transfers} / NULLIF(${decided_transfers}, 0)`, type: 'number', format: 'percent', title: 'שיעור השלמה', description: 'מכנה: העברות שהגיעו להכרעה. ממתינות אינן נכללות' },
  },
});
view('PaymentsTray', {
  public: true, title: 'מגש תשלומים', description: 'שורה אחת לפעולה בגרסתה האחרונה. העברה נספרת פעם אחת, אצל השולח', cubes: [{ join_path: PaymentsBase, includes: '*' }],
  access_policy: [
    { group: 'admin', row_level: { allow_all: true } },
    { group: 'branch', row_level: { filters: [{ member: 'branch_id', operator: 'equals', values: [securityContext.branch_id] }] } },
    { group: 'feature_service', row_level: { filters: [{ member: 'sender_id', operator: 'equals', values: [securityContext.customer_id] }] } },
  ],
});

// ------------------------------------------------------------------ BalanceTray: one row per wallet, now
cube('BalanceBase', {
  public: false, ...fresh, access_policy: HIDDEN,
  sql: () => `SELECT c.customer_id, c.branch_id, COALESCE(b.booked, 0) AS booked_agorot, COALESCE(h.held, 0) AS held_agorot, COALESCE(p.deposits, 0) AS deposit_agorot, n.data_time
    FROM ${CUSTOMERS} c
    LEFT JOIN (SELECT account_id, SUM(amount_agorot) AS booked FROM ${L}.ledger_entries GROUP BY account_id) b ON b.account_id = CONCAT('W-', c.customer_id)
    LEFT JOIN (SELECT account_id, SUM(amount_agorot) AS deposits FROM ${L}.ledger_entries GROUP BY account_id) p ON p.account_id = CONCAT('DEP-', c.customer_id)
    LEFT JOIN (SELECT sender_id, SUM(held_agorot) AS held FROM ${L}.operation_current GROUP BY sender_id) h ON h.sender_id = c.customer_id
    CROSS JOIN (SELECT MAX(recorded_at) AS data_time FROM ${L}.operation_current) n`,
  dimensions: {
    customer_id: key('customer_id', 'מזהה לקוח'), branch_id: d('branch_id', 'string', 'סניף'), booked_agorot: d('booked_agorot', 'number', 'יתרה רשומה באגורות'),
    held_agorot: d('held_agorot', 'number', 'סכום שמור באגורות'), available_agorot: d('booked_agorot - held_agorot', 'number', 'יתרה זמינה באגורות'),
    deposit_agorot: d('deposit_agorot', 'number', 'קרן נעולה באגורות'), data_time: d('data_time', 'time', 'מועד הצילום'),
  },
  measures: { wallets: count('ארנקים'), booked: sum('booked_agorot', 'סך יתרות רשומות בצילום'), held: sum('held_agorot', 'סך סכומים שמורים בצילום'),
    available: sum('booked_agorot - held_agorot', 'סך יתרות זמינות בצילום'), deposits: sum('deposit_agorot', 'סך קרן נעולה בצילום') },
});
view('BalanceTray', { public: true, title: 'מגש יתרות', description: 'צילום נוכחי אחד לארנק. אין לסכם צילומים לאורך זמן', cubes: [{ join_path: BalanceBase, includes: '*' }], access_policy: [
    { group: 'admin', row_level: { allow_all: true } },
    { group: 'branch', row_level: { filters: [{ member: 'branch_id', operator: 'equals', values: [securityContext.branch_id] }] } },
  ] });

// ------------------------------------------------------------------ CustomerTray and DeviceContactsTray
cube('CustomerBase', {
  public: false, ...fresh, access_policy: HIDDEN, sql: () => `SELECT * FROM ${CUSTOMERS} c`,
  dimensions: {
    customer_id: key('customer_id', 'מזהה לקוח'), customer_name: d('customer_name', 'string', 'שם בדיוני'), branch_id: d('branch_id', 'string', 'סניף'),
    representative_id: d('representative_id', 'string', 'נציג'), account_status: d('account_status', 'string', 'מצב חשבון'), marketing_consent: d('marketing_consent', 'string', 'הסכמה שיווקית'),
    do_not_contact: d('do_not_contact', 'string', 'לא לפנות'), follow_up_permission: d('follow_up_permission', 'string', 'רשות לפניית המשך'),
  },
  measures: { customers: count('לקוחות') },
});
view('CustomerTray', { public: true, title: 'מגש לקוחות', description: 'שורה אחת ללקוח', cubes: [{ join_path: CustomerBase, includes: '*' }], access_policy: [
    { group: 'admin', row_level: { allow_all: true } },
    { group: 'branch', row_level: { filters: [{ member: 'branch_id', operator: 'equals', values: [securityContext.branch_id] }] } },
  ] });

cube('DeviceContactsBase', {
  public: false, ...fresh, access_policy: HIDDEN, sql: () => recordRows(['DEVICE_CONTACTS'], `${whole('phone_contacts_count')} AS phone_contacts_count, ${text('status')} AS status, ${text('source')} AS source, ${moment('available_at')} AS available_at`),
  dimensions: { ...recordDimensions(), phone_contacts_count: d('phone_contacts_count', 'number', 'מספר אנשי קשר'), status: d('status', 'string', 'מצב הצילום'), source: d('source', 'string', 'מקור'),
    available_at: d('available_at', 'time', 'זמין מ') },
  measures: { snapshots: count('צילומים') },
});
view('DeviceContactsTray', { public: true, title: 'מגש אנשי קשר', description: 'שורה אחת לצילום ספירה. לבחור רק צילום שהיה זמין לפני ההחלטה', cubes: [{ join_path: DeviceContactsBase, includes: '*' }], access_policy: [
    { group: 'admin', row_level: { allow_all: true } },
    { group: 'branch', row_level: { filters: [{ member: 'branch_id', operator: 'equals', values: [securityContext.branch_id] }] } },
  ] });

// ------------------------------------------------------------------ UsageTray and BillingTray: the other paid services only
cube('UsageBase', {
  public: false, ...fresh, access_policy: HIDDEN, sql: () => recordRows(['SERVICE_USAGE'], `${text('product_id')} AS product_id, ${text('plan_id')} AS plan_id, ${text('pricing_profile')} AS pricing_profile, ${text('billing_period')} AS billing_period, ${whole('quantity')} AS quantity`),
  dimensions: { ...recordDimensions(), product_id: d('product_id', 'string', 'מוצר'), plan_id: d('plan_id', 'string', 'תוכנית'), pricing_profile: d('pricing_profile', 'string', 'פרופיל תמחור'),
    billing_period: d('billing_period', 'string', 'חודש'), business_month: d('billing_period', 'string', 'חודש') },
  measures: { uses: count('רשומות שימוש'), quantity: { sql: () => 'quantity', type: 'sum', title: 'יחידות', description: 'יחידות שימוש' } },
});
view('UsageTray', { public: true, title: 'מגש שימוש', description: 'שורה אחת לשימוש בשירות בתשלום', cubes: [{ join_path: UsageBase, includes: '*' }], access_policy: [
    { group: 'admin', row_level: { allow_all: true } },
    { group: 'branch', row_level: { filters: [{ member: 'branch_id', operator: 'equals', values: [securityContext.branch_id] }] } },
  ] });

cube('BillingBase', {
  public: false, ...fresh, access_policy: HIDDEN, sql: () => recordRows(['SERVICE_BILL'], `${text('product_id')} AS product_id, ${text('plan_id')} AS plan_id, ${text('billing_period')} AS billing_period, ${text('status')} AS status, ${whole('total_agorot')} AS total_agorot`),
  dimensions: { ...recordDimensions(), product_id: d('product_id', 'string', 'מוצר'), plan_id: d('plan_id', 'string', 'תוכנית'), billing_period: d('billing_period', 'string', 'חודש'), business_month: d('billing_period', 'string', 'חודש'), status: d('status', 'string', 'מצב') },
  measures: { bills: count('חשבונות שירות'), billed: sum('total_agorot', 'חויב'), paid: sum('total_agorot', 'שולם', "status = 'PAID'") },
});
view('BillingTray', { public: true, title: 'מגש חיובי שירותים', description: 'שורה אחת לחשבון חודשי של שירות. אינו כולל עמלות קבלה', cubes: [{ join_path: BillingBase, includes: '*' }], access_policy: [
    { group: 'admin', row_level: { allow_all: true } },
    { group: 'branch', row_level: { filters: [{ member: 'branch_id', operator: 'equals', values: [securityContext.branch_id] }] } },
  ] });

// ------------------------------------------------------------------ CustomerProductTray, ServiceTray, OfferTray
cube('CustomerProductBase', {
  public: false, ...fresh, access_policy: HIDDEN, sql: () => recordRows(['CUSTOMER_PRODUCT'], `${text('product_id')} AS product_id, ${text('plan_id')} AS plan_id, ${moment('effective_from')} AS effective_from, ${moment('effective_to')} AS effective_to`),
  dimensions: { ...recordDimensions(), product_id: d('product_id', 'string', 'מוצר'), plan_id: d('plan_id', 'string', 'תוכנית'), effective_from: d('effective_from', 'time', 'בתוקף מ'), effective_to: d('effective_to', 'time', 'בתוקף עד') },
  measures: { assignments: count('שיוכים'), open_assignments: count('שיוכים ללא סיום', 'effective_to IS NULL') },
});
view('CustomerProductTray', { public: true, title: 'מגש מוצרי לקוח', description: 'שורה אחת לשיוך בטווח תוקף', cubes: [{ join_path: CustomerProductBase, includes: '*' }], access_policy: [
    { group: 'admin', row_level: { allow_all: true } },
    { group: 'branch', row_level: { filters: [{ member: 'branch_id', operator: 'equals', values: [securityContext.branch_id] }] } },
  ] });

cube('ServiceBase', {
  public: false, ...fresh, access_policy: HIDDEN, sql: () => recordRows(['SERVICE_CASE', 'INTERACTION', 'FOLLOW_UP'], `e.entity_type AS record_type,
    COALESCE(${text('assigned_representative_id')}, ${text('representative_id')}, ${text('assigned_rep_id')}) AS representative_id,
    COALESCE(${text('status')}, ${text('outcome')}) AS status, COALESCE(${text('purpose')}, ${text('case_type')}) AS purpose`),
  dimensions: { ...recordDimensions(), record_type: d('record_type', 'string', 'סוג רשומה'), representative_id: d('representative_id', 'string', 'נציג'), status: d('status', 'string', 'מצב'), purpose: d('purpose', 'string', 'מטרה') },
  measures: { service_records: count('רשומות'), open_cases: count('פניות פתוחות', "record_type = 'SERVICE_CASE' AND status = 'OPEN'"), open_follow_ups: count('משימות פתוחות', "record_type = 'FOLLOW_UP' AND status IN ('OPEN', 'WAITING_CONTACT_PERMISSION')") },
});
view('ServiceTray', { public: true, title: 'מגש שירות וקשר', description: 'שורה אחת לפנייה, אינטראקציה או משימת המשך', cubes: [{ join_path: ServiceBase, includes: '*' }], access_policy: [
    { group: 'admin', row_level: { allow_all: true } },
    { group: 'branch', row_level: { filters: [{ member: 'branch_id', operator: 'equals', values: [securityContext.branch_id] }] } },
  ] });

cube('OfferBase', {
  public: false, ...fresh, access_policy: HIDDEN, sql: () => recordRows(['OFFER'], `${text('offer_version')} AS offer_version, ${text('offer_kind')} AS offer_kind, ${text('product_id')} AS product_id, ${text('status')} AS status, ${text('trigger_rule')} AS trigger_rule,
    ${text('approved_by_rep_id')} AS representative_id, ${text('decline_reason')} AS decline_reason, get_json_string(e.content, '$.source_document_ids') AS source_document_ids`),
  dimensions: { ...recordDimensions(), offer_version: d('offer_version', 'number', 'גרסת הצעה'), offer_kind: d('offer_kind', 'string', 'סוג הצעה'), product_id: d('product_id', 'string', 'מוצר'), status: d('status', 'string', 'מצב'),
    trigger_rule: d('trigger_rule', 'string', 'הכלל שהופעל'), representative_id: d('representative_id', 'string', 'נציג מאשר'), decline_reason: d('decline_reason', 'string', 'סיבת סירוב'), source_document_ids: d('source_document_ids', 'string', 'אסמכתאות') },
  measures: { offers: count('הצעות'), accepted: count('התקבלו', "status = 'CUSTOMER_ACCEPTED'"), declined: count('סורבו', "status = 'CUSTOMER_DECLINED'"),
    acceptance_rate: { sql: () => `1.0 * ${accepted} / NULLIF(${accepted} + ${declined}, 0)`, type: 'number', format: 'percent', title: 'שיעור קבלה', description: 'מכנה: הצעות שהלקוח החליט לגביהן' } },
});
view('OfferTray', { public: true, title: 'מגש הצעות', description: 'שורה אחת להצעה בגרסתה האחרונה', cubes: [{ join_path: OfferBase, includes: '*' }], access_policy: [
    { group: 'admin', row_level: { allow_all: true } },
    { group: 'branch', row_level: { filters: [{ member: 'branch_id', operator: 'equals', values: [securityContext.branch_id] }] } },
  ] });

// ------------------------------------------------------------------ DepositTray
cube('DepositBase', {
  public: false, ...fresh, access_policy: HIDDEN, sql: () => recordRows(['DEPOSIT'], `${text('deposit_product_id')} AS deposit_product_id, ${text('status')} AS status, ${whole('principal_agorot')} AS principal_agorot, ${whole('maturity_interest_agorot')} AS interest_agorot,
    ${moment('opened_at')} AS opened_at, ${moment('matures_at')} AS matures_at`),
  dimensions: { ...recordDimensions(), deposit_product_id: d('deposit_product_id', 'string', 'מוצר פיקדון'), status: d('status', 'string', 'מצב'), opened_at: d('opened_at', 'time', 'נפתח'), matures_at: d('matures_at', 'time', 'מועד פדיון') },
  measures: { deposits: count('פיקדונות'), open_deposits: count('פיקדונות פתוחים', "status = 'OPEN'"), locked_principal: sum('principal_agorot', 'קרן נעולה', "status = 'OPEN'"),
    expected_interest: sum('interest_agorot', 'ריבית צפויה, טרם נרשמה', "status = 'OPEN'"), paid_interest: sum('interest_agorot', 'ריבית שנרשמה', "status = 'MATURED'") },
});
view('DepositTray', { public: true, title: 'מגש פיקדונות', description: 'שורה אחת לפיקדון', cubes: [{ join_path: DepositBase, includes: '*' }], access_policy: [
    { group: 'admin', row_level: { allow_all: true } },
    { group: 'branch', row_level: { filters: [{ member: 'branch_id', operator: 'equals', values: [securityContext.branch_id] }] } },
  ] });

// ------------------------------------------------------------------ RiskTray: assessments and reviews, kept apart by record_type
cube('RiskBase', {
  public: false, ...fresh, access_policy: HIDDEN, sql: () => recordRows(['RISK_ASSESSMENT', 'FRAUD_REVIEW'], `e.entity_type AS record_type, ${text('operation_id')} AS operation_id, ${text('operation_type')} AS operation_type, ${text('assessment_phase')} AS phase,
    COALESCE(${text('decision')}, ${text('reviewer_decision')}) AS decision, ${text('review_status')} AS review_status, ${text('model_version')} AS model_version,
    CAST(${text('model_score')} AS DOUBLE) AS model_score, get_json_string(e.content, '$.reason_codes') AS reason_codes, ${moment('created_at')} AS opened_at, ${moment('resolved_at')} AS resolved_at`),
  dimensions: { ...recordDimensions(), record_type: d('record_type', 'string', 'סוג רשומה'), operation_id: d('operation_id', 'string', 'מזהה פעולה'), operation_type: d('operation_type', 'string', 'סוג פעולה'), phase: d('phase', 'string', 'שלב'),
    decision: d('decision', 'string', 'החלטה'), review_status: d('review_status', 'string', 'מצב תיק'), model_version: d('model_version', 'string', 'גרסת מודל'), model_score: d('model_score', 'number', 'ציון, אינו הוכחה'),
    reason_codes: d('reason_codes', 'string', 'סיבות'), opened_at: d('opened_at', 'time', 'תיק נפתח'), resolved_at: d('resolved_at', 'time', 'תיק נסגר') },
  measures: { assessments: count('הערכות', "record_type = 'RISK_ASSESSMENT'"), allowed: count('המשך', "record_type = 'RISK_ASSESSMENT' AND decision = 'ALLOW'"), reviewed: count('בדיקה', "record_type = 'RISK_ASSESSMENT' AND decision = 'REVIEW'"),
    blocked: count('חסימה', "record_type = 'RISK_ASSESSMENT' AND decision = 'BLOCK'"), open_reviews: count('תיקים פתוחים', "record_type = 'FRAUD_REVIEW' AND review_status = 'OPEN'"),
    block_rate: { sql: () => `1.0 * ${blocked} / NULLIF(${assessments}, 0)`, type: 'number', format: 'percent', title: 'שיעור חסימה', description: 'מכנה: כל ההערכות, כולל הערכה חוזרת לפני השלמה' } },
});
view('RiskTray', { public: true, title: 'מגש סיכון', description: 'שורה אחת להערכה או לתיק בדיקה. אינו קלט לאותו חיזוי', cubes: [{ join_path: RiskBase, includes: '*' }], access_policy: [
    { group: 'admin', row_level: { allow_all: true } },
    { group: 'branch', row_level: { filters: [{ member: 'branch_id', operator: 'equals', values: [securityContext.branch_id] }] } },
  ] });

// ------------------------------------------------------------------ FeeTray: accrued and collected are different measures
cube('FeeBase', {
  public: false, ...fresh, access_policy: HIDDEN, sql: () => recordRows(['FEE_ACCRUAL', 'FEE_INVOICE'], `e.entity_type AS record_type, ${text('fee_policy_version')} AS fee_policy_version, ${text('business_month')} AS business_month, ${text('status')} AS status,
    ${whole('received_amount_agorot')} AS received_agorot, ${whole('taxable_agorot')} AS taxable_agorot, ${whole('fee_agorot')} AS fee_agorot, ${whole('invoice_total_agorot')} AS invoice_agorot`),
  dimensions: { ...recordDimensions(), record_type: d('record_type', 'string', 'סוג רשומה'), fee_policy_version: d('fee_policy_version', 'string', 'גרסת תעריף'), business_month: d('business_month', 'string', 'חודש עסקי'), status: d('status', 'string', 'מצב') },
  measures: { received: sum('received_agorot', 'התקבל'), taxable: sum('taxable_agorot', 'מעל הסף'), accrued_fee: sum('fee_agorot', 'עמלה שנצברה', "record_type = 'FEE_ACCRUAL'"),
    collected_fee: sum('invoice_agorot', 'עמלה שנגבתה', "record_type = 'FEE_INVOICE' AND status = 'PAID'"), open_invoices: count('חשבונות פתוחים', "record_type = 'FEE_INVOICE' AND status <> 'PAID'"),
    open_invoice_total: sum('invoice_agorot', 'יתרת חשבונות פתוחים', "record_type = 'FEE_INVOICE' AND status <> 'PAID'") },
});
view('FeeTray', { public: true, title: 'מגש עמלות קבלה', description: 'צבירה וחשבון הם רשומות נפרדות. צבירה אינה כסף שנגבה', cubes: [{ join_path: FeeBase, includes: '*' }], access_policy: [
    { group: 'admin', row_level: { allow_all: true } },
    { group: 'branch', row_level: { filters: [{ member: 'branch_id', operator: 'equals', values: [securityContext.branch_id] }] } },
  ] });

// ------------------------------------------------------------------ ActivityLimitsTray: posted BIT_P2P transfers by Israel month, beside the limits in force
cube('ActivityLimitsBase', {
  public: false, ...fresh, access_policy: HIDDEN,
  sql: () => `SELECT CONCAT(u.customer_id, ':', u.business_month) AS usage_id, u.*, c.branch_id, p.limit_version, p.monthly_send_limit, p.annual_receive_limit FROM (
      SELECT x.customer_id, x.business_month, SUM(x.sent) AS sent_agorot, SUM(x.received) AS received_agorot FROM (
        SELECT sender_id AS customer_id, ${israel('posted_at', '%Y-%m')} AS business_month, principal_agorot AS sent, 0 AS received FROM ${L}.operation_current
          WHERE operation_type = 'TRANSFER' AND status = 'POSTED' AND pricing_profile = 'BIT_P2P'
        UNION ALL
        SELECT recipient_id, ${israel('posted_at', '%Y-%m')}, 0, principal_agorot FROM ${L}.operation_current
          WHERE operation_type = 'TRANSFER' AND status = 'POSTED' AND pricing_profile = 'BIT_P2P') x GROUP BY x.customer_id, x.business_month) u
    JOIN ${CUSTOMERS} c ON c.customer_id = u.customer_id
    CROSS JOIN (SELECT MAX(e.entity_id) AS limit_version, MAX(${whole('monthly_send_agorot')}) AS monthly_send_limit, MAX(${whole('annual_receive_agorot')}) AS annual_receive_limit
      FROM ${L}.entity_current e WHERE e.entity_type = 'ACTIVITY_LIMITS') p`,
  dimensions: {
    usage_id: key('usage_id', 'לקוח וחודש'), customer_id: d('customer_id', 'string', 'מזהה לקוח'), branch_id: d('branch_id', 'string', 'סניף'), business_month: d('business_month', 'string', 'חודש עסקי'),
    limit_version: d('limit_version', 'string', 'גרסת מגבלות'), monthly_send_limit: d('monthly_send_limit', 'number', 'מגבלת שליחה חודשית באגורות'), annual_receive_limit: d('annual_receive_limit', 'number', 'מגבלת קבלה שנתית באגורות'),
  },
  measures: { sent: sum('sent_agorot', 'נשלח'), received: sum('received_agorot', 'התקבל'), highest_monthly_use: { sql: () => '1.0 * sent_agorot / monthly_send_limit', type: 'max', title: 'ניצול חודשי מרבי', format: 'percent' } },
});
view('ActivityLimitsTray', { public: true, title: 'מגש ניצול מגבלות', description: 'שורה אחת ללקוח ולחודש עסקי', cubes: [{ join_path: ActivityLimitsBase, includes: '*' }], access_policy: [
    { group: 'admin', row_level: { allow_all: true } },
    { group: 'branch', row_level: { filters: [{ member: 'branch_id', operator: 'equals', values: [securityContext.branch_id] }] } },
  ] });

// ------------------------------------------------------------------ Freshness: when the lake last received an event
cube('FreshnessBase', {
  public: false, ...fresh, access_policy: HIDDEN, sql: () => `SELECT 'lake' AS scope, MAX(recorded_at) AS newest_recorded_at, MAX(occurred_at) AS newest_occurred_at
    FROM (SELECT recorded_at, occurred_at FROM ${L}.operation_events UNION ALL SELECT recorded_at, occurred_at FROM ${L}.entity_current) t`,
  dimensions: { scope: key('scope', 'היקף'), newest_recorded_at: d('newest_recorded_at', 'time', 'אירוע אחרון שנרשם'), newest_occurred_at: d('newest_occurred_at', 'time', 'זמן עסקי אחרון') },
});
view('Freshness', { public: true, title: 'זמן הנתונים', description: 'שורה אחת. אין בה נתוני לקוח', cubes: [{ join_path: FreshnessBase, includes: '*' }],
  access_policy: ['admin', 'branch', 'feature_service'].map((group) => ({ group, row_level: { allow_all: true } })) });
