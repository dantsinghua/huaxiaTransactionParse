# msg_parser 小流程（F-A~F-E）导入说明 — dify-test

本目录是**可直接导入 dify-test** 的工作流 DSL。目标环境是 `https://dify-test.frontnode.net`，实测响应头为 `X-Version: 0.15.3`，DSL 版本为 `0.1.5`。每个文件对应一个独立应用，导入后**发布**，然后到「访问 API」页面生成 API Key（形如 `app-xxxx`），把 Key 交给我们，配置到对应的环境变量。

> [!IMPORTANT]
> - 这里的文件由 `scripts/check_msg_parser_flow_dsl.py --package` 从 `dify/flows/*.yml` 复制而来；`dify/flows/*.yml` 又由 `scripts/build_msg_parser_flows.py` 根据 `huaxia/msg_parser/llm/prompts/*.md` 生成。**不要手改本目录的文件**，要改就改提示词，然后重新生成、重新校验、重新打包。
> - 所有流程只包含 开始 → LLM → 结束 三个节点：没有代码节点、HTTP 节点、工具节点或知识库，也没有任何 URL。流程**不会回调** msg_receiver 或 msg_parser。调用方向始终是 msg_parser → dify-test（单向出站）。
> - DSL 里不带任何 Key、环境变量或会话变量。

## 文件清单

| 文件 | 应用名（导入后保持不变） | 流程 | 用途 | 模型 | 入参 | 出参 | 发布后提供的 Key 对应的环境变量 |
|---|---|---|---|---|---|---|---|
| `huaxia-spot-residual.yml` | huaxia-spot-residual | F-A | 残余口语抽取：只送遮罩后的残余片段、候选目标和允许字段，输出带原文证据和置信度的单侧字段补丁 | qwen-plus-prem | `payload`（段落，必填） | `text` | `DIFY_FLOW_RESIDUAL_KEY` |
| `huaxia-spot-speech-act.yml` | huaxia-spot-speech-act | F-B | 言语行为判定：只输出标签和否定/疑问/条件标志，不输出价量 | qwen-plus-prem | `payload`（段落，必填） | `text` | `DIFY_FLOW_SPEECH_ACT_KEY` |
| `huaxia-spot-quote-residual.yml` | huaxia-spot-quote-residual | F-C | 行情残余行抽取：只送规则没切出来的行，输出中立的 bid/ofr 盘口和证据 | qwen-plus-prem | `payload`（段落，必填） | `text` | `DIFY_FLOW_QUOTE_RESIDUAL_KEY` |
| `huaxia-spot-review.yml` | huaxia-spot-review | F-D | 只读复核：异步执行，结论只写入 review_flags，不参与合并 | qwen-plus-prem | `payload`（段落，必填） | `text` | `DIFY_FLOW_REVIEW_KEY` |
| `huaxia-spot-vision.yml` | huaxia-spot-vision | F-E | 图片转录：逐字转录，转录文本交给规则层解析 | `qwen3-vl-plus`（**导入时确认，见下方注意**） | `image`（文件，必填）、`payload`（段落，选填） | `text` | `DIFY_FLOW_VISION_KEY` |

另外还有：
- Base URL：`DIFY_FLOW_BASE_URL=https://dify-test.frontnode.net/v1`（这是缺省值；旧变量名 `DIFY_TEST_BASE_URL` 也认）。
- `manifest.json`：每个文件的 sha256、来源文件、契约（入参、出参、环境变量）。

所有模型的 provider 都是 dify-test 上已有的 `openai_api_compatible`（自定义 OpenAI 兼容），温度为 0，与现在在用的“LLM代理-给本地Dify”工作流相同。

> [!WARNING]
> **F-E 的视觉模型需要你在导入后确认。** 2026-12-10 实测，代理工作流里的 `qwen-vl-max` 被上游供应商拒绝，报 `400 model参数错误`。供应商目前支持的视觉模型是 `qwen-vl-max-0809`、`qwen3-vl-plus`、`qwen3-vl-plus-2025-12-19`、`qwen-vl-plus`、`qwen3-vl-235b-a22b-instruct`。DSL 里默认写的是 `qwen3-vl-plus`，但我们看不到 dify-test 实际注册了哪些模型。导入 `huaxia-spot-vision` 后，请打开「模型(视觉)」节点：如果显示“模型未配置/不可用”，就从 dify-test 的 `openai_api_compatible` 下**已注册**的视觉模型里选一个，例如 `qwen3-vl-plus` 或 `qwen-vl-max-0809`（如果一个都没注册，就先在「设置 → 模型供应商 → OpenAI-API-compatible」里添加，并勾选 Vision 支持），温度保持 0，然后再发布。改成了哪个模型，请告诉我们，我们会用 `python scripts/build_msg_parser_flows.py --vision-model <模型名>`（或环境变量 `MSG_PARSER_VISION_MODEL`）重新生成。

## 导入与发布步骤（每个文件做一遍，需要 dify-test 控制台账号）

1. 登录 dify-test 控制台 →「工作室」→「创建应用」→「导入 DSL 文件」，选择本目录下的一个 `.yml` 文件。应用名保持文件里的名字（例如 `huaxia-spot-residual`）。
2. 打开应用，检查 LLM 节点：模型显示为 `qwen-plus-prem`（F-E 按上面的注意事项改成视觉模型），没有“模型未配置”的红色提示；温度为 0。
3. 点「运行」做一次冒烟测试：`payload` 填 `{}`（F-E 要上传一张图片），应该能返回一段 JSON 文本，内容对不对不重要，能跑通就行。
4. 点「发布」。
5. 点「访问 API」→「API 密钥」→「创建密钥」，复制 `app-xxxx`。
6. 把 5 个 Key 按上表对应的环境变量名交给我们（不要贴在群聊或文档里，走安全渠道）。

## 我们拿到 Key 之后的验证

```powershell
# key 从环境变量读取，脚本不会打印 key
$env:DIFYTEST_KEY = '<某个流程的 key>'
python scripts/difytest_direct_probe.py --label windows --plan tls          # DNS/TLS
python scripts/difytest_direct_probe.py --label windows --plan keepalive --keepalive-n 2 --payload '{}' --out outputs/difytest_direct/flow_check.json
```

`GET /v1/parameters` 返回的 `user_input_form` 应该和上表的入参一致。客户端请求格式（parser-eng `DifyFlowClient`）如下：

```json
POST /v1/workflows/run
{"inputs": {"payload": "<JSON 字符串>"}, "response_mode": "blocking", "user": "huaxia-msg-parser"}
```

F-E 要先调用 `POST /v1/files/upload`（multipart，字段 `file`、`user`）拿到 `id`，再传入 `"image": {"type": "image", "transfer_method": "local_file", "upload_file_id": "<id>"}`。结果从 `data.outputs.text` 读取。

## 修改流程后重新打包

```powershell
python scripts/build_msg_parser_flows.py              # 提示词 → dify/flows/*.yml
python scripts/build_msg_parser_flows.py --check      # 确认已同步
python scripts/check_msg_parser_flow_dsl.py --selftest
python scripts/check_msg_parser_flow_dsl.py --package # 校验 → dify/flows/import/ + manifest.json
```

如果是在 dify-test 上已经发布过的应用，更新时请在该应用里用「导入 DSL（覆盖当前工作流）」，这样 **API Key 不会变**；不要新建应用，否则 Key 会换成新的。
