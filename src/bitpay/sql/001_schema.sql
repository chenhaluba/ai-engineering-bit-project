-- Operational source of truth. Amounts are whole agorot (bigint); times are timestamptz stored in UTC.

CREATE TABLE exercise_clock (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  instant timestamptz NOT NULL
);

-- ------------------------------------------------------------------ people and permissions
CREATE TABLE branches (branch_id text PRIMARY KEY, branch_name text NOT NULL, manager_id text NOT NULL);

CREATE TABLE representatives (
  representative_id text PRIMARY KEY, representative_name text NOT NULL,
  branch_id text NOT NULL REFERENCES branches, active boolean NOT NULL,
  is_retention boolean NOT NULL DEFAULT false, routing_priority int
);

CREATE TABLE customers (
  customer_id text PRIMARY KEY, customer_name text NOT NULL, branch_id text NOT NULL REFERENCES branches,
  assigned_representative_id text NOT NULL REFERENCES representatives, account_status text NOT NULL,
  marketing_consent boolean NOT NULL, marketing_consent_recorded_at timestamptz NOT NULL,
  do_not_contact boolean NOT NULL DEFAULT false, follow_up_permission text NOT NULL DEFAULT 'UNKNOWN'
    CHECK (follow_up_permission IN ('ALLOWED', 'DENIED', 'UNKNOWN')),
  commitment_preference text, declared_preference_text text, row_version int NOT NULL DEFAULT 1
);

CREATE TABLE app_users (
  user_id text PRIMARY KEY, role text NOT NULL CHECK (role IN ('CUSTOMER', 'REP', 'FRAUD_REVIEWER', 'ADMIN')),
  customer_id text REFERENCES customers, representative_id text REFERENCES representatives,
  branch_id text REFERENCES branches, password_salt text, password_hash text,
  active boolean NOT NULL DEFAULT true,
  CHECK ((role = 'CUSTOMER') = (customer_id IS NOT NULL)), CHECK ((role = 'REP') = (representative_id IS NOT NULL))
);

CREATE TABLE liquidity_preferences (
  customer_id text NOT NULL REFERENCES customers, preference_version int NOT NULL, recorded_at timestamptz NOT NULL,
  minimum_liquid_balance_agorot bigint CHECK (minimum_liquid_balance_agorot >= 0), allow_locked_deposit boolean,
  max_lock_days int CHECK (max_lock_days >= 0), known_upcoming_obligation_agorot bigint
    CHECK (known_upcoming_obligation_agorot >= 0),
  known_obligation_due_at timestamptz, obligation_operation_id text, statement text,
  PRIMARY KEY (customer_id, preference_version)
);

CREATE TABLE device_contact_snapshots (
  snapshot_id text PRIMARY KEY, customer_id text NOT NULL REFERENCES customers,
  phone_contacts_count int CHECK (phone_contacts_count >= 0),
  status text NOT NULL CHECK (status IN ('OBSERVED', 'PERMISSION_DENIED', 'UNAVAILABLE')), source text NOT NULL,
  observed_at timestamptz NOT NULL, available_at timestamptz NOT NULL,
  CHECK ((status = 'OBSERVED') = (phone_contacts_count IS NOT NULL)), CHECK (observed_at <= available_at)
);

-- ------------------------------------------------------------------ wallet and ledger
CREATE TABLE wallets (
  wallet_id text PRIMARY KEY, customer_id text NOT NULL UNIQUE REFERENCES customers, opened_at timestamptz NOT NULL
);

CREATE TABLE accounts (
  account_id text PRIMARY KEY, account_kind text NOT NULL CHECK (account_kind IN ('WALLET', 'DEPOSIT', 'SYSTEM')),
  customer_id text REFERENCES customers, CHECK ((account_kind = 'SYSTEM') = (customer_id IS NULL))
);

CREATE TABLE operations (
  operation_id text PRIMARY KEY,
  operation_type text NOT NULL CHECK (operation_type IN ('WALLET_OPENING', 'TRANSFER', 'WITHDRAWAL', 'CARD_FUNDING',
    'DEPOSIT_OPEN', 'DEPOSIT_REDEMPTION', 'FEE_COLLECTION', 'SERVICE_CHARGE')),
  pricing_profile text NOT NULL CHECK (pricing_profile IN ('LEGACY_SERVICE_LAB', 'BIT_P2P')),
  customer_id text NOT NULL REFERENCES customers, counterparty_customer_id text REFERENCES customers,
  amount_agorot bigint NOT NULL CHECK (amount_agorot > 0), currency text NOT NULL DEFAULT 'ILS' CHECK (currency = 'ILS'),
  status text NOT NULL CHECK (status IN ('AWAITING_CONFIRMATION', 'PENDING_RECIPIENT', 'REVIEW_REQUIRED',
    'PENDING_GATEWAY', 'GATEWAY_CONFIRMED', 'RECONCILIATION_REQUIRED', 'POSTED', 'REJECTED', 'CANCELLED', 'EXPIRED',
    'BLOCKED', 'DECLINED')),
  status_reason text, operation_version int NOT NULL DEFAULT 1, row_version int NOT NULL DEFAULT 1,
  created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL, expires_at timestamptz, posted_at timestamptz,
  ledger_transaction_id text, correlation_id text NOT NULL, idempotency_key text NOT NULL UNIQUE,
  request_fingerprint text NOT NULL,
  CHECK (counterparty_customer_id IS DISTINCT FROM customer_id),
  CHECK ((status = 'POSTED') = (posted_at IS NOT NULL)), CHECK ((status = 'POSTED') = (ledger_transaction_id IS NOT NULL)),
  CHECK (operation_type <> 'TRANSFER' OR counterparty_customer_id IS NOT NULL)
);
CREATE INDEX operations_by_customer ON operations (customer_id, operation_type, status);
CREATE INDEX operations_by_counterparty ON operations (counterparty_customer_id, operation_type, status);

CREATE TABLE ledger_transactions (
  ledger_transaction_id text PRIMARY KEY, operation_id text NOT NULL UNIQUE REFERENCES operations,
  occurred_at timestamptz NOT NULL, recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
ALTER TABLE operations ADD FOREIGN KEY (ledger_transaction_id) REFERENCES ledger_transactions DEFERRABLE INITIALLY DEFERRED;

CREATE TABLE ledger_entries (
  ledger_transaction_id text NOT NULL REFERENCES ledger_transactions, line_no int NOT NULL,
  account_id text NOT NULL REFERENCES accounts, entry_kind text NOT NULL, amount_agorot bigint NOT NULL CHECK (amount_agorot <> 0),
  currency text NOT NULL DEFAULT 'ILS', PRIMARY KEY (ledger_transaction_id, line_no)
);
CREATE INDEX ledger_entries_by_account ON ledger_entries (account_id) INCLUDE (amount_agorot);

CREATE FUNCTION refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION '% is append-only', TG_TABLE_NAME; END $$;
CREATE TRIGGER ledger_transactions_immutable BEFORE UPDATE OR DELETE ON ledger_transactions FOR EACH ROW EXECUTE FUNCTION refuse_change();
CREATE TRIGGER ledger_entries_immutable BEFORE UPDATE OR DELETE ON ledger_entries FOR EACH ROW EXECUTE FUNCTION refuse_change();

-- Checked at commit: both sides of a transaction exist and sum to zero in every currency.
CREATE FUNCTION require_balanced() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF (SELECT count(*) < 2 FROM ledger_entries WHERE ledger_transaction_id = NEW.ledger_transaction_id)
     OR EXISTS (SELECT 1 FROM ledger_entries WHERE ledger_transaction_id = NEW.ledger_transaction_id
                GROUP BY currency HAVING sum(amount_agorot) <> 0) THEN
    RAISE EXCEPTION 'ledger transaction % is not balanced', NEW.ledger_transaction_id;
  END IF;
  RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER ledger_transaction_balanced AFTER INSERT ON ledger_transactions
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION require_balanced();
CREATE CONSTRAINT TRIGGER ledger_entry_balanced AFTER INSERT ON ledger_entries
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION require_balanced();

CREATE TABLE wallet_holds (
  hold_id text PRIMARY KEY, operation_id text NOT NULL UNIQUE REFERENCES operations, wallet_id text NOT NULL REFERENCES wallets,
  held_amount_agorot bigint NOT NULL CHECK (held_amount_agorot > 0),
  status text NOT NULL CHECK (status IN ('ACTIVE', 'CONSUMED', 'RELEASED')), held_at timestamptz NOT NULL,
  expires_at timestamptz NOT NULL, closed_at timestamptz, release_reason text,
  CHECK ((status = 'ACTIVE') = (closed_at IS NULL))
);
CREATE INDEX wallet_holds_active ON wallet_holds (wallet_id) WHERE status = 'ACTIVE';

-- ------------------------------------------------------------------ operation details
CREATE TABLE payment_requests (
  payment_request_id text PRIMARY KEY, requester_customer_id text NOT NULL REFERENCES customers,
  payer_customer_id text NOT NULL REFERENCES customers, amount_agorot bigint NOT NULL CHECK (amount_agorot > 0),
  note text, status text NOT NULL CHECK (status IN ('PENDING_PAYER', 'AWAITING_TRANSFER', 'PAID', 'REJECTED', 'EXPIRED', 'NOT_COMPLETED')),
  transfer_operation_id text UNIQUE REFERENCES operations, created_at timestamptz NOT NULL, expires_at timestamptz NOT NULL,
  row_version int NOT NULL DEFAULT 1, correlation_id text NOT NULL, idempotency_key text NOT NULL UNIQUE,
  CHECK (requester_customer_id <> payer_customer_id)
);

CREATE TABLE transfer_details (
  operation_id text PRIMARY KEY REFERENCES operations, sender_fee_agorot bigint NOT NULL DEFAULT 0 CHECK (sender_fee_agorot = 0),
  payment_request_id text REFERENCES payment_requests, fee_quote_version int NOT NULL DEFAULT 0, fee_policy_version text,
  activity_limit_version text, quoted_at timestamptz, quote_business_year int, quote_received_before_agorot bigint,
  quote_taxable_agorot bigint, quote_fee_agorot bigint, recipient_approved_fee_quote_version int,
  historical_fee_agorot bigint, historical_service_purchase_id text
);

CREATE TABLE cards (
  card_id text PRIMARY KEY, customer_id text NOT NULL REFERENCES customers, card_token text NOT NULL, status text NOT NULL,
  credit_limit_agorot bigint NOT NULL CHECK (credit_limit_agorot >= 0), used_credit_agorot bigint NOT NULL CHECK (used_credit_agorot >= 0),
  held_credit_agorot bigint NOT NULL CHECK (held_credit_agorot >= 0), row_version int NOT NULL DEFAULT 1,
  CHECK (used_credit_agorot + held_credit_agorot <= credit_limit_agorot)
);

-- One row per external charge (funding, or monthly fee by card). Credit stays held until the outcome is known.
CREATE TABLE card_charges (
  operation_id text PRIMARY KEY REFERENCES operations, card_id text NOT NULL REFERENCES cards,
  credit_state text NOT NULL DEFAULT 'NONE' CHECK (credit_state IN ('NONE', 'HELD', 'USED', 'RELEASED')),
  gateway_idempotency_key text NOT NULL UNIQUE, gateway_reference text, gateway_status text, gateway_confirmed_at timestamptz,
  decline_reason text
);

-- The simulated external gateway keeps its own record, committed separately from our transaction.
CREATE TABLE simulated_gateway_charges (
  gateway_idempotency_key text PRIMARY KEY, card_token text NOT NULL, amount_agorot bigint NOT NULL,
  outcome text NOT NULL CHECK (outcome IN ('CONFIRMED', 'DECLINED')), gateway_reference text NOT NULL, charged_at timestamptz NOT NULL
);

CREATE TABLE deposit_products (
  deposit_product_id text NOT NULL, product_version text NOT NULL, product_name text NOT NULL, term_days int NOT NULL,
  annual_rate_bps int NOT NULL, min_principal_agorot bigint NOT NULL, max_principal_agorot bigint NOT NULL,
  valid_from date NOT NULL, valid_to date NOT NULL, active boolean NOT NULL, PRIMARY KEY (deposit_product_id, product_version)
);

CREATE TABLE deposit_positions (
  deposit_position_id text PRIMARY KEY, customer_id text NOT NULL REFERENCES customers, deposit_product_id text NOT NULL,
  product_version text NOT NULL, principal_agorot bigint NOT NULL CHECK (principal_agorot > 0), annual_rate_bps int NOT NULL,
  term_days int NOT NULL, maturity_interest_agorot bigint NOT NULL CHECK (maturity_interest_agorot >= 0),
  opened_at timestamptz NOT NULL, matures_at timestamptz NOT NULL, status text NOT NULL CHECK (status IN ('OPEN', 'MATURED')),
  closed_at timestamptz, source_offer_id text NOT NULL, source_offer_version int NOT NULL,
  opening_operation_id text NOT NULL UNIQUE REFERENCES operations, maturity_operation_id text UNIQUE REFERENCES operations,
  row_version int NOT NULL DEFAULT 1, FOREIGN KEY (deposit_product_id, product_version) REFERENCES deposit_products,
  CHECK ((status = 'MATURED') = (maturity_operation_id IS NOT NULL))
);

-- ------------------------------------------------------------------ consent and risk
CREATE TABLE approvals (
  approval_id text PRIMARY KEY, subject_type text NOT NULL CHECK (subject_type IN ('OPERATION', 'OFFER', 'PAYMENT_REQUEST', 'FEE_AUTHORIZATION')),
  subject_id text NOT NULL, subject_version int NOT NULL, approval_kind text NOT NULL CHECK (approval_kind IN
    ('SENDER', 'RECIPIENT', 'OWNER', 'PAYER', 'REPRESENTATIVE', 'CUSTOMER', 'FRAUD_REVIEWER')),
  actor_user_id text NOT NULL, decision text NOT NULL CHECK (decision IN ('APPROVED', 'REJECTED')), reason text,
  shown_terms jsonb NOT NULL, decided_at timestamptz NOT NULL, correlation_id text NOT NULL
);
CREATE INDEX approvals_by_subject ON approvals (subject_type, subject_id);
CREATE TRIGGER approvals_immutable BEFORE UPDATE OR DELETE ON approvals FOR EACH ROW EXECUTE FUNCTION refuse_change();

CREATE TABLE fraud_risk_assessments (
  assessment_id text PRIMARY KEY, operation_id text NOT NULL REFERENCES operations, operation_type text NOT NULL,
  operation_version int NOT NULL, assessment_phase text NOT NULL CHECK (assessment_phase IN ('INITIATION', 'PRE_COMMIT')),
  evaluated_at timestamptz NOT NULL, feature_cutoff_at timestamptz NOT NULL, feature_snapshot jsonb, feature_source_watermark timestamptz,
  feature_schema_version text, model_version text, model_score double precision, policy_version text NOT NULL,
  decision text NOT NULL CHECK (decision IN ('ALLOW', 'REVIEW', 'BLOCK')), reason_codes jsonb NOT NULL, correlation_id text NOT NULL,
  CHECK (operation_type = 'TRANSFER' OR (model_score IS NULL AND model_version IS NULL))
);

CREATE TABLE fraud_reviews (
  review_id text PRIMARY KEY, operation_id text NOT NULL REFERENCES operations, operation_type text NOT NULL, operation_version int NOT NULL,
  assessment_id text NOT NULL UNIQUE REFERENCES fraud_risk_assessments, review_status text NOT NULL
    CHECK (review_status IN ('OPEN', 'RESOLVED', 'CLOSED_UNRESOLVED')),
  created_at timestamptz NOT NULL, resolved_at timestamptz, reviewer_user_id text, reviewer_decision text
    CHECK (reviewer_decision IN ('ALLOW', 'BLOCK')), reason text, row_version int NOT NULL DEFAULT 1, correlation_id text NOT NULL
);
CREATE UNIQUE INDEX one_open_review ON fraud_reviews (operation_id) WHERE review_status = 'OPEN';

-- ------------------------------------------------------------------ fee policy, limits, counters, invoices
CREATE TABLE fee_policies (
  fee_policy_version text PRIMARY KEY, effective_from timestamptz NOT NULL, effective_to timestamptz,
  free_threshold_agorot bigint NOT NULL, recipient_fee_rate numeric(8, 6) NOT NULL, collection_day int NOT NULL,
  collection_local_time time NOT NULL, verification_status text NOT NULL, source_url text NOT NULL
);

CREATE TABLE activity_limits (
  activity_limit_version text PRIMARY KEY, effective_from timestamptz NOT NULL, effective_to timestamptz,
  daily_send_agorot bigint NOT NULL, monthly_send_agorot bigint NOT NULL, first_window_hours int NOT NULL,
  first_window_agorot bigint NOT NULL, annual_receive_agorot bigint NOT NULL, max_total_funds_agorot bigint NOT NULL
);

-- window_kind SEND_DAY / SEND_MONTH / RECEIVE_YEAR, keyed by the Israel calendar. BIT_P2P transfers only.
CREATE TABLE activity_counters (
  customer_id text NOT NULL REFERENCES customers, window_kind text NOT NULL CHECK (window_kind IN ('SEND_DAY', 'SEND_MONTH', 'RECEIVE_YEAR')),
  window_key text NOT NULL, posted_agorot bigint NOT NULL CHECK (posted_agorot >= 0), row_version int NOT NULL DEFAULT 1,
  PRIMARY KEY (customer_id, window_kind, window_key)
);

CREATE TABLE fee_invoices (
  fee_invoice_id text PRIMARY KEY, customer_id text NOT NULL REFERENCES customers, business_month text NOT NULL, due_at timestamptz NOT NULL,
  invoice_total_agorot bigint NOT NULL CHECK (invoice_total_agorot > 0), status text NOT NULL
    CHECK (status IN ('OUTSTANDING', 'PAID', 'RECONCILIATION_REQUIRED')),
  collection_method text, collection_operation_id text REFERENCES operations, attempt_count int NOT NULL DEFAULT 0, failure_reason text,
  paid_at timestamptz, row_version int NOT NULL DEFAULT 1, UNIQUE (customer_id, business_month)
);

CREATE TABLE fee_accruals (
  fee_accrual_id text PRIMARY KEY, recipient_customer_id text NOT NULL REFERENCES customers,
  source_operation_id text NOT NULL UNIQUE REFERENCES operations, fee_policy_version text NOT NULL REFERENCES fee_policies,
  business_year int NOT NULL, business_month text NOT NULL, received_amount_agorot bigint NOT NULL, received_before_agorot bigint NOT NULL,
  taxable_agorot bigint NOT NULL, applied_rate numeric(8, 6) NOT NULL, fee_agorot bigint NOT NULL CHECK (fee_agorot >= 0),
  accrued_at timestamptz NOT NULL, status text NOT NULL CHECK (status IN ('NO_FEE', 'ACCRUED', 'INVOICED', 'COLLECTED')),
  fee_invoice_id text REFERENCES fee_invoices, CHECK ((status = 'NO_FEE') = (fee_agorot = 0))
);

CREATE TABLE fee_collection_authorizations (
  customer_id text PRIMARY KEY REFERENCES customers, collection_method text NOT NULL CHECK (collection_method IN ('CARD', 'BALANCE')),
  card_id text REFERENCES cards, approval_id text NOT NULL REFERENCES approvals, authorized_at timestamptz NOT NULL,
  CHECK ((collection_method = 'CARD') = (card_id IS NOT NULL))
);

-- ------------------------------------------------------------------ products, usage, offers, relationship
CREATE TABLE products (
  product_id text PRIMARY KEY, product_name text NOT NULL, unit_price_agorot bigint NOT NULL, catalog_version text NOT NULL,
  terms_version text NOT NULL, valid_from date NOT NULL, valid_to date NOT NULL, active boolean NOT NULL, offerable boolean NOT NULL
);

CREATE TABLE pricing_plans (
  plan_id text PRIMARY KEY, plan_name text NOT NULL, pricing_mode text NOT NULL, covered_product_id text REFERENCES products,
  monthly_fee_agorot bigint NOT NULL, included_quantity int NOT NULL, overage_unit_price_agorot bigint, catalog_version text NOT NULL,
  terms_version text NOT NULL, valid_from date NOT NULL, valid_to date NOT NULL, active boolean NOT NULL
);

CREATE TABLE customer_products (
  assignment_id text PRIMARY KEY, customer_id text NOT NULL REFERENCES customers, product_id text NOT NULL REFERENCES products,
  plan_id text NOT NULL REFERENCES pricing_plans, effective_from timestamptz NOT NULL, effective_to timestamptz,
  source_offer_id text, source_offer_version int, row_version int NOT NULL DEFAULT 1,
  CHECK (effective_to > effective_from)
);
CREATE UNIQUE INDEX one_open_assignment ON customer_products (customer_id, product_id) WHERE effective_to IS NULL;

-- Plan windows are half-open and may not overlap. The customer row is locked so two writers cannot both pass.
CREATE FUNCTION refuse_overlapping_plans() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM 1 FROM customers WHERE customer_id = NEW.customer_id FOR UPDATE;
  IF EXISTS (SELECT 1 FROM customer_products p WHERE p.customer_id = NEW.customer_id AND p.product_id = NEW.product_id
             AND p.assignment_id <> NEW.assignment_id
             AND tstzrange(p.effective_from, p.effective_to, '[)') && tstzrange(NEW.effective_from, NEW.effective_to, '[)')) THEN
    RAISE EXCEPTION 'overlapping plans for % %', NEW.customer_id, NEW.product_id;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER plans_do_not_overlap BEFORE INSERT OR UPDATE ON customer_products FOR EACH ROW EXECUTE FUNCTION refuse_overlapping_plans();

CREATE TABLE service_usage (
  purchase_id text PRIMARY KEY, customer_id text NOT NULL REFERENCES customers, product_id text NOT NULL REFERENCES products,
  plan_id text NOT NULL REFERENCES pricing_plans, pricing_profile text NOT NULL, purchased_at timestamptz NOT NULL,
  billing_period text NOT NULL, quantity int NOT NULL CHECK (quantity > 0), charged_agorot bigint, operation_id text REFERENCES operations
);
CREATE INDEX service_usage_by_customer ON service_usage (customer_id, product_id, billing_period);

-- Supplied monthly summaries: a report for comparison, never a charge instruction.
CREATE TABLE billing_history_report (
  billing_id text PRIMARY KEY, customer_id text NOT NULL, product_id text NOT NULL, billing_period text NOT NULL,
  quantity int NOT NULL, total_charge_agorot bigint NOT NULL
);

CREATE TABLE service_bills (
  service_bill_id text PRIMARY KEY, customer_id text NOT NULL REFERENCES customers, product_id text NOT NULL REFERENCES products,
  plan_id text NOT NULL REFERENCES pricing_plans, billing_period text NOT NULL, quantity int NOT NULL, total_agorot bigint NOT NULL,
  status text NOT NULL CHECK (status IN ('OUTSTANDING', 'PAID')), operation_id text REFERENCES operations,
  UNIQUE (customer_id, product_id, billing_period)
);

CREATE TABLE service_cases (
  service_case_id text PRIMARY KEY, customer_id text NOT NULL REFERENCES customers, assigned_representative_id text NOT NULL,
  case_type text NOT NULL, status text NOT NULL, subject text NOT NULL, opened_at timestamptz NOT NULL, resolved_at timestamptz,
  requires_resolution_before_marketing boolean NOT NULL, resolution_summary text, row_version int NOT NULL DEFAULT 1
);

CREATE TABLE offers (
  offer_id text NOT NULL, offer_version int NOT NULL, offer_kind text NOT NULL CHECK (offer_kind IN ('SERVICE_PLAN', 'DEPOSIT')),
  customer_id text NOT NULL REFERENCES customers, product_id text NOT NULL, current_plan_id text, proposed_plan_id text,
  expected_assignment_id text, expected_assignment_version int, principal_agorot bigint, terms_version text NOT NULL,
  trigger_rule text NOT NULL, source_document_ids jsonb NOT NULL, evidence_ids jsonb NOT NULL, assumptions jsonb NOT NULL,
  calculation jsonb NOT NULL, effective_at timestamptz, status text NOT NULL CHECK (status IN ('PENDING_REP_APPROVAL', 'REP_APPROVED',
    'REP_REJECTED', 'CUSTOMER_ACCEPTED', 'CUSTOMER_DECLINED', 'NO_RESPONSE', 'SUPERSEDED')),
  decline_reason text, prepared_by text NOT NULL, approved_by_rep_id text, customer_initiated boolean NOT NULL, new_reason text,
  created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL, expires_at timestamptz NOT NULL, row_version int NOT NULL DEFAULT 1,
  correlation_id text NOT NULL, idempotency_key text NOT NULL UNIQUE, PRIMARY KEY (offer_id, offer_version)
);

CREATE TABLE plan_change_orders (
  change_order_id text PRIMARY KEY, customer_id text NOT NULL REFERENCES customers, product_id text NOT NULL REFERENCES products,
  old_assignment_id text NOT NULL REFERENCES customer_products, expected_assignment_version int NOT NULL,
  new_assignment_id text NOT NULL UNIQUE, new_plan_id text NOT NULL REFERENCES pricing_plans, offer_id text NOT NULL, offer_version int NOT NULL,
  customer_approval_id text NOT NULL REFERENCES approvals, actor_rep_id text NOT NULL, effective_at timestamptz NOT NULL,
  status text NOT NULL CHECK (status IN ('SCHEDULED', 'APPLIED', 'FAILED')), applied_at timestamptz, UNIQUE (offer_id, offer_version)
);
CREATE UNIQUE INDEX one_scheduled_change ON plan_change_orders (old_assignment_id) WHERE status = 'SCHEDULED';

CREATE TABLE retention_cases (
  retention_case_id text PRIMARY KEY, customer_id text NOT NULL REFERENCES customers, branch_id text NOT NULL,
  assigned_retention_rep_id text NOT NULL REFERENCES representatives, offer_id text NOT NULL, offer_version int NOT NULL, decline_reason text,
  case_status text NOT NULL CHECK (case_status IN ('OPEN', 'WAITING_CONTACT_PERMISSION', 'CONTACT_BLOCKED', 'CLOSED')),
  created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL, row_version int NOT NULL DEFAULT 1, UNIQUE (offer_id, offer_version)
);

CREATE TABLE customer_interactions (
  interaction_id text PRIMARY KEY, customer_id text NOT NULL REFERENCES customers, representative_id text NOT NULL REFERENCES representatives,
  related_offer_id text, purpose text NOT NULL CHECK (purpose IN ('SERVICE', 'RETENTION', 'PRODUCT_OFFER')),
  channel text NOT NULL CHECK (channel IN ('SIMULATED_APP', 'PHONE_SIMULATION')), occurred_at timestamptz NOT NULL,
  outcome text NOT NULL, summary text NOT NULL, idempotency_key text NOT NULL UNIQUE
);

CREATE TABLE follow_up_tasks (
  follow_up_id text PRIMARY KEY, customer_id text NOT NULL REFERENCES customers, assigned_rep_id text NOT NULL REFERENCES representatives,
  source_interaction_id text REFERENCES customer_interactions, source_offer_id text, purpose text NOT NULL, due_at timestamptz,
  status text NOT NULL CHECK (status IN ('OPEN', 'WAITING_CONTACT_PERMISSION', 'DONE', 'CANCELLED')), outcome text,
  completed_at timestamptz, row_version int NOT NULL DEFAULT 1
);

-- ------------------------------------------------------------------ infrastructure
CREATE TABLE conversation_memory (
  user_id text PRIMARY KEY REFERENCES app_users, last_operation_id text, last_transfer_id text, last_offer_id text,
  recent_turns jsonb NOT NULL DEFAULT '[]', updated_at timestamptz NOT NULL
);

CREATE TABLE audit_log (
  audit_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, occurred_at timestamptz NOT NULL,
  recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(), actor_user_id text NOT NULL, actor_role text NOT NULL, action text NOT NULL,
  subject_type text NOT NULL, subject_id text NOT NULL, details jsonb NOT NULL, correlation_id text NOT NULL
);
CREATE INDEX audit_by_subject ON audit_log (subject_id);
CREATE TRIGGER audit_immutable BEFORE UPDATE OR DELETE ON audit_log FOR EACH ROW EXECUTE FUNCTION refuse_change();

CREATE TABLE outbox (
  outbox_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, event_id text NOT NULL UNIQUE,
  topic text NOT NULL CHECK (topic IN ('payment-operations', 'business-entities')), message_key text NOT NULL, event jsonb NOT NULL,
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(), published_at timestamptz, publish_count int NOT NULL DEFAULT 0
);
CREATE INDEX outbox_pending ON outbox (outbox_id) WHERE published_at IS NULL;
