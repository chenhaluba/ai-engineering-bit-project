-- One streaming job (statement set): Kafka -> validate -> remove duplicates -> Iceberg.
-- Flink derives facts only. Business definitions live in the Cube model.
-- Order independence: the current row is MAX over a zero-padded version, so a late old version cannot win.
-- The same rules are written in Python in src/bitpay/lake/projection.py, which the tests without Docker use.

CREATE TEMPORARY TABLE k_messages (
 payload STRING,
 msg_key STRING,
 topic STRING METADATA VIRTUAL,
 kafka_partition INT METADATA FROM 'partition' VIRTUAL,
 kafka_offset BIGINT METADATA FROM 'offset' VIRTUAL,
 broker_ts TIMESTAMP_LTZ(3) METADATA FROM 'timestamp' VIRTUAL,
 -- A broken message has no time. An old constant keeps the job running until validation rejects it, and does not move the watermark.
 occurred AS COALESCE(TO_TIMESTAMP(REPLACE(REPLACE(JSON_VALUE(payload, '$.occurred_at'), 'T', ' '), 'Z', '')), CAST(TIMESTAMP '1970-01-01 00:00:00' AS TIMESTAMP(3))),
 pt AS PROCTIME(),
 WATERMARK FOR occurred AS occurred - INTERVAL '10' MINUTE
) WITH ('connector'='kafka', 'topic'='payment-operations;business-entities',
 'properties.bootstrap.servers'='kafka:9092', 'properties.group.id'='bitpay-lake',
 'scan.startup.mode'='earliest-offset',
 'key.format'='raw', 'key.fields'='msg_key', 'value.format'='raw', 'value.fields-include'='EXCEPT_KEY');

CREATE TEMPORARY TABLE k_rejected (
 topic STRING, kafka_partition INT, kafka_offset BIGINT, event_id STRING, reason STRING, payload STRING
) WITH ('connector'='kafka', 'topic'='rejected-events',
 'properties.bootstrap.servers'='kafka:9092', 'format'='json', 'sink.delivery-guarantee'='at-least-once');

CREATE TEMPORARY VIEW parsed AS
SELECT topic, kafka_partition, kafka_offset, msg_key, payload, pt,
 CURRENT_WATERMARK(occurred) IS NOT NULL AND occurred <= CURRENT_WATERMARK(occurred) AS is_late,
 JSON_VALUE(payload, '$.event_id') AS event_id,
 JSON_VALUE(payload, '$.event_type') AS event_type,
 JSON_VALUE(payload, '$.event_category') AS event_category,
 JSON_VALUE(payload, '$.schema_version') AS schema_version,
 JSON_VALUE(payload, '$.occurred_at') AS occurred_s,
 JSON_VALUE(payload, '$.recorded_at') AS recorded_s,
 JSON_VALUE(payload, '$.correlation_id') AS correlation_id,
 JSON_VALUE(payload, '$.operation_id') AS operation_id,
 JSON_VALUE(payload, '$.operation_type') AS operation_type,
 TRY_CAST(JSON_VALUE(payload, '$.operation_version') AS INT) AS operation_version,
 JSON_VALUE(payload, '$.pricing_profile') AS pricing_profile,
 JSON_VALUE(payload, '$.currency') AS currency,
 JSON_VALUE(payload, '$.status') AS status,
 JSON_VALUE(payload, '$.sender_id') AS sender_id,
 JSON_VALUE(payload, '$.recipient_id') AS recipient_id,
 JSON_VALUE(payload, '$.ledger_transaction_id') AS ledger_transaction_id,
 TRY_CAST(JSON_VALUE(payload, '$.amounts_agorot.principal') AS BIGINT) AS principal_agorot,
 TRY_CAST(JSON_VALUE(payload, '$.amounts_agorot.held') AS BIGINT) AS held_agorot,
 JSON_VALUE(payload, '$.payload.ledger_entries[4].account_id') AS fifth_line,
 JSON_VALUE(payload, '$.entity_type') AS entity_type,
 JSON_VALUE(payload, '$.entity_id') AS entity_id,
 TRY_CAST(JSON_VALUE(payload, '$.entity_version') AS INT) AS entity_version
FROM k_messages;

CREATE TEMPORARY VIEW checked AS
SELECT *,
 CASE
  WHEN payload IS NULL OR payload IS NOT JSON OBJECT THEN 'invalid_json'
  WHEN event_id IS NULL OR event_type IS NULL OR event_category IS NULL OR schema_version IS NULL OR occurred_s IS NULL
    OR recorded_s IS NULL OR correlation_id IS NULL THEN 'missing_field'
  WHEN schema_version <> '1' THEN 'unsupported_schema_version'
  WHEN NOT REGEXP(occurred_s, '^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$')
    OR NOT REGEXP(recorded_s, '^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$') THEN 'bad_timestamp'
  WHEN topic = 'payment-operations' AND (operation_id IS NULL OR operation_type IS NULL OR status IS NULL OR sender_id IS NULL
    OR pricing_profile IS NULL) THEN 'missing_field'
  WHEN topic = 'payment-operations' AND operation_type NOT IN ('WALLET_OPENING', 'TRANSFER', 'WITHDRAWAL', 'CARD_FUNDING',
    'DEPOSIT_OPEN', 'DEPOSIT_REDEMPTION', 'FEE_COLLECTION', 'SERVICE_CHARGE') THEN 'unknown_operation_type'
  WHEN topic = 'payment-operations' AND (operation_version IS NULL OR operation_version < 1) THEN 'bad_version'
  WHEN topic = 'payment-operations' AND (principal_agorot IS NULL OR principal_agorot <= 0 OR currency IS NULL OR currency <> 'ILS')
    THEN 'bad_amount'
  WHEN topic = 'payment-operations' AND (status = 'POSTED') <> (ledger_transaction_id IS NOT NULL) THEN 'posting_without_ledger'
  WHEN topic = 'payment-operations' AND fifth_line IS NOT NULL THEN 'too_many_ledger_lines'
  WHEN topic = 'payment-operations' AND (msg_key IS NULL OR msg_key <> operation_id) THEN 'bad_message_key'
  WHEN topic = 'business-entities' AND (entity_type IS NULL OR entity_id IS NULL) THEN 'missing_field'
  WHEN topic = 'business-entities' AND (entity_version IS NULL OR entity_version < 1) THEN 'bad_version'
  WHEN topic = 'business-entities' AND (msg_key IS NULL OR msg_key <> CONCAT(entity_type, ':', entity_id)) THEN 'bad_message_key'
  ELSE CAST(NULL AS STRING)
 END AS reason
FROM parsed;

-- the first arrival of an event id wins; the relay may publish the same event more than once
CREATE TEMPORARY VIEW accepted AS
SELECT * FROM (
 SELECT *, ROW_NUMBER() OVER (PARTITION BY event_id ORDER BY pt ASC) AS arrival FROM checked WHERE reason IS NULL
) WHERE arrival = 1;

-- the same id with other content is an error, never an update
CREATE TEMPORARY VIEW conflicting AS
SELECT c.topic, c.kafka_partition, c.kafka_offset, c.event_id, c.payload
FROM checked c JOIN accepted a ON c.event_id = a.event_id
WHERE c.reason IS NULL AND c.payload <> a.payload;

CREATE TEMPORARY VIEW newest_operation AS
SELECT operation_id, SUBSTRING(packed FROM 12) AS payload
FROM (SELECT operation_id, MAX(CONCAT(LPAD(CAST(operation_version AS STRING), 10, '0'), '|', payload)) AS packed
      FROM accepted WHERE topic = 'payment-operations' GROUP BY operation_id);

CREATE TEMPORARY VIEW newest_entity AS
SELECT entity_type, entity_id, SUBSTRING(packed FROM 12) AS payload
FROM (SELECT entity_type, entity_id, MAX(CONCAT(LPAD(CAST(entity_version AS STRING), 10, '0'), '|', payload)) AS packed
      FROM accepted WHERE topic = 'business-entities' GROUP BY entity_type, entity_id);

CREATE TEMPORARY VIEW posted_lines AS
SELECT ledger_transaction_id, 1 AS line_no, operation_id, operation_type, pricing_profile,
 JSON_VALUE(payload, '$.payload.ledger_entries[0].account_id') AS account_id, JSON_VALUE(payload, '$.payload.ledger_entries[0].entry_kind') AS entry_kind,
 JSON_VALUE(payload, '$.payload.ledger_entries[0].amount_agorot') AS amount_s, JSON_VALUE(payload, '$.payload.posted_at') AS posted_s
FROM accepted WHERE ledger_transaction_id IS NOT NULL
UNION ALL
SELECT ledger_transaction_id, 2, operation_id, operation_type, pricing_profile,
 JSON_VALUE(payload, '$.payload.ledger_entries[1].account_id'), JSON_VALUE(payload, '$.payload.ledger_entries[1].entry_kind'),
 JSON_VALUE(payload, '$.payload.ledger_entries[1].amount_agorot'), JSON_VALUE(payload, '$.payload.posted_at')
FROM accepted WHERE ledger_transaction_id IS NOT NULL
UNION ALL
SELECT ledger_transaction_id, 3, operation_id, operation_type, pricing_profile,
 JSON_VALUE(payload, '$.payload.ledger_entries[2].account_id'), JSON_VALUE(payload, '$.payload.ledger_entries[2].entry_kind'),
 JSON_VALUE(payload, '$.payload.ledger_entries[2].amount_agorot'), JSON_VALUE(payload, '$.payload.posted_at')
FROM accepted WHERE ledger_transaction_id IS NOT NULL
UNION ALL
SELECT ledger_transaction_id, 4, operation_id, operation_type, pricing_profile,
 JSON_VALUE(payload, '$.payload.ledger_entries[3].account_id'), JSON_VALUE(payload, '$.payload.ledger_entries[3].entry_kind'),
 JSON_VALUE(payload, '$.payload.ledger_entries[3].amount_agorot'), JSON_VALUE(payload, '$.payload.posted_at')
FROM accepted WHERE ledger_transaction_id IS NOT NULL;

EXECUTE STATEMENT SET BEGIN

INSERT INTO lake.bitpay.raw_messages
SELECT topic, kafka_partition, kafka_offset, msg_key, payload, CAST(broker_ts AS TIMESTAMP(6)) FROM k_messages;

INSERT INTO lake.bitpay.operation_events
SELECT event_id, event_type, event_category, operation_id, operation_type, operation_version, pricing_profile, status, principal_agorot,
 held_agorot, sender_id, recipient_id, ledger_transaction_id, correlation_id,
 CAST(TO_TIMESTAMP(REPLACE(REPLACE(occurred_s, 'T', ' '), 'Z', '')) AS TIMESTAMP(6)),
 CAST(TO_TIMESTAMP(REPLACE(REPLACE(recorded_s, 'T', ' '), 'Z', '')) AS TIMESTAMP(6)), is_late
FROM accepted WHERE topic = 'payment-operations';

INSERT INTO lake.bitpay.operation_current
SELECT operation_id, JSON_VALUE(payload, '$.operation_type'), CAST(JSON_VALUE(payload, '$.operation_version') AS INT),
 JSON_VALUE(payload, '$.pricing_profile'), JSON_VALUE(payload, '$.status'), JSON_VALUE(payload, '$.payload.status_reason'),
 CAST(JSON_VALUE(payload, '$.amounts_agorot.principal') AS BIGINT), CAST(JSON_VALUE(payload, '$.amounts_agorot.interest') AS BIGINT),
 CAST(JSON_VALUE(payload, '$.amounts_agorot.held') AS BIGINT), JSON_VALUE(payload, '$.sender_id'), JSON_VALUE(payload, '$.recipient_id'),
 JSON_VALUE(payload, '$.ledger_transaction_id'), JSON_VALUE(payload, '$.correlation_id'),
 CAST(TO_TIMESTAMP(REPLACE(REPLACE(JSON_VALUE(payload, '$.payload.created_at'), 'T', ' '), 'Z', '')) AS TIMESTAMP(6)),
 CAST(TO_TIMESTAMP(REPLACE(REPLACE(JSON_VALUE(payload, '$.payload.posted_at'), 'T', ' '), 'Z', '')) AS TIMESTAMP(6)),
 CAST(TO_TIMESTAMP(REPLACE(REPLACE(JSON_VALUE(payload, '$.occurred_at'), 'T', ' '), 'Z', '')) AS TIMESTAMP(6)),
 CAST(TO_TIMESTAMP(REPLACE(REPLACE(JSON_VALUE(payload, '$.recorded_at'), 'T', ' '), 'Z', '')) AS TIMESTAMP(6))
FROM newest_operation;

INSERT INTO lake.bitpay.ledger_entries
SELECT ledger_transaction_id, line_no, operation_id, operation_type, pricing_profile, account_id, entry_kind, CAST(amount_s AS BIGINT),
 CAST(TO_TIMESTAMP(REPLACE(REPLACE(posted_s, 'T', ' '), 'Z', '')) AS TIMESTAMP(6))
FROM posted_lines WHERE account_id IS NOT NULL;

INSERT INTO lake.bitpay.entity_current
SELECT entity_type, entity_id, CAST(JSON_VALUE(payload, '$.entity_version') AS INT), JSON_VALUE(payload, '$.payload.customer_id'),
 JSON_QUERY(payload, '$.payload'), JSON_VALUE(payload, '$.correlation_id'),
 CAST(TO_TIMESTAMP(REPLACE(REPLACE(JSON_VALUE(payload, '$.occurred_at'), 'T', ' '), 'Z', '')) AS TIMESTAMP(6)),
 CAST(TO_TIMESTAMP(REPLACE(REPLACE(JSON_VALUE(payload, '$.recorded_at'), 'T', ' '), 'Z', '')) AS TIMESTAMP(6))
FROM newest_entity;

INSERT INTO lake.bitpay.rejected_records
SELECT topic, kafka_partition, kafka_offset, event_id, reason, payload FROM checked WHERE reason IS NOT NULL
UNION ALL
SELECT topic, kafka_partition, kafka_offset, event_id, 'conflicting_duplicate_event_id', payload FROM conflicting;

INSERT INTO k_rejected
SELECT topic, kafka_partition, kafka_offset, event_id, reason, payload FROM checked WHERE reason IS NOT NULL
UNION ALL
SELECT topic, kafka_partition, kafka_offset, event_id, 'conflicting_duplicate_event_id', payload FROM conflicting;
END;
