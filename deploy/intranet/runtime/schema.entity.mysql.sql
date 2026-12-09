-- 主数据同步源表。MySQL 与 OceanBase MySQL 模式使用本文件。
-- 生产库应做成指向行方正式主数据的视图，每个 entity_id 只保留当前一行。
-- OceanBase Oracle 模式不要执行本文件。GaussDB(for MySQL) 也可以执行本文件，同步方言填 mysql。
-- aliases_json、codes_json 是 JSON 数组字符串；metadata_json 是 JSON 对象字符串。
-- reviewed、active 用 0/1。updated_at 用库的本地时间，同步按 (updated_at, entity_id) 增量推进。

CREATE TABLE IF NOT EXISTS hx_entity_source (
  entity_id VARCHAR(128) NOT NULL,
  entity_type VARCHAR(32) NOT NULL,
  name VARCHAR(512) NOT NULL,
  aliases_json LONGTEXT NOT NULL,
  codes_json LONGTEXT NOT NULL,
  metadata_json LONGTEXT NOT NULL,
  version_no INT NOT NULL,
  reviewed TINYINT(1) NOT NULL,
  status VARCHAR(32) NOT NULL,
  active TINYINT(1) NOT NULL,
  updated_at DATETIME(6) NOT NULL,
  PRIMARY KEY (entity_id),
  KEY hx_entity_source_cursor (updated_at, entity_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
