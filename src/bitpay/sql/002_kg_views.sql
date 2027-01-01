-- The only surface the virtual knowledge graph may read. No passwords, card tokens or free-text statements.
CREATE SCHEMA kg;
CREATE VIEW kg.customer AS
  SELECT c.customer_id, c.branch_id, c.marketing_consent, c.do_not_contact, c.follow_up_permission, w.wallet_id FROM customers c JOIN wallets w USING (customer_id);
CREATE VIEW kg.representative AS SELECT representative_id, representative_name, branch_id, is_retention FROM representatives WHERE active;
CREATE VIEW kg.transfer AS
  SELECT o.operation_id, o.customer_id AS sender_id, o.counterparty_customer_id AS recipient_id, o.amount_agorot, o.status, o.created_at, o.expires_at
  FROM operations o WHERE o.operation_type = 'TRANSFER' AND o.pricing_profile = 'BIT_P2P';
CREATE VIEW kg.hold AS SELECT hold_id, operation_id, wallet_id, held_amount_agorot, status, expires_at FROM wallet_holds;
CREATE VIEW kg.product AS
  SELECT product_id, product_name, offerable, (valid_from::timestamp AT TIME ZONE 'Asia/Jerusalem') AS valid_start, ((valid_to + 1)::timestamp AT TIME ZONE 'Asia/Jerusalem') AS valid_end
  FROM products WHERE active;
CREATE VIEW kg.plan AS
  SELECT plan_id, pricing_mode, covered_product_id, monthly_fee_agorot, included_quantity, (valid_from::timestamp AT TIME ZONE 'Asia/Jerusalem') AS valid_start,
         ((valid_to + 1)::timestamp AT TIME ZONE 'Asia/Jerusalem') AS valid_end
  FROM pricing_plans WHERE active;
CREATE VIEW kg.subscription AS SELECT assignment_id, customer_id, product_id, plan_id, effective_from, effective_to FROM customer_products;
CREATE VIEW kg.offer AS
  SELECT offer_id || '/' || offer_version AS offer_key, offer_id, offer_version, customer_id, product_id, proposed_plan_id, status, decline_reason, created_at FROM offers;
CREATE VIEW kg.decision AS
  SELECT approval_id, subject_id || '/' || subject_version AS offer_key, actor_user_id, approval_kind, decision, reason, decided_at FROM approvals WHERE subject_type = 'OFFER';
CREATE VIEW kg.interaction AS SELECT interaction_id, customer_id, representative_id, purpose, outcome, summary, occurred_at FROM customer_interactions;
CREATE VIEW kg.follow_up AS SELECT follow_up_id, customer_id, assigned_rep_id, purpose, status, due_at FROM follow_up_tasks;
CREATE VIEW kg.deposit AS SELECT deposit_position_id, customer_id, deposit_product_id, principal_agorot, status, matures_at FROM deposit_positions;
CREATE VIEW kg.liquidity AS
  SELECT DISTINCT ON (customer_id) customer_id, customer_id || '/' || preference_version AS preference_key, minimum_liquid_balance_agorot, allow_locked_deposit, max_lock_days,
         known_upcoming_obligation_agorot
  FROM liquidity_preferences ORDER BY customer_id, preference_version DESC;
CREATE VIEW kg.marketing_blocker AS
  SELECT service_case_id AS record_id, customer_id, 'OPEN_SERVICE_CASE' AS kind FROM service_cases WHERE resolved_at IS NULL AND requires_resolution_before_marketing
  UNION ALL SELECT 'CONSENT-' || customer_id, customer_id, 'NO_MARKETING_CONSENT' FROM customers WHERE NOT marketing_consent
  UNION ALL SELECT 'CONTACT-' || customer_id, customer_id, 'DO_NOT_CONTACT' FROM customers WHERE do_not_contact;

-- The container setup creates this read-only role; a local test server does not have it.
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ontop_ro') THEN
    GRANT USAGE ON SCHEMA kg TO ontop_ro;
    GRANT SELECT ON ALL TABLES IN SCHEMA kg TO ontop_ro;
  END IF;
END $$;
