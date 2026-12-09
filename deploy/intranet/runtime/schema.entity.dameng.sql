-- 达梦 DM8 主数据同步源表。标识符不加引号，按实例规则折叠为大写。
-- 同步程序读取时把列名转成小写，因此本文件的列名可以保持小写书写。
-- reviewed、active 用 0/1。JSON 以 CLOB 保存文本，不使用达梦 JSON 类型，避免驱动返回结构不一致。
-- 每条语句单独执行。生产环境建议建成视图，每个 ENTITY_ID 只保留当前一行。

CREATE TABLE hx_entity_source (
  entity_id VARCHAR(128 CHAR) NOT NULL,
  entity_type VARCHAR(32 CHAR) NOT NULL,
  name VARCHAR(512 CHAR) NOT NULL,
  aliases_json CLOB NOT NULL,
  codes_json CLOB NOT NULL,
  metadata_json CLOB NOT NULL,
  version_no INT NOT NULL,
  reviewed SMALLINT NOT NULL,
  status VARCHAR(32 CHAR) NOT NULL,
  active SMALLINT NOT NULL,
  updated_at TIMESTAMP(6) NOT NULL,
  PRIMARY KEY (entity_id)
)
/

CREATE INDEX hx_entity_source_cursor ON hx_entity_source (updated_at, entity_id)
/
