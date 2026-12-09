-- Run in the designated application database, using the deployment account.
-- All tables use explicit keys and InnoDB transactions.
CREATE TABLE IF NOT EXISTS hx_conversations (
    scope_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    version BIGINT UNSIGNED NOT NULL,
    state_json LONGTEXT NOT NULL,
    lease_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NULL,
    lease_until DATETIME(6) NULL,
    updated_at DATETIME(6) NOT NULL,
    PRIMARY KEY (scope_key),
    KEY hx_conversations_order (updated_at, scope_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS hx_messages (
    message_key BINARY(32) NOT NULL,
    message_id LONGTEXT NOT NULL,
    scope_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    occurred_at DATETIME(6) NOT NULL,
    source_sequence BIGINT NOT NULL,
    received_at DATETIME(6) NOT NULL,
    raw_json LONGTEXT NOT NULL,
    original_images_json LONGTEXT NULL,
    source_complete TINYINT UNSIGNED NULL,
    status VARCHAR(24) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'pending',
    parsed_json LONGTEXT NULL,
    privacy_filtered TINYINT UNSIGNED NOT NULL DEFAULT 0,
    error VARCHAR(120) NULL,
    attempts BIGINT UNSIGNED NOT NULL DEFAULT 0,
    PRIMARY KEY (message_key),
    KEY hx_messages_pending (scope_key, status, occurred_at, source_sequence, received_at),
    KEY hx_messages_history (scope_key, occurred_at, source_sequence, received_at),
    CONSTRAINT hx_messages_scope_fk FOREIGN KEY (scope_key) REFERENCES hx_conversations (scope_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS hx_revisions (
    scope_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    inquiry_key BINARY(32) NOT NULL,
    inquiry_id LONGTEXT NOT NULL,
    version BIGINT UNSIGNED NOT NULL,
    message_key BINARY(32) NOT NULL,
    message_id LONGTEXT NOT NULL,
    revision_json LONGTEXT NOT NULL,
    PRIMARY KEY (scope_key, inquiry_key, version),
    CONSTRAINT hx_revisions_message_fk FOREIGN KEY (message_key) REFERENCES hx_messages (message_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS hx_runs (
    run_key BINARY(32) NOT NULL,
    run_id LONGTEXT NOT NULL,
    scope_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    message_key BINARY(32) NOT NULL,
    message_id LONGTEXT NOT NULL,
    finished_at DATETIME(6) NOT NULL,
    elapsed_seconds DOUBLE NOT NULL,
    result_json LONGTEXT NOT NULL,
    PRIMARY KEY (run_key),
    UNIQUE KEY hx_runs_one_result (message_key),
    CONSTRAINT hx_runs_message_fk FOREIGN KEY (message_key) REFERENCES hx_messages (message_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS hx_cursors (
    source_key BINARY(32) NOT NULL,
    source_id LONGTEXT NOT NULL,
    cursor_value LONGTEXT NULL,
    updated_at DATETIME(6) NOT NULL,
    PRIMARY KEY (source_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
