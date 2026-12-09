# 采集、接收与投递协议 v1

采集程序从已授权的消息来源取得新增事件并写入待发队列，再主动向 RECEIVER_URL 发送 HTTP POST。公网地址使用 HTTPS 和精确路径 `/v1/qidian/batches`，Content-Type 为 application/json。认证需要来源专用 Bearer 密钥以及该来源登记的 TLS 客户端证书。每台终端有独立稳定的 source_id。批次重发时保持相同的 batch_id 和正文。

sent、received 对应企点会话的两个方向，两种事件都由采集端向接收端上送。独立华夏纯企点工作台 1.0.0 只提供客户端交互；已授权的 QTrade/redroid 桥接程序是已有的 POST 实现。普通企点账号的独立事件接入仍需确认应用层数据来源。

公网网关根据已验证客户端证书的签发者及序列号确定已登记的来源，重建 `X-Huaxia-Verified-Source`，后端核对它与 Bearer 所属来源、批次 source_id 一致。私网 ACL 应保证公网只能经该网关访问。对照 `ingress/README.md` 和 `ingress/上线验收.md` 配置、验收。

| 批次字段 | 约定 |
|---|---|
| protocol | 固定 huaxia.qidian.v1 |
| source_id / batch_id | 已配置的来源标识、32 位小写十六进制 UUID |
| status | client_running、logged_in、online 分别表示客户端运行、账号登录、在线，可为 true、false、null；account_id 表示已确认账号，无证据为 null；observed_at 为带时区的 UTC 时间，capture_status 为机器可读状态 |
| messages | 按源顺序排列的数组。空数组用于心跳。sent 和 received 均为企点中已发生的消息 |
| 消息身份 | message_id、source_account_id、conversation_id、sender_id；原生消息序号 source_sequence，时间 message_time 带时区 |
| 内容和来源 | raw_text、message_direction、content_type、source_text_complete、original_images。已解析的同一来源引用可含 reply_to_message_id、reply_reference |
| 原始图片 | 可用项含 status=available、size_bytes、sha256、data_base64。接收端核对长度和 SHA-256 后上传原字节；不可用项带缺失状态 |

接收端对整批成功写入 MySQL 后返回 HTTP 200，响应带 protocol=huaxia.qidian.v1、相同 source_id、相同 batch_id、accepted=true；响应头 X-Huaxia-Batch-ID 用于关联公网网关审计记录。发送端只在回执四项匹配后清除待发批次。相同批次和内容可重复确认；同一批次标识与不同正文冲突，返回 409。接收回执只表示该批已持久化。

解析端使用 Dify 应用 Key 请求 GET /info，核对环境变量中的已发布应用名称，再通过 /files/upload 和 /workflows/run 调用上下文工作流。工作流返回值、版本、消息身份通过校验后，解析结果和待投递记录在同一事务提交。

模糊匹配单独使用 POST /v1/entities/fuzzy-match，Authorization 与批次入口相同。请求 JSON 含 entity_types（一至多个类型）和 text（待识别原文）。响应 protocol=huaxia.entity-fuzzy.v1，matches 为数组。同一原文片段命中多个指定类型时，每个类型各占一项。精确匹配覆盖全称、简称/别名和代码，任一字段与原文完全一致即返回。代码没有完全一致的值时，再按连续包含匹配，等同 LIKE '%代码%'：1121 可命中 111211、11211、11121，不能命中 1211；已有完全一致的代码时不再返回仅包含它的其他代码。名称都未精确命中时，全称和简称按错字模糊匹配，供 OCR 使用：五个字以内 1 个错字，更长 2 个。代码不做编辑距离模糊。match_stage 为 exact、contains 或 fuzzy。每项含 entity_type、原文 text、start、end。start 为包含下标，end 为不包含下标，均按 Unicode 码位。未配置 Elasticsearch 时该接口返回 503，批次接收不受影响。

下游接收 POST 至 DOWNSTREAM_URL，Authorization 为 Bearer 加下游专用密钥，请求头 Idempotency-Key 等于正文的 delivery_id。正文为 JSON 对象，包括 protocol=huaxia.results.v1、delivery_id、message_id、result。下游以 delivery_id 建唯一约束，提交成功后返回 HTTP 2xx 和 JSON 对象，含相同 delivery_id 和布尔 accepted=true。下游超时、拒绝或回执不匹配时使用同一 delivery_id 重试。若下游已处理但回执丢失，应读取既有处理结果并返回同一回执。
