-- Iceberg tables, Parquet files. Iceberg does not enforce keys by itself: every table is written in upsert mode
-- on its declared key, so a full replay leaves exactly the same rows. Amounts are whole agorot; times are UTC.

CREATE TABLE IF NOT EXISTS lake.bitpay.raw_messages (
 topic STRING NOT NULL, kafka_partition INT NOT NULL, kafka_offset BIGINT NOT NULL,
 msg_key STRING, payload STRING, broker_ts TIMESTAMP(6),
 PRIMARY KEY (topic, kafka_partition, kafka_offset) NOT ENFORCED
) WITH ('format-version'='2', 'write.upsert.enabled'='true', 'write.format.default'='parquet');

CREATE TABLE IF NOT EXISTS lake.bitpay.rejected_records (
 topic STRING NOT NULL, kafka_partition INT NOT NULL, kafka_offset BIGINT NOT NULL,
 event_id STRING, reason STRING, payload STRING,
 PRIMARY KEY (topic, kafka_partition, kafka_offset) NOT ENFORCED
) WITH ('format-version'='2', 'write.upsert.enabled'='true', 'write.format.default'='parquet');

-- every accepted version of every operation
CREATE TABLE IF NOT EXISTS lake.bitpay.operation_events (
 event_id STRING NOT NULL, event_type STRING, event_category STRING, operation_id STRING, operation_type STRING, operation_version INT,
 pricing_profile STRING, status STRING, principal_agorot BIGINT, held_agorot BIGINT, sender_id STRING, recipient_id STRING,
 ledger_transaction_id STRING, correlation_id STRING, occurred_at TIMESTAMP(6), recorded_at TIMESTAMP(6), is_late BOOLEAN,
 PRIMARY KEY (event_id) NOT ENFORCED
) WITH ('format-version'='2', 'write.upsert.enabled'='true', 'write.format.default'='parquet');

-- one row per operation: its newest version, whatever the arrival order
CREATE TABLE IF NOT EXISTS lake.bitpay.operation_current (
 operation_id STRING NOT NULL, operation_type STRING, operation_version INT, pricing_profile STRING, status STRING, status_reason STRING,
 principal_agorot BIGINT, interest_agorot BIGINT, held_agorot BIGINT, sender_id STRING, recipient_id STRING, ledger_transaction_id STRING,
 correlation_id STRING, created_at TIMESTAMP(6), posted_at TIMESTAMP(6), occurred_at TIMESTAMP(6), recorded_at TIMESTAMP(6),
 PRIMARY KEY (operation_id) NOT ENFORCED
) WITH ('format-version'='2', 'write.upsert.enabled'='true', 'write.format.default'='parquet');

-- one row per ledger line; the two lines of a transfer are not two transfers
CREATE TABLE IF NOT EXISTS lake.bitpay.ledger_entries (
 ledger_transaction_id STRING NOT NULL, line_no INT NOT NULL, operation_id STRING, operation_type STRING, pricing_profile STRING,
 account_id STRING, entry_kind STRING, amount_agorot BIGINT, posted_at TIMESTAMP(6),
 PRIMARY KEY (ledger_transaction_id, line_no) NOT ENFORCED
) WITH ('format-version'='2', 'write.upsert.enabled'='true', 'write.format.default'='parquet');

-- one row per business record (offer, assessment, accrual, interaction...) at its newest version
CREATE TABLE IF NOT EXISTS lake.bitpay.entity_current (
 entity_type STRING NOT NULL, entity_id STRING NOT NULL, entity_version INT, customer_id STRING, content STRING,
 correlation_id STRING, occurred_at TIMESTAMP(6), recorded_at TIMESTAMP(6),
 PRIMARY KEY (entity_type, entity_id) NOT ENFORCED
) WITH ('format-version'='2', 'write.upsert.enabled'='true', 'write.format.default'='parquet');
