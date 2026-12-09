# 企点消息公网入口

公网只提供 `POST https://receiver.bank.example/v1/qidian/batches`。交易员侧的消息发送程序调用该地址；官方企点 APK 的安装和登录不会自动创建发送程序。采集来源、投递契约及现场授权应先核对。批次回执、解析结果和下游回执的区别见包根目录的 `protocol.md`。

## 部署位置

在行方 DMZ 专用 HTTPS 监听上启用 `huaxia-receiver.conf`。这是 Nginx `http {}` 下的配置片段，包含该监听的默认虚拟主机。使用已有统一网关时，将相同路由和认证策略加到分配给本服务的域名，避免与共享监听重复声明 default_server。示例的两个域名需要用行方证书覆盖的实际名称替换。

| 通路 | 配置 |
|---|---|
| 交易员端 → DMZ | 只开 TCP 443。发送端填写完整 HTTPS 收件地址、来源标识、来源专用 Bearer 密钥及其客户端证书与私钥。证书路径使用 `RECEIVER_CLIENT_CERT`、`RECEIVER_CLIENT_KEY`，私有服务端 CA 使用 `HTTP_CA_FILE`。 |
| DMZ → message_receiver | 示例上游为 127.0.0.1:8443。分机时改成指定私网节点；防火墙只允许 DMZ 网关及获准的行内调用方访问该端口。接收端设置 `QIDIAN_LISTEN_HOST`、`QIDIAN_LISTEN_PORT`、`QIDIAN_TLS_CERT`、`QIDIAN_TLS_KEY`。私网证书 SAN 须匹配 `proxy_ssl_name`。 |
| 其余行内服务 | MySQL、Elasticsearch、Dify、下游以及模糊匹配接口保留在行内。公网路由表仅登记上述批次入口。当前模板假设本 Nginx 终止交易员端 TLS；前置负载均衡器如也终止 TLS，需由能实际核验终端证书的可信网关执行同等来源绑定。 |

## 发证和来源绑定

1. 把公网服务证书链和私钥、签发采集端证书的专属 CA、用于验证私网接收端的 CA 放在配置指定的 PKI 位置。私钥仅供对应服务账号读取。每个来源独立持有客户端证书、私钥和 Bearer 密钥。
2. 将 `client-sources.map.example` 复制为 `/etc/nginx/huaxia/client-sources.map`。按客户端证书签发者 DN 和完整十六进制序列号登记其来源 ID，可用 `openssl x509 -in collector.pem -noout -issuer -nameopt RFC2253 -serial` 核对。来源使用不含空格的 ASCII 标识，并在接收端配置完全相同的 ID。初始空表拒绝所有来源。
3. 网关将已验证证书的来源写入 `X-Huaxia-Verified-Source`，转发来源 Bearer 和 JSON 正文。接收端校验网关来源、Bearer 的登记来源和正文 source_id 三者一致。网关会重建该头，后端端口必须隔离，防止绕过网关策略。
4. 证书续期时可将新旧序列号短时映射至同一来源，再移除旧条目。下线或丢失设备时移除该条目、按行方 PKI 流程吊销证书并轮换其 Bearer；用新建 TLS 连接复验。配置校验通过后，再按网关变更流程生效。

## 流量和审计

每个来源默认 10 请求/秒、突发 10、并发 3；专用域名并发总量 24。这些是初始网关参数，现场按终端数、原图大小与接收能力联调。单批请求体上限 64 MiB，要求 Content-Length；接收端 MySQL 的 max_allowed_packet 应包含编码及 SQL 额外开销。发送端对短时限流、暂时不可达和丢失回执重试原批次，只有取得匹配的持久化回执才清除本地待发数据。

专用访问日志仅含时间、网关 request_id、对端 IP、登记来源、状态码、字节数、时延和成功入库的批次 ID。单独保护日志的权限、保留期和归档；上一跳地址若为负载均衡器，应使用行方提供的可信连接信息。示例使用单独、限权的严重故障日志（crit）并关闭代理缓冲。投产前接入行方 TLS 层握手拒绝计数、证书过期和上游健康告警；发生在 HTTP 之前的 TLS 失败可能没有访问日志。对外报送故障日志先脱敏，禁止开启生产 debug 或请求体抓取。禁止网关、WAF 或旁路调试设备留存聊天正文、原图、完整请求头、密钥或证书私钥。

## 上线核验

用行方授权的测试来源验证：正常心跳和一收一发的批次均在 MySQL 持久化后回执，回执丢失后原批次重投只入库一次；核对正确证书与密钥、未登记证书、来源不匹配、证书轮换、限流及后端不可用等情况。核验公网只能到达指定路径，并核对外层审计 request_id 与接收批次。上线前由行方完成适用等保工作的确认及有书面范围的安全测试与复测。本包提供配置示例，不附行方证书、备案材料、等保测评报告或第三方渗透报告。

配置语义见 [Nginx TLS 官方文档](https://nginx.org/en/docs/http/ngx_http_ssl_module.html)、[反向代理官方文档](https://nginx.org/en/docs/http/ngx_http_proxy_module.html)。
