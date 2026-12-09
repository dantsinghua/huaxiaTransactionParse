-- GaussDB 主备版 / openGauss（PostgreSQL 协议）主数据同步源表。
-- GaussDB(for MySQL) 不要执行本文件，改用 schema.entity.mysql.sql，同步方言填 mysql。
-- 生产环境建议建成视图，每个 entity_id 只保留当前一行。
-- aliases_json、codes_json、metadata_json 保存 JSON 文本。

CREATE TABLE IF NOT EXISTS hx_entity_source (
  entity_id VARCHAR(128) PRIMARY KEY,
  entity_type VARCHAR(32) NOT NULL,
  name VARCHAR(512) NOT NULL,
  aliases_json TEXT NOT NULL,
  codes_json TEXT NOT NULL,
  metadata_json TEXT NOT NULL,
  version_no INTEGER NOT NULL,
  reviewed BOOLEAN NOT NULL,
  status VARCHAR(32) NOT NULL,
  active BOOLEAN NOT NULL,
  updated_at TIMESTAMP(6) NOT NULL
);

CREATE INDEX IF NOT EXISTS hx_entity_source_cursor ON hx_entity_source (updated_at, entity_id);
