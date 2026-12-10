# msg_receiver 对外 POST 接口说明

依据 `huaxia/msg_receiver_service.py` 的 `do_POST`（仅这些路径）、`huaxia/persistence.py` 的 SQLite DDL 与 MySQL `deploy/intranet/runtime/schema.unified.mysql.sql`（列一致）、`deploy/intranet/windows_reader/sender.py`、`source.py`、`native/messages.py`、`huaxia/context_client.py`。服务端不读取请求的 `Content-Type` 头。JSON 接口把 body 当 UTF-8 JSON 对象解析；调用方实际发送 `application/json`。

`DB_BACKEND` 默认 `auto`：有 `MYSQL_HOST` 写 MySQL，否则写 SQLite 文件。`none` / `off` / `disabled` 时 `db_store` 为空，下面说的表都不写，只留进程内存；解析成功时仍追加 `sessions_journal.jsonl`。

## 1. 认证、体长、公共错误

除 Webhook 外，POST 都先 `_authenticate`。

- 认证头：`Authorization: Bearer <token>`。没有该头时，非空 `X-API-Key` 会被改写成同样的 Bearer。
- 可选头 `X-Huaxia-Verified-Source`。全局密钥通过时，这个值成为绑定的 source。席位密钥通过时，该头若出现则必须等于该席位 `source_id`，否则 401。
- `MSG_RECEIVER_API_KEY` 非空时，必须匹配这个全局密钥，401 为 `{"error":"UNAUTHORIZED"}`。
- 只有 `POST /v1/qidian/batches` 和 `POST /v1/entities/fuzzy-match` 在配置了席位密钥（`QIDIAN_SOURCE_KEYS_JSON`，或 `QIDIAN_SOURCE_ID` + `QIDIAN_API_KEY`）时，可以先用席位专属 Bearer。匹配成功则绑定该 `source_id`。匹配失败且全局密钥存在时，再试全局密钥。
- 全局密钥和席位密钥都没配时，鉴权函数直接放行。

JSON body：`Content-Length` 必须是整数，且 `1 <= length <= 160*1024*1024`。否则 400 `INVALID_CONTENT_LENGTH`。非法 JSON 或非 UTF-8：400 `INVALID_JSON`。顶层不是对象：422 `JSON_OBJECT_REQUIRED`。

路径未实现：404 `NOT_FOUND`。`ValueError` / `FileNotFoundError`：422 `{"error":"<异常文本>"}`。其他异常：500 `{"error":"<类型名>:<文本>"}`。响应体都是 `application/json; charset=utf-8`。

## 2. 图片和引文现在怎么传、落在哪

请求里没有名为 `images` 的字段。图片只认 `original_images`。`content_type` 只允许 `text`、`image`、`mixed`。

### 2.1 企点采集端实际 POST 的图片

`sender.py` 的 `Spool.queue` 把整批编码成一个 JSON，POST 到 `RECEIVER_URL`（采集端配置的接收地址，协议上就是 `/v1/qidian/batches`）。头只有 `Content-Type: application/json` 和 `Authorization: Bearer <QIDIAN_API_KEY>`。单批编码后超过 64MiB 会在发送前抛 `WIRE_BATCH_TOO_LARGE`，不会发出。一批最多 100 条；采集循环每次 `load_batch` 最多带 20 条。

每条消息由 `source.py` 的 `_wire` 组成，图片来自 `_images`：

- 读到原图：`{"status":"available","size_bytes":<int>,"sha256":"<hex>","data_base64":"<ascii>"}`。单文件大于 0 且不超过 32MiB，硬链接数必须为 1。一页图片字节总和超过 32MiB 时，本页不再追加，余下行留给下一批。
- 读失败：`{"status":"missing_original","reason":"<NativeError 文本或 original_unavailable>"}`。没有 `data_base64`、`sha256`、`size_bytes`。
- 一条消息最多 16 张，超出在采集端抛 `SOURCE_IMAGE_COUNT_LIMIT`，整批读失败，不会带超限列表发出。
- `content_type` 来自归一化后的 `message_type`：有正文且有图片为 `mixed`，只有图片为 `image`，否则 `text`。

接收端对 `original_images`（缺省 `[]`，最多 16）只强制：每项是对象，且 `status` 为非空字符串。`status=="available"` 时还要求 `data_base64` 能严格 base64 解码、解码后非空、`size_bytes` 是 int 且等于字节长度、`sha256` 等于该字节的 SHA-256。否则 422：`IMAGE_LIST_INVALID`、`IMAGE_STATUS_INVALID`、`IMAGE_BYTES_INVALID`、`IMAGE_IDENTITY_MISMATCH`。`missing_original` 不会做字节校验。若声明 `content_type=text` 但列表非空，有效类型改成：有非空 `raw_text` 则 `mixed`，否则 `image`。

`/v1/messages/parse`、Webhook、`/v1/sessions/batch-parse` 走 `normalize_inbound_message`，规则更松：`original_images` 不是 list 就当成没有图片；不校验 `sha256` / `size_bytes`。有图片且声明 `text` 时同样提升为 `mixed` 或 `image`。`raw_text` 为空只允许 `image` 或 `mixed`，否则 422 `MESSAGE_CONTENT_EMPTY`。

送给 Dify 的字节只来自 `_extract_available_images`：列表非空、每一项都是对象且 `status=="available"`、每一项 `data_base64` 都能解码。任一失败则整组丢弃，一张图也不上传。解码结果只有 `bytes` 和 `sha256`（缺省用字节现算）。

### 2.2 企点采集端实际 POST 的引文

`native/messages.py` 的 `_reply_reference` 在存在 SourceMsg（protobuf 字段 45）时写入 `reply_reference`，否则消息上没有这个键。`_wire` 仅在行上已有时附带 `reply_reference` 和 `reply_to_message_id`。接收端不校验这两个字段的类型；它们只进入幂等哈希。

`reply_reference` 现有字段：

| 字段 | 含义 |
| --- | --- |
| `status` | 初始：多条引用或 `orig_seqs` 多于 1 个为 `ambiguous`，否则 `unresolved`。唯一命中后改为 `resolved`；多命中改为 `ambiguous`。 |
| `message_id` | 初始 `null`。唯一命中后改为被引行的 `message_id`。 |
| `source_account_id` | 当前账号。 |
| `conversation_id` | `qidian:<account>:<table>`。 |
| `native_reference` | 一条引用时是下面的 SourceMsg 对象；多条时是 `{"namespace":"qidian_windows_source_msg","references":[...]}`。 |
| `text` | 仅当这条 native 对象自身有 `text` 时复制上来。 |

SourceMsg（`_source_message`）字段：`namespace`=`qidian_windows_source_msg`，`protocol_source`，`source_msg_sha256`，`orig_seqs`（最多 64 个 int），`structure_valid`，以及能解出的 `sender_uin`、`time`、`flag`、`type`、`to_uin`。字段 7/8/9/11 只进 `opaque_fields[字段号]={byte_length,sha256}`，是不透明字节指纹，不是图片。解析失败有 `reason`。`text` 只在 `SourceMsg.elems` 里恰好一段 UTF-8 文本时出现，拼接后截到 4096 字符。代码写明这段摘要不拼进当前消息正文。

`_resolve_references` 只在 `status=="unresolved"` 且结构、序号、发送者、时间都满足时，按同表、同发送者、同时间、可信 `dwMsgSeq` 查找。唯一命中：`status=resolved`，`message_id` 和顶层 `reply_to_message_id` 都设为被引行 id。查找状态写在 `native_reference.lookup_status`（`unique_match`、`multiple_matches`、`no_match`、`budget_exhausted`、`recipient_mismatch`、`candidate_limit` 或错误原因）。注释写明：不做图片 IO，不递归解引用，不猜正文。

因此当前线上引文没有这些东西：

- 没有引文正文 `raw_text`。被引消息自己的 `raw_text` 不会复制过来。仅有的文本是可选的 `reply_reference.text` / `native_reference.text`，且只是 SourceMsg 文本摘要，最长 4096。纯图片引用通常没有这段文本。
- 没有引用图片。`reply_reference` 下没有 `original_images` 或图片指针。
- 没有被引消息的识别结果。解析器不会读取被引行的 `engine_result`。

接收端归一化时：`reply_to_message_id` 为真才转成去掉空白的字符串；`reply_reference` 只要不是 `null` 就原样挂上。资金会话选业务日时，只用 `reply_to_message_id`，没有则用 `reply_reference.message_id`，到历史 state 的 `seen_message_ids` 或 `sources` 里找日期。不用引文正文，也不用引文图片。

### 2.3 传给 Dify 的 inputs

`LiveDify118Client` 继承 `DifyContextClient.parse`，没有改 inputs。`parse_message` 调用时不传 `master_data`。

`POST /v1/workflows/run` 的 `inputs`：

- `message_json`：归一化后的当前消息 JSON。含当前 `raw_text`、`content_type`，以及若有则含 `reply_to_message_id`、`reply_reference`、`images_present`、`ocr_output`。不含 `original_images`。
- `state_json`：上一状态；空则 `{}`。
- `history_json`：最近最多 16 条历史。每条只有 `message_id`、`source_account_id`、`conversation_id`、`conversation_type`、`sender_id`、`message_direction`、`message_time`、`content_type`、`raw_text`、`source_text_complete`。没有引文，没有图片。
- `images`：当前消息可用原图上传后的文件列表。每项是 `{"type":"image","transfer_method":"local_file","upload_file_id":"<Dify 文件 id>"}`。上传走 `POST /files/upload`，字节原样，只接受 PNG / JPEG / WEBP / GIF。这是 Dify 文件引用，不是请求字段 `images`。没有可用原图时是 `[]`。
- `master_data_json`：这条调用不传。

被引消息的图片不会进入 `images`。被引消息的识别结果不会进入 `message_json`。

### 2.4 落库与只留在内存

归一化消息写入 `hx_messages` 时，`record_turn_and_outbox` 先删掉键 `original_images` 再写入 `message_json`。图片字节因此不进 `hx_messages`。当前消息能留下的图片信息只有列 `content_type`（可为 `image`/`mixed`）以及 `message_json` 里的布尔 `images_present`。`ocr_output` 若请求带了，只在 `message_json` 里。

`reply_to_message_id` 和整个 `reply_reference` 若挂在归一化消息上，会进 `message_json`，并参与 `immutable_sha256`（一起哈希的还有 `message_id`、`conversation_id`、`source_account_id`、`sender_id`、`message_direction`、`message_time`、`raw_text`）。表上没有这两列。`hx_sessions.history_json` / `histories_by_date_json` 使用的历史项不含引文和图片。

同一 `message_key`（`domain|session_id|session_epoch|message_id`）再次 upsert 时，更新列只有 `turn_no`、`processing_status`、`execution_engine`、`elapsed_ms`、`ui_view_json`、`engine_result_json`。`message_json`、`raw_text`、`content_type`、`immutable_sha256` 保持第一次插入的值。

`hx_qidian_messages.dispatch_json`：异步入队时暂存完整 dispatch，其中有 `original_images` 和引文字段。同步路径写入 `NULL`。异步解析成功后把 `dispatch_json` 置 `NULL`。失败重试期间保留；达到失败上限只改 `status=failed`，不主动清空。这不是图片或引文的正式存储。

进程内存：会话 `turns` 里的 `message` 是归一化对象（有引文、无图片字节）；企点批次 LRU 只存 payload SHA-256 和 message SHA-256。另外每次解析成功会往 `sessions_journal.jsonl` 追加一行，`message` 同样是归一化对象。下游 `hx_downstream_outbox.payload_json` 是识别结果路由报文，不含原图，也不含 `reply_reference`。

`huaxia/context_store.py` 有 `attachments` 表，但 `msg_receiver_service.py` 不调用它。统一库没有这张表。

## 3. 各 POST 接口

图片和引文的结构以第 2 节为准。下面只写该接口收不收、写不写。

### 3.1 `POST /v1/integrations/webhook/messages`

- 认证：配置了 `UPSTREAM_WEBHOOK_SECRET` 时不检查 Bearer，改为校验 `X-Huaxia-Timestamp` 与 `X-Huaxia-Signature`（`sha256=` + HMAC-SHA256，消息为 `时间戳 + "." + 原始 body`，时间窗 300 秒）。失败 401，`error` 为 `WEBHOOK_SIGNATURE_MISSING`、`WEBHOOK_TIMESTAMP_INVALID`、`WEBHOOK_TIMESTAMP_EXPIRED`、`WEBHOOK_SIGNATURE_MISMATCH`。未配置 secret 时走第 1 节的通用认证，不验签。
- Content-Type：JSON 对象。
- 查询参数 `mode`，或 body `ingest_mode`，缺省 `sync`。只允许 `sync` / `async`，否则 422 `WEBHOOK_INGEST_MODE_INVALID`。
- 两种体：带 `messages` 数组则批量；不带则把整个 body 当成一条消息。`messages` 为空或项不是对象：422 `WEBHOOK_MESSAGES_EMPTY` 或 `INVALID_MESSAGE_AT_<n>`。
- 可选：`source_id`（缺省 `webhook-external`）、`domain`、`batch_id`（仅异步，缺省随机，再 SHA-256 取前 32 位十六进制）。
- 单条字段走 `normalize_inbound_message`。可选：`domain`（`spot_bond`|`money_market`，缺省按席位路由，再缺省 `spot_bond`）、`session_id` 或 `conversation_id`（都空则用我方与对手方拼会话 id）、`our_party` / `source_account_id`、`counterparty` / `counterparty_name`、`role` / `message_role` / `message_direction`、`content_type`、`raw_text` 或 `content`、`original_images`、`images_present`、`ocr_output`、`reply_to_message_id`、`reply_reference`、`source_sequence`（仅 int）、`source_text_complete`（仅 bool）、`message_id`、`message_time`、`sender_id`、`conversation_type`。`message_id` 空则生成 `{domain}-{12位hex}`。
- 图片、引文：收。规则见第 2 节。本接口不按企点批次做 sha256/size 强校验。
- 成功：同步单条 200，体为 `parse_message` 的 turn：`turn_no`、`domain`、`session_id`、`execution_engine`、`message`、`ui_view`、`downstream_deliveries`、`engine_result`。同步多条 200，体为 `parse_batch`：`total_messages`、`total_sessions`、`elapsed_seconds`、`concurrency_audit`、`results`。异步 202：`accepted`、`ingest_mode=async`、`source_id`、`batch_id`、`queued_messages`。
- 错误：401；422 `ASYNC_INGEST_REQUIRES_DATABASE`（异步且无库）；409 `StorageConflictError` 文本（`BATCH_ID_CONFLICT` 或 `MESSAGE_ID_CONTENT_CONFLICT`）；归一化失败 422。
- 落库：同步解析成功写 `hx_sessions`、`hx_messages`、可能的 `hx_inquiries` / `hx_inquiry_revisions`、`hx_downstream_outbox`，并追加 journal。`message_json` 含引文对象，不含图片字节。异步另写 `hx_qidian_batches` 与 `hx_qidian_messages`（含 `dispatch_json`，成功消费后清空）。无库时只有内存会话和 journal。

### 3.2 `POST /v1/qidian/batches`

- 认证：通用认证，并允许席位密钥。席位密钥绑定的 `source_id` 必须等于 body `source_id`，否则 422 `QIDIAN_SOURCE_MISMATCH`。
- Content-Type：JSON。`windows_reader` 实际发送 `application/json` + Bearer。
- 查询参数 `mode` 优先于 body `ingest_mode`，再优先于环境 `QIDIAN_INGEST_MODE`，缺省 `sync`。
- 必填：`protocol` 必须是 `huaxia.qidian.v1`；`source_id` 非空字符串且长度 ≤255；`batch_id` 为 32 位小写十六进制；`status` 对象；`messages` 数组且长度 ≤100（允许空数组，采集端用心跳空批）。
- `status` 必填键：`client_running`、`logged_in`、`online`（bool 或 null）、`account_id`（非空字符串或 null）、`capture_status`（`[a-z][a-z0-9_]{0,63}`）、`observed_at`（带 UTC 偏移 0 的 ISO 时间）。采集端还会多带 `source_mode`，快照模式还有 `source_account_id`，以及可能的 `presence_evidence`、`error_code`。这些额外键会整份进 `status_json`。
- 每条消息必填字符串：`message_id`、`conversation_id`、`source_account_id`、`sender_id`、`message_time`（必须含日期时间分隔且带时区）。`message_direction` 只能是 `sent` 或 `received`。`raw_text` 必须是字符串且长度 ≤16000（允许空串）。`source_text_complete` 必须是 bool。
- 可选：`conversation_type`（缺省 `single`；`single`/`private` 落成 `single`，`group` 落成 `group`）、`source_sequence`（int，范围 int64）、`content_type`（缺省 `text`）、`original_images`（缺省 `[]`）、`domain`、`reply_to_message_id`、`reply_reference`。`_wire` 还会带 `source`=`qidian_native` 和 `source_evidence`；归一化进 `hx_messages` 时这两个键被丢掉，只在异步 `dispatch_json` 里短暂存在。
- 采集端实际顶层键只有 `protocol`、`source_id`、`batch_id`、`status`、`messages`。不带 `ingest_mode`。会话 id 由服务端设为 `{source_account_id}-{conversation_id}`。域解析顺序：消息或 body 的 `domain`、库里该席位的默认域、席位/账号路由、`QIDIAN_DEFAULT_DOMAIN`，再缺省本入口的 `money_market`。
- 图片、引文：收，强校验见第 2.1、2.2 节。空正文且有效类型仍是 `text` 且没有图片时，不进入解析，只记企点账本。
- 成功 200：`protocol`、`source_id`、`batch_id`、`accepted: true`，响应头 `X-Huaxia-Batch-ID` 等于 `batch_id`。异步多 `ingest_mode:"async"` 和 `queued_messages`。相同 `(source_id,batch_id)` 且整包哈希相同视为重复，同样 200。
- 错误 422：`QIDIAN_SOURCE_MISMATCH`、`BATCH_ID_INVALID`、`CLIENT_STATUS_INVALID`、`CLIENT_ACCOUNT_INVALID`、`CAPTURE_STATUS_INVALID`、`OBSERVED_AT_INVALID`、`QIDIAN_BATCH_SIZE_INVALID`、`MESSAGE_OBJECT_REQUIRED`、`*_REQUIRED`、`CONVERSATION_TYPE_INVALID`、`MESSAGE_TIME_INVALID`、`MESSAGE_DIRECTION_INVALID`、`RAW_TEXT_INVALID`、`SOURCE_QUALITY_NOT_BOOLEAN`、`SOURCE_SEQUENCE_INVALID`、`MESSAGE_CONTENT_TYPE_INVALID`、图片四个错误码、`QIDIAN_INGEST_MODE_INVALID`、`ASYNC_INGEST_REQUIRES_DATABASE`。409：`BATCH_ID_CONFLICT`、`MESSAGE_ID_CONTENT_CONFLICT`（同批或历史 `message_id` 的不可变哈希不同）。
- 落库：有库时写 `hx_qidian_batches`、`hx_qidian_messages`、`hx_collector_sources`（心跳与 `status_json`）。同步的 `dispatch_json` 为 NULL；会解析的消息再按 3.1 的解析落库写入 `hx_messages` 等。无库时批次与消息哈希只在内存 LRU，解析结果只在内存会话和 journal。图片字节不进 `hx_messages`。引文对象在解析后的 `message_json` 里。

### 3.3 `POST /v1/messages/parse`

- 认证：通用。Content-Type：JSON。
- 无单独必填键。空正文且不是图片消息时 422 `MESSAGE_CONTENT_EMPTY`。`domain` 非法 422 `UNSUPPORTED_DOMAIN:<domain>`。`content_type` 非法 422 `MESSAGE_CONTENT_TYPE_INVALID:<值>`。
- 字段与 3.1 的单条相同。
- 图片、引文：收。图片字节只在全部 `available` 且 base64 合法时上传 Dify；任一不可用则整组不上传。引文原样进归一化消息。
- 成功 200：turn 对象，字段同 3.1 同步单条。
- 落库：同 3.1 同步解析。无库则内存 + journal。

### 3.4 `POST /v1/sessions/batch-parse`

- 认证：通用。Content-Type：JSON。
- 必填：`messages` 为非空数组，项必须是对象，否则 422 `BATCH_MESSAGES_EMPTY` 或 `INVALID_MESSAGE_AT_<n>`。
- 可选：`domain`（缺省 `spot_bond`，可被每条覆盖）、`session_id`（仅当该条没有 `session_id` 和 `conversation_id` 时填上）、`reset_before`（bool，缺省 false；为真时先重置涉及的会话）。
- 每条其余字段同 3.3。
- 图片、引文：每条都可以带，处理同 3.3。
- 成功 200：`total_messages`、`total_sessions`、`elapsed_seconds`、`concurrency_audit`（`max_workers`、`peak_parallel_sessions`、`max_intra_session_concurrency`、`intra_session_violations`）、`results`（每条一个 turn）。
- 落库：每条成功解析都走 `parse_message` 的写库。`reset_before` 为真时先按 3.8 重置。

### 3.5 `POST /v1/imports/parse-text`

- 认证：通用。Content-Type：JSON。
- 可选：`text`（缺省 `""`）。空文本 422 `EMPTY_IMPORT_TEXT`。无有效行 422，文本为「未识别到有效语料行…」。
- 格式：首行含 Tab 则按 TSV，否则 CSV。每行四列：消息角色、我方、对方、消息内容。表头行跳过。只有两列时补成「角色、我方交易员、对手方、内容」。产出消息只有 `role`、`our_party`、`counterparty`、`session_id`（`{我方}-{对方}`）、`raw_text`。
- 图片、引文：不解析这两类字段。
- 成功 200：`{"messages":[...],"count":<n>}`。不写库，不进会话内存。

### 3.6 `POST /v1/imports/batch-text`

- 认证、体与 3.5 相同。可选 `domain`（缺省 `spot_bond`）、`reset_before`（缺省 true）。
- 图片、引文：导入行产生不了这两类字段。
- 成功 200：`parse_batch` 结果。落库同 3.4，消息只有文本。

### 3.7 `POST /v1/imports/parse-file` 与 `POST /v1/imports/batch-file`

- 认证：通用。
- Content-Type：原始字节，不按 JSON 解析。`Content-Length` 规则同 JSON，不允许空。
- 查询参数：`filename`（缺省空）。`.xlsx` 或文件头 `PK\x03\x04` 当 xlsx，否则按 `utf-8-sig`、`gb18030`、`utf-8` 解成 3.5 的表格。解不出 422「无法解码导入文件…」。
- `batch-file` 另有查询参数 `domain`（缺省 `spot_bond`）、`reset`（缺省 `1`，只有 `'1'` 为真）。
- 图片、引文：表格只有四列文本，没有这两类字段。
- 成功：`parse-file` 200 `{"messages","count"}`，不写库。`batch-file` 200 为 `parse_batch` 结果，落库同 3.4。

### 3.8 `POST /v1/sessions/reset`

- 认证：通用。Content-Type：JSON。
- 可选：`domain`（缺省 `spot_bond`）、`session_id`（缺省 `""`）、`purge`（缺省 false）。
- 图片、引文：不接收。
- 成功 200：`reset`、`purged`、`existed`、`domain`、`session_id`。
- 落库：`purge=false` 时更新 `hx_sessions` 的 `session_epoch`、把 version/turns 清零、`state_json` 置空、历史 JSON 置空数组或空对象。旧 `hx_messages` 行仍在，只是新 epoch 不再加载它们。`purge=true` 删除该会话的 `hx_messages`、`hx_inquiries`、`hx_inquiry_revisions`、`hx_sessions`。不删企点账本和 outbox。无库时只改内存会话。

### 3.9 `POST /v1/presets/run`

- 认证：通用。Content-Type：JSON。
- 必填：`preset_id` 字符串，必须在内置语料目录里。未知 404 `UNKNOWN_PRESET:<id>`。
- 预设消息只有 `role`、`our_party`、`counterparty`、`session_id`、`raw_text`。服务端用预设自带的 domain，并 `reset_before=true` 后 `parse_batch`。
- 图片、引文：预设不带。
- 成功 200：`domain`、`preset_id`、`batch`（`parse_batch` 结果）。落库同 3.4。

### 3.10 `POST /v1/qidian/sources/routing`

- 认证：通用。不接受席位密钥单独放行（不在 `allow_source_token` 名单里）。Content-Type：JSON。
- 全部可选：`source_domains`（对象，值为 `spot_bond`|`money_market`，空值删除该席位映射）、`account_domains`（同样）、`default_domain`（这两个域之一）、`qidian_ingest_mode`（`sync`|`async`，空则不改）。非法域 422 `UNSUPPORTED_DOMAIN:<值>`，非法模式 422 `QIDIAN_INGEST_MODE_INVALID`。
- 图片、引文：不接收。
- 成功 200：`updated`、`qidian_ingest_mode`、`routing`。
- 落库：有库时 `hx_runtime_configs.config_key='source_routing'`。`source_domains` 里每个席位还 `upsert` `hx_collector_sources.default_domain`。无库时只改进程内路由。

### 3.11 `POST /v1/deliveries/drain`

- 认证：通用。Content-Type：JSON，允许空 body，空则当 `{}`。
- 可选：`max_items`（缺省 100，`int(...)`）。
- 图片、引文：不接收。
- 成功 200：`drained`（本次投递条数）、`stats`（下游端点与计数）。
- 落库：重试已有 `hx_downstream_outbox` 行并回写状态。不新建消息。无库时只扫内存审计队列。

### 3.12 `POST /v1/qidian/drain`

- 认证与空 body 规则同 3.11。可选 `max_items`（缺省 200）。
- 图片、引文：不在本请求里。它会把已排队消息的 `dispatch_json` 拿出来再走 `parse_message`，因此队列里若还有图片和引文，按第 2 节处理，成功后清空 `dispatch_json`。
- 成功 200：`parsed`、`outbox_retried`。
- 落库：消费 `hx_qidian_messages` 队列，解析成功再写 `hx_messages` 等，并重试 outbox。无库时解析队列无数据可取。

### 3.13 `POST /v1/deliveries/{delivery_id}/retry`

- 认证：通用。`delivery_id` 取路径中间段，URL 解码。允许空 JSON body，body 字段不使用。
- 图片、引文：不接收。
- 成功 200：`retried: true`，`delivery` 为投递记录（去掉内部 `raw_target_url`）。库中不存在且内存审计也没有：404 `DELIVERY_NOT_FOUND`。
- 落库：把该 `hx_downstream_outbox` 行标成可重推再投递，回写 `status`、`attempts`、`payload_json`、`ack_json` 等。无库时只重推内存审计里的那条。

### 3.14 `POST /v1/downstream/config`

- 认证：通用。Content-Type：JSON。
- 全部可选，出现才更新，空串清成未配置：`inquiry_url`、`deal_url`、`batch_quote_url`、`money_result_url`。非法 URL 422（`validate_outbound_http_url` 抛出的文本）。
- 图片、引文：不接收。
- 成功 200：`updated: true`，`endpoints` 为当前四路 URL。
- 落库：有库时 `hx_runtime_configs.config_key='downstream_endpoints'`。同时改进程内推送端点。

### 3.15 `POST /v1/workflows/config`

- 认证：通用。Content-Type：JSON。
- 全部可选：`engine_mode`（`auto`|`dify`|`dsl`，`local` 记为 `dsl`；其他值忽略并保留原值）、`workflows.spot_bond` 与 `workflows.money_market` 对象、`persist_env`（真且进程有 env 文件路径时回写 env）。
- 每个 workflow 对象可选：`mode`、`api_key`（空串清空；含 `...` 或以 `***` 结尾的掩码忽略）、`base_url`、`workflow_name`、`dsl_path`、`timeout`（最小 5 秒）。`base_url` 换了主机且这次没给真实新 key 时，旧 key 会被清空。`dify` 模式但没有 URL+Key：422 `DIFY_MODE_REQUIRES_URL_AND_KEY:<domain>`。
- 图片、引文：不接收。
- 成功 200：`updated: true` 加上配置快照（`engine_mode`、`env_file`、`workflows`、`spot_downstream_endpoints`）。快照里的 key 是掩码。
- 落库：有库时 `hx_runtime_configs.config_key='workflows_meta'`，只存 `engine_mode`、`spot_mode`、`money_mode`、`updated_at`。URL 和 Key 的完整值在 `persist_env` 为真时写入 env 文件，不进该 JSON。无库时只改进程内配置。

### 3.16 `POST /v1/workflows/probe`

- 认证：通用。Content-Type：JSON。
- 可选：`domain`（缺省 `spot_bond`，只能是两个域）、`base_url`、`api_key`、`workflow_name`。探测新主机且没带真实新 key：422 `DIFY_PROBE_NEW_HOST_REQUIRES_API_KEY`。
- 图片、引文：不接收。
- 成功 200：未配置 URL+Key 时 `domain`、`dify_http_configured: false`、`dsl_ready`、`message`、`dsl`。已配置时为 Dify `GET /info` 的结果再加 `domain`、`dify_http_configured: true`、`dsl`，以及 `ok`、`base_url`、`expected_workflow_name`、`actual_workflow_name`、`name_matched`、`info`。
- 落库：不写。Dify 不可达时 500。

### 3.17 `POST /v1/entities/fuzzy-match`

- 认证：通用，并允许席位密钥。Content-Type：JSON。
- 必填：`text`，非空字符串，长度 ≤4000，不能含 C0 控制符（允许 Tab/换行）。否则 422 `MATCH_TEXT_INVALID` 或 `MATCH_TEXT_CONTROL_CHARS_INVALID`。body 不是对象时函数会抛 `MATCH_BODY_INVALID`，但路由层已经保证是对象。
- 可选：`entity_types`（字符串、逗号分隔字符串，或列表；空、`auto`、`all`、`全部` 表示四类全开）。合法值及别名：`institution`/`org`/`机构`，`bond`/`债券`，`plan`/`asset_plan`/`资管计划`/`资管`，`product`/`prod`/`产品`。非法 422 `MATCH_TYPES_INVALID`、`MATCH_TYPE_INVALID:<值>`、`ENTITY_TYPE_NOT_ENABLED:<值>`。`size` 为正整数或数字字符串，上限 100，缺省 50。非法 422 `MATCH_SIZE_INVALID`。
- 图片、引文：不接收。
- 成功 200：`protocol=huaxia.entity-fuzzy.v1`，以及 `driver`、`es_index`、`enabled_types`、`searched_types`、`tokens`、`matches`、`grouped_matches`、`match_count`、`truncated`、`elapsed_ms`、`score_semantics`。
- 落库：不写消息表。检索用内存倒排或远端 ES。

### 3.18 `POST /v1/entities/es-sync-upload`

- 认证：通用。不按 JSON 解析。
- Content-Type：原始字节。查询参数：`filename`（缺省 `upload.zip`）、`replace_type`（缺省 `1`，仅 `'0'` 为假）、`push_remote`（缺省 `1`，仅 `'0'` 为假）、`ok_present`（缺省 `0`，仅 `'1'` 为真；只在非 zip 时写入该项）。zip 判定：文件名以 `.zip` 结尾或文件头 `PK\x03\x04`。
- 图片、引文：不接收。这是实体主数据文件，不是聊天图片。
- 成功 200：`sync_files_payload` 的结果，含 `es_index`、`files_synced`、`ok_markers_seen`、`total_indexed`、`total_rejected`、`files`、`remote_es`、`elapsed_ms`、`counts_by_type`。无有效 txt：422 `NO_VALID_SYNC_TXT_FILES_IN_UPLOAD`。
- 落库：更新进程内实体索引；`push_remote` 为真时推远端 ES。不写 `hx_messages`。

### 3.19 `POST /v1/entities/es-sync`

- 认证：通用。Content-Type：JSON。
- 三选一，按代码分支顺序：
  1. `files` 为非空数组：每项 `filename`、`content`（字符串或由上传路径传入的字节）、可选 `encoding:"base64"`。`replace_type` 缺省 true，`push_remote` 缺省 true。
  2. `mode:"samples"`：同步仓库 `datasets/es_sync_samples`。可选 `push_remote`（缺省 true）。
  3. 否则按目录：可选 `sync_dir`（空则用服务已配置目录；含 NUL/CR/LF 为 422 `ES_SYNC_DIR_FORBIDDEN`）、`sync_date`、`push_remote`（缺省 true）。
- 可选 `require_ok_file`：body 里有且非 null 时用该布尔，否则用服务当前配置。
- 图片、引文：不接收。
- 成功 200：目录或 samples 走 `sync_from_directory` 的返回；`files` 分支返回与 3.18 相同的同步摘要。
- 落库：同 3.18，不写消息表。

### 3.20 `POST /v1/entities/es-config`

- 认证：通用。Content-Type：JSON。
- 全部可选：`es_base_url`、`es_index`、`es_api_key`（掩码规则同 workflow key；换主机且没给真实新 key 会清空旧 key）、`sync_dir`、`sync_schedule`、`require_ok_file`、`persist_env`（真且有 env 文件时回写 `ES_SYNC_DIR`、`ES_SYNC_SCHEDULE`、`ES_SYNC_REQUIRE_OK`、`ES_BASE_URL`、`ES_INDEX`、`ES_API_KEY`）。
- 图片、引文：不接收。
- 成功 200：`updated: true` 加上 `status_snapshot()`。
- 落库：配置在进程内。`persist_env` 写 env 文件。本接口不调用 `save_config`，不写 `hx_runtime_configs`。

## 4. 持久化缺口

要让「引文正文、引文图片指针、引文识别结果」随当前消息一起落在 SQLite/MySQL，现有统一表不够。下面只列现状缺什么。

`hx_messages` 已有列是当前消息的 `raw_text`、`content_type`、`message_json`、`ui_view_json`、`engine_result_json`。没有引文专用列。

- 引文正文：没有 `reply_raw_text` 这类列，也没有引文表。被引消息的正文不会复制进当前行。唯一可能留下的文本是客户端自己放进 `message_json.reply_reference.text` 的摘要；企点采集端该字段不是被引行的 `raw_text`，只是 SourceMsg 文本片段，最长 4096，纯图片引用通常没有。`history_json` 也不保存 `reply_reference`。
- 引文图片指针：没有图片表，也没有 `sha256` / `size_bytes` / `status` / 存储位置列。`original_images` 在写入 `message_json` 前被删除。`reply_reference` 协议里没有图片列表；`opaque_fields` 只是字段 7/8/9/11 的长度和 SHA-256，不是被引图片指针。`hx_qidian_messages.dispatch_json` 在异步成功后被清空，同步写入的就是 NULL，不能当作指针库。被引消息自己的原图同样不会留在它的 `hx_messages` 行里，所以即使以后只存一个 `reply_to_message_id`，也指不到图片。
- 引文识别结果：没有列或表把当前 `message_id` 联到被引消息的 `engine_result_json` / `ui_view_json` / `processing_status`。当前行的 `engine_result_json` 只是本条消息的识别结果。解析时不会按 `reply_to_message_id` 去读被引行。被引消息若从未入库，连可指向的识别结果都不存在。
- `reply_to_message_id` 本身也不是列。它只在第一次插入的 `message_json` 里。同一 `message_key` 再次解析不会更新 `message_json`。会话历史 JSON 不带它。幂等哈希含有它，但哈希不是可查询的引文正文或识别结果。

统一 schema 的九张表（`hx_sessions`、`hx_messages`、`hx_inquiries`、`hx_inquiry_revisions`、`hx_qidian_batches`、`hx_qidian_messages`、`hx_collector_sources`、`hx_downstream_outbox`、`hx_runtime_configs`）都没有引文正文列、引文图片指针列，也没有「当前消息 → 被引消息识别结果」的关联表。
