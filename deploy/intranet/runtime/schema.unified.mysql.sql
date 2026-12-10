-- =============================================================================
-- 华夏理财交易语料解析系统：统一双业务域（现券 spot_bond + 资金 money_market）MySQL 8 InnoDB 建表脚本
-- 覆盖：会话状态与跨日分桶、消息解析明细、结构化询价/成交单、要素修订轨迹、企点批次幂等账本与异步队列、
--       采集席位心跳/域路由、多路由事务级 Outbox 重试/死信队列、运行时配置持久化。
-- =============================================================================

CREATE TABLE IF NOT EXISTS hx_sessions (
    domain VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    session_id VARCHAR(255) NOT NULL,
    scope_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    our_party VARCHAR(255) NOT NULL,
    counterparty VARCHAR(255) NOT NULL,
    session_epoch VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
    version BIGINT UNSIGNED NOT NULL DEFAULT 0,
    total_turns BIGINT UNSIGNED NOT NULL DEFAULT 0,
    state_json LONGTEXT NULL,
    history_json LONGTEXT NOT NULL,
    states_by_date_json LONGTEXT NOT NULL,
    histories_by_date_json LONGTEXT NOT NULL,
    lease_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL,
    lease_until_ms BIGINT NOT NULL DEFAULT 0,
    created_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    updated_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    PRIMARY KEY (domain, session_id),
    UNIQUE KEY uk_hx_sessions_scope (scope_key),
    KEY ix_hx_sessions_updated (updated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS hx_messages (
    message_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    domain VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    session_id VARCHAR(255) NOT NULL,
    session_epoch VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
    turn_no BIGINT UNSIGNED NOT NULL,
    message_id VARCHAR(255) NOT NULL,
    conversation_id VARCHAR(255) NOT NULL,
    conversation_type VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'single',
    source_account_id VARCHAR(255) NOT NULL,
    sender_id VARCHAR(255) NOT NULL,
    message_direction VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    message_time VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    occurred_at_ms BIGINT NOT NULL DEFAULT 0,
    source_sequence BIGINT NOT NULL DEFAULT 0,
    content_type VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'text',
    raw_text LONGTEXT NOT NULL,
    immutable_sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    source_text_complete TINYINT UNSIGNED NOT NULL DEFAULT 1,
    processing_status VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'ok',
    execution_engine VARCHAR(255) NOT NULL DEFAULT '',
    elapsed_ms DOUBLE NOT NULL DEFAULT 0,
    message_json LONGTEXT NOT NULL,
    ui_view_json LONGTEXT NOT NULL,
    engine_result_json LONGTEXT NOT NULL,
    created_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    reply_to_message_id VARCHAR(255) NOT NULL DEFAULT '',
    reply_snapshot_json LONGTEXT NULL,
    parser_trace_json LONGTEXT NULL,
    review_flags_json LONGTEXT NULL,
    review_status VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
    PRIMARY KEY (message_key),
    KEY ix_hx_messages_session_turn (domain, session_id, session_epoch, turn_no),
    KEY ix_hx_messages_status_time (domain, processing_status, created_at),
    KEY ix_hx_messages_msgid (message_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS hx_inquiries (
    domain VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    session_id VARCHAR(255) NOT NULL,
    inquiry_id VARCHAR(128) NOT NULL,
    session_epoch VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
    inquiry_status VARCHAR(64) NOT NULL DEFAULT '',
    direction VARCHAR(64) NOT NULL DEFAULT '',
    bond_code VARCHAR(64) NOT NULL DEFAULT '',
    market VARCHAR(32) NOT NULL DEFAULT '',
    bond_name VARCHAR(255) NOT NULL DEFAULT '',
    tenor VARCHAR(64) NOT NULL DEFAULT '',
    rate_or_yield DOUBLE NULL,
    volume_or_amount_wan DOUBLE NULL,
    our_account VARCHAR(255) NOT NULL DEFAULT '',
    counterparty_account VARCHAR(255) NOT NULL DEFAULT '',
    counterparty_institution VARCHAR(255) NOT NULL DEFAULT '',
    is_deal TINYINT UNSIGNED NOT NULL DEFAULT 0,
    version BIGINT UNSIGNED NOT NULL DEFAULT 1,
    last_message_id VARCHAR(255) NOT NULL DEFAULT '',
    payload_json LONGTEXT NOT NULL,
    created_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    updated_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    PRIMARY KEY (domain, session_id, inquiry_id, session_epoch),
    KEY ix_hx_inquiries_filter (domain, inquiry_status, is_deal, updated_at),
    KEY ix_hx_inquiries_bond (bond_code, updated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS hx_inquiry_revisions (
    revision_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    domain VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    session_id VARCHAR(255) NOT NULL,
    inquiry_id VARCHAR(128) NOT NULL,
    session_epoch VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
    version BIGINT UNSIGNED NOT NULL DEFAULT 1,
    turn_no BIGINT UNSIGNED NOT NULL DEFAULT 1,
    message_id VARCHAR(255) NOT NULL,
    summary TEXT NOT NULL,
    operations_json LONGTEXT NOT NULL,
    created_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    PRIMARY KEY (revision_key),
    KEY ix_hx_revisions_lookup (domain, session_id, inquiry_id, turn_no)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS hx_qidian_batches (
    source_id VARCHAR(255) NOT NULL,
    batch_id VARCHAR(128) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    payload_sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    ingest_mode VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'sync',
    message_count INT UNSIGNED NOT NULL DEFAULT 0,
    status VARCHAR(24) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'processed',
    last_error VARCHAR(255) NULL,
    received_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    updated_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    PRIMARY KEY (source_id, batch_id),
    KEY ix_hx_qidian_batches_status (status, received_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS hx_qidian_messages (
    message_id VARCHAR(255) NOT NULL,
    source_id VARCHAR(255) NOT NULL,
    batch_id VARCHAR(128) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    domain VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    session_id VARCHAR(255) NOT NULL,
    immutable_sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    occurred_at_ms BIGINT NOT NULL DEFAULT 0,
    source_sequence BIGINT NOT NULL DEFAULT 0,
    dispatch_json LONGTEXT NULL,
    status VARCHAR(24) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'processed',
    attempts INT UNSIGNED NOT NULL DEFAULT 0,
    available_at_ms BIGINT NOT NULL DEFAULT 0,
    lease_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL,
    last_error VARCHAR(255) NULL,
    required_files_json TEXT NULL,
    created_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    updated_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    PRIMARY KEY (message_id),
    KEY ix_hx_qidian_msg_queue (status, available_at_ms, occurred_at_ms, source_sequence),
    KEY ix_hx_qidian_msg_session (domain, session_id, status, occurred_at_ms, source_sequence)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS hx_collector_sources (
    source_id VARCHAR(255) NOT NULL,
    default_domain VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NULL,
    account_id VARCHAR(255) NULL,
    client_running TINYINT NULL,
    logged_in TINYINT NULL,
    online TINYINT NULL,
    capture_status VARCHAR(64) NULL,
    observed_at VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL,
    status_json LONGTEXT NULL,
    updated_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    PRIMARY KEY (source_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS hx_downstream_outbox (
    delivery_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    route VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    route_cn VARCHAR(64) NOT NULL DEFAULT '',
    domain VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    session_id VARCHAR(255) NOT NULL,
    session_epoch VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
    turn_no BIGINT UNSIGNED NOT NULL DEFAULT 0,
    message_id VARCHAR(255) NOT NULL,
    target_url TEXT NOT NULL,
    payload_json LONGTEXT NOT NULL,
    status VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'pending',
    http_status INT NULL,
    attempts INT UNSIGNED NOT NULL DEFAULT 0,
    max_attempts INT UNSIGNED NOT NULL DEFAULT 8,
    next_retry_at_ms BIGINT NOT NULL DEFAULT 0,
    lease_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NULL,
    last_error VARCHAR(255) NULL,
    ack_json LONGTEXT NULL,
    elapsed_ms DOUBLE NOT NULL DEFAULT 0,
    pushed_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    delivered_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NULL,
    created_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    updated_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    PRIMARY KEY (delivery_id),
    KEY ix_hx_outbox_due (status, next_retry_at_ms, turn_no),
    KEY ix_hx_outbox_session (domain, session_id, status, turn_no),
    KEY ix_hx_outbox_msg (domain, session_id, session_epoch, message_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE TABLE IF NOT EXISTS hx_runtime_configs (
    config_key VARCHAR(128) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    config_json LONGTEXT NOT NULL,
    updated_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    PRIMARY KEY (config_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

-- 消息图片元数据：role=body 为本条消息原图，role=reply 为被引消息原图指针（source_message_id）。
-- image_bytes 只在异步排队期间暂存原图字节，解析成功即清空；同步路径不落字节。
CREATE TABLE IF NOT EXISTS hx_message_images (
    image_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    domain VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    session_id VARCHAR(255) NOT NULL,
    session_epoch VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
    message_id VARCHAR(255) NOT NULL,
    role VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'body',
    image_index INT UNSIGNED NOT NULL DEFAULT 0,
    source_message_id VARCHAR(255) NOT NULL DEFAULT '',
    sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
    size_bytes BIGINT NOT NULL DEFAULT 0,
    media_type VARCHAR(64) NOT NULL DEFAULT '',
    status VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
    storage VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'none',
    image_bytes LONGBLOB NULL,
    created_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    updated_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    PRIMARY KEY (image_key),
    KEY ix_hx_message_images_msg (domain, session_id, message_id),
    KEY ix_hx_message_images_sha (sha256)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

-- 外部 IM 采集端经 POST /v1/files 转存的图片/语音/视频/文件元数据；字节按 sha256 内容寻址存放在 <数据目录>/media 下。
CREATE TABLE IF NOT EXISTS hx_files (
    file_id CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    size_bytes BIGINT NOT NULL DEFAULT 0,
    mime VARCHAR(128) NOT NULL DEFAULT '',
    file_type VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'file',
    file_name VARCHAR(255) NOT NULL DEFAULT '',
    storage_path VARCHAR(512) NOT NULL DEFAULT '',
    self_id VARCHAR(128) NOT NULL DEFAULT '',
    message_id VARCHAR(255) NOT NULL DEFAULT '',
    created_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    updated_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    PRIMARY KEY (file_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

-- 规则与异步大模型复核差异标记表（按 flag_key 幂等更新，供人工复核台筛查）。
CREATE TABLE IF NOT EXISTS hx_review_flags (
    flag_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    message_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    domain VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    session_id VARCHAR(255) NOT NULL,
    session_epoch VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
    message_id VARCHAR(255) NOT NULL,
    source VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    code VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    field VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
    target_ref VARCHAR(128) NOT NULL DEFAULT '',
    rule_value_json TEXT NULL,
    suspected_value_json TEXT NULL,
    reason VARCHAR(1024) NOT NULL DEFAULT '',
    review_run_id VARCHAR(128) NOT NULL DEFAULT '',
    rule_version VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
    status VARCHAR(16) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'open',
    handled_by VARCHAR(128) NOT NULL DEFAULT '',
    created_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    updated_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    PRIMARY KEY (flag_key),
    KEY ix_hx_review_flags_status (domain, status, created_at),
    KEY ix_hx_review_flags_msg (message_key),
    KEY ix_hx_review_flags_code (code, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

-- 解析结果 MQ 待消费暂存表（现券 bond_parser + 资金 repo_parser 统一入队，非破坏性增量建表）。
CREATE TABLE IF NOT EXISTS hx_mq_outbox (
    event_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    topic VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    parser_service VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
    domain VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    session_id VARCHAR(255) NOT NULL,
    session_epoch VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
    turn_no BIGINT UNSIGNED NOT NULL DEFAULT 0,
    message_id VARCHAR(255) NOT NULL,
    partition_key VARCHAR(255) NOT NULL DEFAULT '',
    fast_path TINYINT(1) NOT NULL DEFAULT 1,
    has_deal TINYINT(1) NOT NULL DEFAULT 0,
    has_risk_conflict TINYINT(1) NOT NULL DEFAULT 0,
    status VARCHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT 'staged',
    attempts INT UNSIGNED NOT NULL DEFAULT 0,
    last_error VARCHAR(255) NULL,
    payload_json LONGTEXT NOT NULL,
    created_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    updated_at VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    PRIMARY KEY (event_id),
    KEY ix_hx_mq_outbox_queue (topic, status, turn_no),
    KEY ix_hx_mq_outbox_session (domain, session_id, turn_no)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
