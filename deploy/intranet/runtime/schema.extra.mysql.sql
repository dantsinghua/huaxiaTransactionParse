CREATE TABLE IF NOT EXISTS hx_received_batches (
 batch_key BINARY(32) PRIMARY KEY,
 source_id VARCHAR(255) NOT NULL,
 batch_id VARCHAR(255) NOT NULL,
 payload_hash BINARY(32) NOT NULL,
 message_count INT UNSIGNED NOT NULL,
 received_at DATETIME(6) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
CREATE TABLE IF NOT EXISTS hx_receiver_status (
 source_key BINARY(32) PRIMARY KEY,
 source_id VARCHAR(255) NOT NULL,
 batch_id VARCHAR(255) NOT NULL,
 status_json LONGTEXT NOT NULL,
 observed_at DATETIME(6) NOT NULL,
 received_at DATETIME(6) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
CREATE TABLE IF NOT EXISTS hx_result_outbox (
 delivery_id CHAR(64) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
 message_id TEXT NOT NULL,
 message_key BINARY(32) GENERATED ALWAYS AS (UNHEX(SHA2(message_id,256))) STORED,
 payload_json LONGTEXT NOT NULL,
 status VARCHAR(16) NOT NULL,
 attempts INT UNSIGNED NOT NULL DEFAULT 0,
 available_at DATETIME(6) NOT NULL,
 lease_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin,
 last_error VARCHAR(80),
 ack_json TEXT,
 created_at DATETIME(6) NOT NULL,
 delivered_at DATETIME(6),
 KEY ix_hx_outbox_due (status,available_at),
 KEY ix_hx_outbox_msg_key (status,message_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
