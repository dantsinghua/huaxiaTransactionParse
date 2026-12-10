# 华夏理财语料解析系统：MySQL 与 Elasticsearch 无损初始化及存量平滑升级部署脚手架

本目录提供行内 Linux 服务器**免 `sudo` / 免 `root`、纯离线兼容、严格零数据破坏**的数据库（MySQL 5.7/8.0/OceanBase MySQL、SQLite 3）与 Elasticsearch（7.17/8.x）初始化及平滑升级脚手架。

---

## 1. 安全红线保证（绝对不清理已有数据）

1. **MySQL / SQLite 零破坏保证**：
   - 全套 SQL 与 Python 迁移器**严禁包含任何 `DROP TABLE`、`TRUNCATE`、`DELETE`**（运行前内置静态正则审计拦截）；
   - 新库初始化：`CREATE TABLE IF NOT EXISTS` 创建全部 12 张核心业务表（含 `hx_files`、`hx_review_flags` 等）；
   - 存量表升级：通过 `INFORMATION_SCHEMA.COLUMNS` / `STATISTICS` 动态探测缺失字段（`reply_to_message_id`、`reply_snapshot_json`、`parser_trace_json`、`review_flags_json`、`review_status`、`required_files_json`）与缺失索引，仅执行增量 `ALTER TABLE ... ADD COLUMN` / `ADD KEY`；
   - 行数强校验：迁移前后自动对比所有已存在表的记录数，确保 `after_count >= before_count`（历史数据 0 丢失）。
2. **Elasticsearch 零破坏保证**：
   - 默认强制开启 `ES_PRESERVE_EXISTING=true`；
   - 若目标索引不存在，创建索引及完整分词器/映射；
   - 若目标索引**已存在**，**绝不删除或重建索引**，仅通过 `PUT /<es_index>/_mapping` 增量补齐新增字段定义；
   - 同步主数据时仅按 `entity_id` 提交幂等 `index` upsert，自动屏蔽所有 `_bulk` `delete` 动作，并校验 `after_doc_count >= before_doc_count`。
   - 同时支持 `ES_API_KEY`（ApiKey / Basic / Bearer）或直接环境变量 `ES_USERNAME` + `ES_PASSWORD`（自动编码 Basic 认证）。

---

## 2. 脚本清单

| 文件 | 用途 |
| :--- | :--- |
| `schema.migrate.safe.mysql.sql` | 纯 SQL 无损建表与存量表增量补列/补索引脚本（DBA 可直接用 `mysql < schema.migrate.safe.mysql.sql` 审查与执行） |
| `migrate_storage.py` | 标准库 Python 无损迁移与行数/文档数审计 CLI（兼容 `./python/bin/python3.12 -I -S -B` 与离线 `vendor/pymysql`） |
| `bootstrap-mysql.sh` | 数据库一键无损建表与平滑升级脚本（支持 `--dry-run`、`--print-sql`、`--use-mysql-cli`） |
| `bootstrap-es.sh` | ES 索引一键无损初始化与 `_mapping` 增量升级脚本（支持 `--dry-run`、`--sync`） |
| `deploy-all.sh` | 全流程无损部署/升级总控脚本（支持 `--data-root /data/huaxia` 大容量盘挂载、`--dry-run` 预检、`--skip-start`） |

---

## 3. 常用操作命令（普通用户直跑，无需 root）

### 3.1 升级前只读预检（`--dry-run`，不改任何库表与 ES 数据）
```sh
./deploy/scaffolding/deploy-all.sh --env-file msg_receiver.env --dry-run
```

### 3.2 一键执行 MySQL 建表/增量升级 + ES 无损初始化（推荐）
```sh
# 若 /home 空间较小、/data 有大容量分区，首次部署可加 --data-root /data/huaxia
./deploy/scaffolding/deploy-all.sh --env-file msg_receiver.env --data-root /data/huaxia --skip-start
```

### 3.3 单独执行 MySQL 无损升级（Python 方式或原生 mysql 客户端方式）
```sh
# 方式 A：使用内置 Python + PyMySQL（自动打印升级前后各表行数对比 JSON）
./deploy/scaffolding/bootstrap-mysql.sh --env-file msg_receiver.env

# 方式 B：导出或通过 mysql 命令行客户端执行纯 SQL 脚本
./deploy/scaffolding/bootstrap-mysql.sh --env-file msg_receiver.env --use-mysql-cli
```

### 3.4 单独执行 ES 无损初始化与增量同步（保留已有 ES 数据）
```sh
# 仅初始化索引或增量更新 _mapping
ES_USERNAME=elastic ES_PASSWORD='your_password' ./deploy/scaffolding/bootstrap-es.sh --env-file msg_receiver.env

# 初始化映射并按 ID 幂等 upsert 同步 ES_SYNC_DIR 下的主数据文件（零 delete）
./deploy/scaffolding/bootstrap-es.sh --env-file msg_receiver.env --sync
```

### 3.5 大模型开关配置（`LLM_ENABLED`）
- **配置文件开关**：在 `msg_receiver.env` 中设置 `LLM_ENABLED=true`（开启大模型辅助 + 八道零恶化门控）或 `LLM_ENABLED=false`（纯规则引擎，不丢失已填的 URL/Key）。
- **在线热切换（免重启）**：
  ```sh
  curl -X POST http://127.0.0.1:18181/v1/workflows/config \
    -H "Authorization: Bearer $MSG_RECEIVER_API_KEY" \
    -H "Content-Type: application/json" \
    -d '{"llm_enabled": true, "persist_env": true}'
  ```

### 3.6 双解析服务（`bond_parser` / `repo_parser`）与多采集端总控路由（`ParserMasterRouter`）
- **独立启动现券解析服务与资金解析服务**（亦支持嵌入式 `BOND_PARSER_MODE=embedded` / `REPO_PARSER_MODE=embedded`）：
  ```sh
  python3 -m huaxia.bond_parser.service --host 127.0.0.1 --port 18183 &
  python3 -m huaxia.repo_parser.service --host 127.0.0.1 --port 18184 &
  ```
- **多采集端同时 POST 到 `msg_receiver` 与总控分流配置**：
  - 在 `msg_receiver.env` 中配置 `SPOT_ENGINE_DRIVER=bond_parser`、`REPO_ENGINE_DRIVER=repo_parser`，并按采集端分配独立密钥/路由（支持通配符与 `"auto"` 混业采集端自动识别+同会话粘性路由）：
    ```ini
    COLLECTOR_API_KEYS_JSON={"im-bond-01":"key_bond","im-repo-01":"key_repo","im-mixed-01":"key_mixed"}
    COLLECTOR_ROUTES_JSON={"im-bond-*":"bond_parser","im-repo-*":"repo_parser","im-mixed-01":"auto"}
    ```
  - **在线热更新总控路由规则与查看各采集端实时分发统计**：
    ```sh
    curl -H "Authorization: Bearer $MSG_RECEIVER_API_KEY" http://127.0.0.1:18181/v1/collectors
    curl -X POST http://127.0.0.1:18181/v1/router/config \
      -H "Authorization: Bearer $MSG_RECEIVER_API_KEY" \
      -H "Content-Type: application/json" \
      -d '{"collector_routes": {"im-bond-*": "bond_parser", "im-repo-*": "repo_parser", "im-mixed-01": "auto"}}'
    ```
