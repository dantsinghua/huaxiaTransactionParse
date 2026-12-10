# dify-test 直连验证（不经 shim）

> 结论：**可以直连。** 从 Windows 主机、WSL、本地 Dify api 容器三处直接调用 `https://dify-test.frontnode.net/v1` 都能连通：TLS 证书由公共 CA 签发，校验通过，不需要代理，也不需要 shim。服务端版本为 **Dify 0.15.3**（响应头 `X-Version`），和本地 Dify 同版本，所以 DSL 用 `0.1.5`。
> 测试日期 2026-12-10。被测对象是已发布的“LLM代理-给本地Dify”工作流（入参 `system_prompt`/`user_prompt`），全部使用最短提示词（“只回复数字1”/“1”）。总调用 164 次：模型运行 121 次，不触发模型的请求 43 次。

- 探测脚本：[difytest_direct_probe.py](../../scripts/difytest_direct_probe.py)（纯标准库；key 从环境变量、文件或 stdin 读取，或者在 Windows 上用 `wsl cat` 读进内存；不打印、不落盘）
- 原始数据：`outputs/difytest_direct/*.json`，汇总在 `outputs/difytest_direct/summary.json`（`python scripts/difytest_direct_probe.py --summarize outputs/difytest_direct`）
- 已用 key 文件做反查：输出目录、脚本和 DSL 里都没有出现 key 原文。

## 1. 可达性（DNS / 路由 / 代理 / TLS）

| 项 | Windows 主机 | WSL (Ubuntu-24.04) | Dify api 容器 `huaxia-collateral-20261116-api` |
|---|---|---|---|
| DNS | 172.16.18.43（hosts 文件固定） | 172.16.18.43（`/etc/hosts`，`generateHosts=false`） | 172.16.18.43（Docker 内置 DNS 127.0.0.11；公网 223.5.5.5 返回的也是这个内网地址） |
| 路由 | 走 OpenVPN 隧道（`172.16.18.0/25` → 10.98.24.1） | 同左（经 Windows） | 同左 |
| HTTP 代理 | 无（系统代理 `ProxyEnable=0`，WinHTTP 直连；urllib 没取到代理） | 无 | 无；有 `SSRF_PROXY_*` 环境变量，但它只给 Dify 自己的 HTTP 节点用，urllib 不会读取 |
| TLS | TLSv1.2，`ECDHE-RSA-AES256-GCM-SHA384`，没有 ALPN（HTTP/1.1） | 同左 | 同左 |
| 证书 | `*.frontnode.net`，RapidSSL TLS RSA CA G1（DigiCert），有效期到 2027-03-15，系统 CA 校验通过 | 同左 | 同左 |
| TCP 建连 / 完整握手 | 0.07–0.62 s / 0.36–1.9 s | 0.26–1.58 s / 1.09–4.69 s | 0.06–0.53 s / 0.27–1.99 s |

> [!IMPORTANT]
> 能直连有两个前提：**OpenVPN 已连上**，并且 **hosts 里有 `dify-test.frontnode.net → 172.16.18.43`**。Windows 的 hosts 里写了这一条，用来绕过 FlClash fake-IP 和 NRPT 把域名解析错。VPN 断开就无法直连，经 shim 也一样会断，因为 shim 本身也是直连 dify-test。经 VPN 的 RTT 波动比较大，单次 TCP+TLS 握手要 0.3–4.7 s，这是客户端延迟的主要来源，见 §3。

## 2. 接口与版本线索

| 请求 | 结果 |
|---|---|
| `GET /v1/info` | 200，`{"name":"LLM代理-给本地Dify","description":…,"tags":[]}`。返回的是 0.15 的字段集，没有 1.x 才有的 `mode`/`author_name` |
| `GET /v1/parameters` | 200，`user_input_form` 和 DSL 一致（两个 paragraph 加一个 file）；`system_parameters` 含 `image_file_size_limit=10`、`file_size_limit=15`、`workflow_file_upload_limit=10`（MB / 个） |
| 响应头 | 所有响应都带 `Server: nginx`、**`X-Version: 0.15.3`**、`X-Env: PRODUCTION`、`Access-Control-Allow-Origin: *`。**没有**任何限流头（`X-RateLimit-*`、`Retry-After`），也没有 request-id |
| `POST /v1/workflows/run` blocking | 200，顶层 `task_id/workflow_run_id/data`；`data` 含 `id, workflow_id, status, outputs, error, elapsed_time, total_tokens, total_steps, created_at, finished_at`。输出在 `data.outputs.text` |
| `POST /v1/workflows/run` streaming | SSE 事件依次为 `workflow_started → node_started/node_finished ×n → text_chunk ×n → workflow_finished`，长任务每 10 s 插一个 `ping`。`workflow_started.data` 含 `id, workflow_id, sequence_number, inputs, created_at`（0.15 格式） |

**DSL 版本结论**：dify-test 的版本是 0.15.3，对应 `CURRENT_DSL_VERSION = 0.1.5`。“LLM代理”工作流的 DSL 就是 0.1.5，已经在 dify-test 导入并发布成功，所以小流程的 DSL 也用 `version: 0.1.5`、`kind: app`，节点格式照抄代理 DSL。DSL 里不能出现 Dify 1.x 的 `dependencies` 段，provider 也不能写成 1.x 的插件形式（`langgenius/...`），校验脚本会拦下这两种写法。

## 3. 延迟

单位为秒。wall 是客户端从发出请求到读完响应的耗时；server 是 `data.elapsed_time`，即 dify-test 内部执行工作流的耗时。

| 环境 / 方式 | n | 成功 | wall p50 | wall p95 | wall max | server p50 | server p95 |
|---|---|---|---|---|---|---|---|
| Windows，blocking（每次新连接） | 8 | 8 | 2.61 | 4.55 | 4.81 | 0.49 | 0.62 |
| Windows，streaming（每次新连接） | 4 | 4 | 1.60 | 1.89 | 1.94 | 0.51 | 0.52 |
| WSL，blocking（第一轮） | 8 | **0** | — | — | — | — | — |
| WSL，blocking（重跑） | 8 | 8 | 2.12 | 3.79 | 4.43 | 0.48 | 0.79 |
| WSL，streaming | 4 | 4 | 1.18 | 2.43 | 2.64 | 0.63 | 1.85 |
| 容器，blocking | 8 | 8 | 2.20 | 3.32 | 3.56 | 0.49 | 0.55 |
| 容器，streaming | 4 | 4 | 2.10 | 3.42 | 3.64 | 0.49 | 0.51 |
| **Windows，长连接**（http.client 复用同一连接） | 5 | 5 | **0.60** | 0.68 | 0.70 | 0.47 | 0.48 |
| WSL，长连接 | 5 | 5 | 0.94 | 1.24 | 1.31 | — | — |
| 容器，长连接 | 5 | 5 | 0.91 | 1.32 | 1.41 | — | — |
| **经 shim**（WSL → :8099 → dify-test） | 3 | 3 | 2.24 | 2.99 | 3.07 | — | — |

要点：
1. **大部分耗时花在建连上，不在模型上。** 模型和工作流本身只要约 0.5 s，但 urllib 每次请求都带 `Connection: close`，经 VPN 重新做一次 TCP+TLS 握手就要 1–2 s。服务端是支持长连接的（`Connection: keep-alive`，复用 5 次都没有被断开）。复用连接后 p50 从 2.1–2.6 s 降到 0.6–0.9 s。**建议 `DifyFlowClient` 用连接池或长连接**（标准库 `http.client.HTTPSConnection` 按线程复用；连接断开后重建一次再重试），每个流程每个线程保持一条连接即可。
2. 第一轮 WSL blocking 8 次全部是 **HTTP 200 + `data.status=failed`**，错误是 `[openai_api_compatible] Error: API request failed with status code 500: <html>…Server Error (500)…`，`total_tokens=0`、`elapsed_time≈0.15 s`。这是 dify-test 背后的模型供应商在 08:40 前后短时故障，紧接着跑的 streaming 和重跑都正常，和客户端在哪个环境无关。dify-flows 也碰到了同样的情况（#15）。
3. streaming 的首个事件要等握手完成后才到达（1.2–2.1 s）。对于只输出几十个 token 的小流程，streaming 没有收益；**小流程用 blocking 加长连接即可**。

## 4. 并发（WSL，blocking，Barrier 同时起跑，每次新连接）

| 并发 | 轮次 | 成功/总数 | 非 200 | wall p50 | wall p95 | server p50 | server p95 | 整批耗时 |
|---|---|---|---|---|---|---|---|---|
| 2 | 1 | 2/2 | — | 2.17 | 2.17 | 0.55 | 0.55 | 2.17 |
| 4 | 1 | 4/4 | — | 3.90 | 3.91 | 0.74 | 0.78 | 3.91 |
| 6 | 2 | 6/6 | — | 2.71 | 2.82 | 0.79 | 0.85 | 2.85 |
| 8 | 1 | 7/8 | 1×HTTP 500 | 3.06 | 3.12 | 0.68 | 0.88 | 3.13 |
| 8 | 2 | 8/8 | — | 1.90 | 1.98 | 0.83 | 0.93 | 2.00 |
| 12 | 1 | 10/12 | 2×HTTP 500 | 4.10 | 4.67 | 0.94 | 1.35 | 4.95 |
| 12 | 2 | 12/12 | — | 3.29 | 3.56 | 1.18 | 1.38 | 3.57 |

- 并发 12 也**没有 429，也没有限流头**；服务端耗时随并发小幅上升（0.5 → 1.2 s），整批耗时基本不随并发增加，没有看到排队。
- 第一轮并发 8 和 12 共 20 次请求里出现了 3 次 **HTTP 500 `internal_server_error`**，返回体是 Dify 的通用 JSON（见 §5）。第二轮同样的并发 0 次出错，所以判断是偶发错误，不是硬性的并发上限。当时 dify-flows 也在用同一个 app 跑实测（≤4 路），实际并发峰值大约 16。
- 建议：**每个流程并发 4–8，全局不超过 12**；HTTP 500 和 502/503/504 都按临时错误处理，退避 0.5–1 s 后重试 1 次。parser-eng 设计里 `FlowConfig.concurrency=8` 的上限可以保留，但全局应该再加一个 12 的总闸。dify-test 是共享测试环境，压测之前要先和对方打招呼。

## 5. 错误体格式（客户端判定依据）

| 场景 | HTTP | 返回体 |
|---|---|---|
| key 错 | 401 | `{"code":"unauthorized","message":"Access token is invalid","status":401}` |
| 没带 Authorization | 401 | `{"code":"unauthorized","message":"Authorization header must be provided and start with 'Bearer'","status":401}` |
| 缺 `inputs` | 400 | `{"code":"invalid_param","message":"Missing required parameter in the JSON body","params":"inputs"}`（**没有 status 字段**） |
| `response_mode` 非法 | 400 | `{"code":"invalid_param","message":"bogus is not a valid choice","params":"response_mode"}` |
| 入参超过 max_length（48001 字） | 400 | `{"code":"invalid_param","message":"user_prompt in input form must be less than 48000 characters","status":400}` |
| 对 workflow 应用调用 `/chat-messages` | 400 | `{"code":"not_chat_app","message":"Please check if your app mode matches the right API route.","status":400}` |
| 服务端偶发错误（高并发时） | 500 | `{"code":"internal_server_error","message":"The server encountered an internal error … overloaded …","status":500}` |
| 上游模型 5xx | **200** | `data.status="failed"`，`data.error="[openai_api_compatible] Error: API request failed with status code 500: <html>…"`，`outputs` 为空 |
| 视觉模型名被供应商拒绝（dify-flows #15） | 200 | `data.status="failed"`，error 里含 `400 model参数错误` |
| blocking 超过约 60 s | **504** | **nginx 的 HTML 页面** `<title>504 Gateway Time-out</title>`（不是 JSON） |

客户端判定规则（已和 parser-eng / coordinator #18 对齐）：
- **临时错误，可以重试**：HTTP 429/500/502/503/504；HTTP 200 但 `data.status=failed`，且 `error` 匹配 `status code (5\d\d|429)`；网络层的连接重置、握手失败。
- **永久错误，不要重试**：HTTP 400/401/403/404；`data.status=failed` 且 error 是 4xx 模型参数错误（例如模型名错误），这种情况应该直接熔断并告警。
- 读超时（socket timeout）不重试（按 parser-eng 的设计），直接按规则结果兜底。
- 返回体可能不是 JSON（504 是 HTML），解析失败时按 HTTP 状态码归类。

## 6. 单次耗时上限

| 测试 | 结果 |
|---|---|
| blocking，输出 1..1200（2796 token） | 200，wall 28.6 s，server 25.8 s |
| streaming，同上 | 200，wall 29.5 s，首个事件 5.0 s，中间收到 2 个 `ping` |
| **blocking，输出 1..3200（约 8.7k token）** | **504 Gateway Time-out，在 61.7 s 时被 dify-test 前端 nginx 切断**（服务端工作流可能还在跑，但客户端拿不到结果） |
| **streaming，同上** | 200，wall 72.1 s，server 70.1 s，8726 token，每 10 s 一个 `ping`，**没有被切断** |

结论：**blocking 模式的硬上限约为 60 s**（网关 `proxy_read_timeout`），streaming 靠 `ping` 保活，可以超过 60 s。小流程的预期耗时是 1–5 s，parser-eng 设计的 `LLM_TIMEOUT_MS=20000`/视觉 `30000` 都在 60 s 以内，所以用 blocking 没有问题。如果以后某个流程（例如 F-D 长复核、多图转录）可能超过 60 s，就要改用 streaming 并累积 `text_chunk`，或者拆小输入。

## 7. 直连与经 shim 的对比

| 维度 | 经 shim（现状） | 直连（建议 msg_parser 采用） |
|---|---|---|
| 链路 | 调用方 → 本机 `llm_shim.py`（:8099，OpenAI 协议）→ dify-test 代理工作流 | msg_parser → dify-test 各小流程（Dify 工作流 API） |
| 并发 | `BoundedSemaphore(2)`，第 3 路直接返回 503 `SHIM_BUSY`，而且和其他会话（本地 Dify 回归等）**共用这 2 个名额** | 实测 12 路可用，没有限流 |
| 延迟 | p50 2.24 s（shim 每次也是新开 TLS 连接，本机转发几乎不额外耗时） | 新连接 p50 2.1–2.6 s；**长连接 p50 0.6–0.9 s** |
| 错误信息 | shim 把错误包装成 OpenAI 格式，`data.status`/`error` 只有一部分透传过来 | 直接拿到 `data.status`、`data.error`、`workflow_run_id`，方便分类重试和排查 |
| 提示词位置 | 全部拼进 system/user（代理工作流是通用的） | 提示词固化在各流程 DSL 里，请求只带 `payload` JSON，单次请求体更小 |
| 单进程依赖 | 依赖 WSL 里 shim 进程常驻 | 不依赖本机其他进程 |
| 共同前提 | VPN + hosts；共用 dify-test 的模型额度和供应商稳定性（上游 5xx、视觉模型被拒绝，两条路都会受影响） | 同左 |

什么时候仍然需要 shim：**本地 Dify 自己的 LLM 节点**。Dify 的 `openai_api_compatible` 供应商只认 OpenAI 协议，不能直接指向 Dify 工作流 API。所以本地 Dify 的旧链路（`dify_legacy`、回归里的 e2e）继续用 shim；msg_parser 的 F-A~F-E 直连 dify-test，不用 shim。开发期还没拿到各小流程 Key 时，msg_parser 可以用 `DIFY_FLOW_MODE=proxy` **直连代理工作流**（同样不经 shim），代码不用改。

## 8. 给 parser-eng 的落地建议

1. `DifyFlowClient`：用长连接（每个线程一条 `HTTPSConnection`，断开后重建一次）；`response_mode=blocking`；`user='huaxia-msg-parser'`；单次超时不超过 55 s，以免撞上网关的 60 s。
2. 重试和熔断按 §5 的规则。HTTP 200 + `data.status=failed` 不能当成功处理，要看 error 文本归类。
3. 并发：每个流程 4–8 路，全局 12 路总闸；F-E 先 `POST /v1/files/upload` 再 run，图片不能超过 `image_file_size_limit=10MB`。
4. 网络前提要写进部署说明：本机能直连依赖 VPN 和 hosts。华夏生产环境的出网方式（是否有代理、是否要自签 CA）要另行确认，客户端已经预留了 `ca_file`；如果需要代理，可以走标准的 `HTTPS_PROXY` 环境变量，不要绕开对方的访问控制。

## 9. DSL 打包

- 可导入文件：`dify/flows/import/`（5 个 `.yml`、`manifest.json`、[README.md](../../dify/flows/import/README.md)，说明每个文件对应的应用名、用途和需要回填的环境变量）
- 离线校验：[check_msg_parser_flow_dsl.py](../../scripts/check_msg_parser_flow_dsl.py)，检查结构/版本、节点白名单（start/llm/end/if-else）、URL/内网地址/外连字段、疑似密钥、边与连通性、变量引用闭合、模型/provider/温度、入参/出参契约。`--selftest` 用 24 种变异做自测，全部能拦下（26/26 符合预期）；`--package` 在校验通过后打包。
- 未决事项：F-E 视觉模型的名字（DSL 默认 `qwen3-vl-plus`），要等用户在 dify-test 上确认已注册哪个模型。
