# 主数据同步到 Elasticsearch

模糊匹配接口读的是 Elasticsearch 索引，不直接查业务库。本作业把主数据当前行同步到该索引。来源可以是 MySQL、OceanBase MySQL 模式、达梦 DM8，或 GaussDB 主备版 / openGauss。

每条实体在来源里只保留当前一行。同步以 `(updated_at, entity_id)` 为增量位置，写入 `SYNC_STATE_FILE`。同一 `entity_id` 在索引里只有一个文档，重复执行会覆盖。

## 索引里的一条文档

全称和简称按整段名称做一个词，再用编辑距离接 OCR 错字。不要改成中文分词或 IK，否则短名称的错字无法按整段比较。五个字以内允许 1 个错字，更长允许 2 个。代码字段是 keyword。先做完全一致；没有完全一致的代码时，再按连续子串包含匹配，等同 LIKE '%代码%'。1121 可以命中 111211，不能命中 1211。已经有与原文完全相同的代码时，不再返回只是包含这段代码的其他记录。

```json
{
  "entity_id": "bond-010203",
  "entity_type": "bond",
  "name": "中信转债",
  "aliases": ["中信转"],
  "codes": ["010203"],
  "version": 3,
  "reviewed": true,
  "status": "active",
  "active": true,
  "updated_at": "2026-12-03 09:00:00.000000",
  "metadata": {
    "active": true,
    "bond_code": "010203",
    "code": "010203"
  }
}
```

| 字段 | 含义 |
|---|---|
| entity_id | 稳定主键，也是索引文档 `_id` |
| entity_type | `institution` 机构、`bond` 债券、`account` 账户、`product` 产品、`trader` 交易员 |
| name | 全称。对应环境变量里的 `name` |
| aliases | 简称、别名数组。对应 `alias` |
| codes | 代码数组。对应 `code` |
| metadata.institution_code / bond_code / account_code / account_number / product_code / trader_code / code | 分类型代码。同步时若对象里没有主代码，会用 `codes` 的第一项补上 |
| metadata.institution_id / product_id / account_id | 归属关系，可选 |
| reviewed、active、status | 未审核、停用、`inactive` / `disabled` / `deleted` / `retired` 的行会从索引删除，模糊匹配不会返回 |
| version | 该实体修订号 |
| updated_at | 增量水位，格式 `yyyy-MM-dd HH:mm:ss` 或带小数秒 |

索引定义在 `runtime/entity_index.json`，按 Elasticsearch 7.17.18 的无类型接口创建：`PUT /索引名`，映射放在根上的 `mappings`，不写 `_doc` 类型。根对象和 `metadata` 都是严格映射，未列出的字段不会写入。`updated_at` 接受 `yyyy-MM-dd HH:mm:ss`、带 6 位小数秒，以及 `strict_date_optional_time`。这些格式在 7.17.18 都可以解析。

## 来源表或视图

四个库使用同一组列。生产上做成指向正式主数据的视图，不要另维护一份手工表，除非视图暂时做不到。

| 列 | 内容 |
|---|---|
| entity_id | 主键 |
| entity_type | 上面五个类型之一 |
| name | 全称 |
| aliases_json | JSON 数组字符串，例如 `["中信","中信证券"]` |
| codes_json | JSON 数组字符串，例如 `["010203"]` |
| metadata_json | JSON 对象字符串。未知键会被忽略 |
| version_no | 非负整数 |
| reviewed | 1/0 或布尔 |
| status | `active`、`inactive`、`disabled`、`deleted`、`retired` |
| active | 1/0 或布尔 |
| updated_at | 时间，同一时刻用 entity_id 区分先后 |

建表脚本：

| 方言 | 脚本 |
|---|---|
| MySQL、OceanBase MySQL 模式、GaussDB(for MySQL) | `runtime/schema.entity.mysql.sql` |
| 达梦 DM8 | `runtime/schema.entity.dameng.sql` |
| GaussDB 主备版、openGauss | `runtime/schema.entity.gaussdb.sql` |

OceanBase Oracle 模式不在这套驱动里。GaussDB(for MySQL) 用 MySQL 脚本，`SYNC_DIALECT=mysql`。

## 环境变量

在 `receiver.env` 配置行内 Elasticsearch 的地址与索引名。启用定时同步时，在同一目录准备来源库配置。由服务账号执行：

```sh
umask 077
cp -n entity-sync.env.example entity-sync.env
```

在 `entity-sync.env` 填写来源库的 5 项连接信息及水位文件路径。默认从安装目录读取配置；使用 `HUAXIA_ENV_FILE` 指定其他接收配置文件时，同步作业会从该文件所在目录读取 `entity-sync.env`。同名配置按进程环境、`entity-sync.env`、`receiver.env` 的顺序取值。旧版已经在 `receiver.env` 配置同步的现场可以沿用原文件。

| 变量 | 填写内容 |
|---|---|
| ES_BASE_URL / ES_INDEX | 从 receiver.env 取得行内 ES 源站和索引名，现场使用无密钥连接 |
| ES_INDEX_SHARDS / ES_INDEX_REPLICAS | 可选。建索引时覆盖默认的 1 个主分片、1 个副本。单节点试验环境把副本设为 0 |
| SYNC_DIALECT | `mysql`、`oceanbase`、`dameng`、`gaussdb` |
| SYNC_HOST / SYNC_PORT / SYNC_DATABASE / SYNC_USER / SYNC_PASSWORD | 来源库。端口可省略：MySQL 3306、OceanBase 2881、达梦 5236、GaussDB 5432 |
| SYNC_TABLE | 表或视图名，默认 `hx_entity_source`。可以写 `schema.table` |
| SYNC_STATE_FILE | 运行账号可写的持久化游标文件。新模板使用 /var/lib/huaxia/entity-sync-state.json，部署时给服务账号准备好父目录。旧配置空值或缺省时沿用作业工作目录的 entity-sync-state.json；升级时迁移并保留既有水位 |
| SYNC_BATCH_SIZE | 每批行数，默认 500，最大 2000 |

达梦的 `SYNC_DATABASE` 是模式名，程序连接后执行 `SET SCHEMA`。OceanBase 的用户按集群要求写成 `用户@租户`。MySQL 与 OceanBase MySQL 模式使用包内 PyMySQL。GaussDB 主备版 / openGauss 使用包内 psycopg2-binary。达梦使用包内 dmPython，DPI 动态库已放在 `site-packages/dmpython.libs`。这四种库都不需要在目标机再装驱动。

## 运行

```sh
./entity-sync init-index
./entity-sync full
./entity-sync sync
```

`init-index` 只在索引不存在时创建，不改已有映射。映射要变更时，新建另一个索引名，做一次 `full`，再把 `ES_INDEX` 切过去。

`full` 从头扫描并覆盖增量位置。`sync` 从位置文件继续。已删除或停用的当前行会按文档 `_id` 从索引删除。某一行无法转换时跳过并计入 `rejected`，进程以退出码 1 结束，方便调度告警；只要这行还有 `entity_id` 和 `updated_at`，水位会越过它。写入索引的时间固定补成 6 位小数秒，对应 7.17.18 的日期格式。版本号可以是整数、整数字符串，或达梦驱动返回的整数 Decimal，并且不能超过 32 位有符号整数。

标准输出是一行 JSON，只含条数、方言和水位，不含主数据正文。

包内附有 `huaxia-entity-sync.service` 和 `huaxia-entity-sync.timer`，默认每 5 分钟执行一次 `sync`。路径和账号按主机修改后再安装。也可以用 cron：

```sh
*/5 * * * * /opt/Huaxia-Receiver-Linux-x86_64/entity-sync sync
```
