# msg_parser 现券解析总控服务：功能逻辑梳理与开发设计说明

> 版本：v1.0（2026-12-10）。状态：**待评审，评审通过后开发**
> 输入文档：`docs/现券BadCase调研与修复文档/00~06`（工作簿2 的 136 条 Bad Case、18+29 段格式化行情、真实 Dify 节点 Trace），以及《接口文档-上传消息与上传文件》《对外接口纠偏-修复方案与测试方案》《现券引用与双接口-开发说明》
> 目标模型：`dify-test.frontnode.net` 上的 `qwen-plus-prem`（文本）；图片转录用 `qwen-vl-max`
> 测试用例：由独立子 agent 按本文编写，见 `docs/msg_parser/测试用例设计.md`、`tests/msg_parser/`

---

## 0. 一页结论

1. **新增 `msg_parser` 服务**（默认端口 18183），作为现券解析的唯一总控，负责“规则解析 + 大模型编排 + 合并裁决”。`msg_receiver` 职责不变：接入、按会话排序、存储、下游推送。原来一次只能走一条 Dify 工作流、靠 3 个各 288KB 的代码节点（`pre`/`textprompt`/`textmerge`）硬塞整套引擎；现在全部代码迁回 Python 服务，Dify 只保留**纯 LLM 节点的小流程**。
2. **规则优先，大模型只做三件事**：处理规则无法消化的残余口语，判定规则拿不准的言语行为，补规则漏切的行情行。规则已经确定的字段，大模型**看不到**（输入里遮罩掉）、**改不了**（合并时只读）；规则按业务规定**故意不动**的消息（疑问、在位、未知短码、多券孤立尾数、撤回、成交锁定），一律**不调用**大模型。
3. **只能变好、不能变坏**：大模型的每一条补丁都要依次通过 8 道硬校验（发言方单侧写槽、原文证据、数值与范围、券身份、状态机不变量、意图白名单、置信度、双流程一致）才会采用。另有只读复核流程，结论只登记为复核标记，**永远不作为修改依据**。大模型开关按问题类别逐项启用：每一类都要先跑影子模式，证明“真模型 ≥ 离线、恶化 0 条”才放开。
4. **并行**：多个会话之间并行（`msg_receiver` 已实现）；同一条消息里的多个残余片段、多个流程**并发调用** dify-test（每个流程单独限流、超时后回退规则结果）；复核流程放到消息提交之后**异步**执行，不阻塞会话。
5. **先修规则，再上模型**：Bad Case 文档里 Batch 1/2 的规则修复（格式化行情只读化、主客体槽位隔离、B1~B5 拍板引擎、焦点退栈等，另加本轮发现的 R9 撤回/撤单统一硬门闩）是 `msg_parser` 规则层的一部分，先于大模型落地。验收：doc 口径 ≥ 92%（分母剔除待业务补充期望的弱断言用例）、strict 口径不恶化、231 轮逐轮 strict 真模型恶化 0 条。
6. **本机可直连 dify-test**：已实测 Windows、WSL、本地 Dify 容器三处均可直连（前提：OpenVPN 在线 + hosts 解析），无需 shim；新流程不回调任何本地服务。可导入 DSL 已打包在 `dify/flows/import/`。

> 细化文档索引（均在 `docs/msg_parser/`）：**《业务口径确认记录》（K1–K9，最高优先级）**《规则层改造详细设计》《服务接口与工程设计》（接口清单定稿见 §13）《dify流程设计与实测》《dify-test直连验证》《基准评测框架说明》《测试用例设计》。本文是总纲，细节以各分册为准。

---

## 1. 现状与问题（来自调研文档）

| 维度 | 现状 | 证据 |
| --- | --- | --- |
| 准确率 | 离线规则 59/136（43.38%），真实 Dify + 大模型 50/136（36.76%）：接入大模型后**净退化 9 条**（恶化 11 条，意外撞对 2 条） | 01 §1.2、05 `stats` |
| 大模型恶化机理 | ① Prompt 只有单侧 `yield_pct/volume_wan` 字段，模型被迫把对手盘口填进我方槽（R172、R214、R230）；② 已被规则识别的价格尾数 `80` 被模型填成数量（R175）；③ 撤回单字段被写回（R124）；④ 合并层只做“填空”，没有方向隔离和撤回禁写 | 01 §2.2 表 A、06 Trace |
| 大模型被浪费 | 模型判断正确（R28 是转发行情、R188/R224 方向），但合并层只能填空，不能纠正规则已写入的错误值 | 01 §2.2 表 B |
| 规则根因 | 对手发言越权填我方空槽（`spot_bond_context.py` 约 2920–2932 行）；我方发行情就建满槽询价并反转方向（约 1296/1557 行）；“行情 + 给你2k”被提前吞掉（约 2767 行）；行情匹配询价只用单键（约 1478 行）；拍板词表残缺、缺少焦点退栈 | 01 §2.1 |
| 工程 | Dify 工作流 19 个节点，其中 5 个代码节点各自内嵌约 288KB 引擎源码；改一行规则就要重编 DSL、重新发布、校对清单，单条消息只能串行走一条 LLM 路径 | `dify/huaxia-spot-bond-context.yml` |

---

## 2. 功能逻辑梳理：规则做什么、大模型做什么

### 2.1 解析流水线（单条消息）

```mermaid
flowchart TD
  IN["msg_receiver 消费一条消息（会话内串行）"] --> P0["msg_parser /v1/parse/spot"]
  P0 --> S0["安全扫描 + 引用快照补放（规则）"]
  S0 --> S1["阶段一：撤回 / 正式成交单（规则，FR-08/09）"]
  S1 --> S2["阶段二：格式化行情切分 + 指纹判定（规则，FR-01/02）"]
  S2 --> S3["阶段三：口语门闩 → 五段掩码 → L1~L5 归属 → 槽位状态机（规则，FR-03~07）"]
  S3 --> RR["解析报告：每个片段标注 RESOLVED / HARD_GATED / UNRESOLVED / AMBIGUOUS"]
  RR -->|"全部 RESOLVED 或 HARD_GATED"| OUT["直接输出（不调大模型）"]
  RR -->|"存在 UNRESOLVED / AMBIGUOUS"| LLM["并发调用 dify-test 小流程（只送残余片段，已识别部分遮罩）"]
  LLM --> MG["合并裁决：8 道硬校验，规则结果只读"]
  MG --> OUT
  OUT --> RV["异步：只读复核流程 → review_flags（不改结果）"]
```

### 2.2 FR 需求与职责划分

| 需求 | 内容（摘自 02 PRD） | 规则层 | 大模型可介入的范围 |
| --- | --- | --- | --- |
| FR-01 | 9 类格式化行情识别；我方发纯行情只写行情簿，不建询价；纯估值清单不得冒充报价；对手行情只更新对手侧 | **全部**（`is_formatted_market_quote` 指纹、只读锚点化、CODE/NAME 双键匹配） | 仅限 F-C：格式化消息中**规则没切出来**、但包含券码/简称和数字的残余行，补抽行情；已切出的行不送模型 |
| FR-02 | 行情 + 口语混排分层剥离（尾句优先、同行对峙、试探问句、段内呼喊） | **全部** | 剥离后残余口语若仍未消解 → F-A |
| FR-03 | 主客体槽位隔离、空值守恒 | **全部**（发言方单侧写槽是硬约束） | F-A 只能补**发言方一侧**的空槽 |
| FR-04 | B1~B5 双向拍板承接 | **全部**（正则引擎 + `last_proposer` 门控 + 否定门闩） | F-B 只在规则判为 `UNKNOWN_ACT` 时给出言语行为分类；承接动作仍由规则状态机执行 |
| FR-05 | 券码/简称优先遮罩；尾数 ±45bp / 有引用不设上限；估值±BP 四舍五入 | **全部**（大模型天然不擅长） | 不介入 |
| FR-06 | 方向折算、单边询价不反转、既有方向锁 | **全部** | 不介入（R188/R224 由规则修复；F-D 发现方向分歧只登记） |
| FR-07 | 疑问零副作用、在位数字、未知短码、“不动了”回退 | **全部**（HARD_GATE） | **禁止**调用 |
| FR-08 | 成交独立、锁券锁价、多笔拆分、焦点退栈 | **全部** | **禁止**生成或修改成交 |
| FR-09 | 撤单 / 撤回 | **全部**（HARD_GATE） | **禁止** |
| FR-10 | 大模型协同零恶化 | 合并裁决层 | 见 §4 |

结论：大模型只在三类“规则真的没把握”的输入上工作——**残余口语（F-A）**、**言语行为不明（F-B）**、**行情残余行（F-C）**，外加不改结果的**复核（F-D）**和**图片转录（F-E）**。

### 2.3 规则层必须先落地的修复（Bad Case 文档 Batch 1/2）

| 编号 | 修复 | 典型用例 | 位置 |
| --- | --- | --- | --- |
| R1 | 统一债券简称正则（`\d{1,3}优`、`(特)(私)`、`YK/KV`、`新建元`），券码/简称跨度优先遮罩 | R173、R228–R234 | `spot_bond_parser.py`、`spot_bond_context.py` |
| R2 | `is_formatted_market_quote`：批量指纹 + 单券重盘口元数据指纹，替代 `_is_short_form_sent_quote` | S13/S15/S17、R188/R224 | `spot_bond_context.py` |
| R3 | 我方纯格式化行情只写 `quotes/bond_anchors`，删除自动建单与方向反转 | R28–R30、R62–R65、S01–S18 | `_ingest_market_quote` |
| R4 | 对手行情按 CODE/NAME 双键匹配在谈询价，只更新与我方方向相对的那一侧，`--/Ofr*` 等占位符保持为空 | R8、R16、R172、R174 | `_ingest_market_quote` |
| R5 | 行尾对峙话术剥离后下放（S14）；段内呼喊吸收（S16）；“行情 + 给你2k”放行建单（R34/R42），尾句价量优先 | S14、S16、R34–R48 | `spot_bond_parser.py`、`_process_utterance_text` |
| R6 | 删除对手发言越权填我方空槽、单报量覆盖对手价的逻辑（铁律 1/2/3） | R43–R48、R161、R194、R209、R220–R222、R234 | `_process_utterance_text` |
| R7 | B1~B5 拍板引擎 + `last_proposer` + `CONFIRM_NEGATION_GUARD_RE`；“我点2k”；“不动了”回退 `firm_counter_yield_pct` | R120–R126、R185–R187、R211、R217、R236–R238 | 同上 |
| R8 | `focus_inquiry_stack` 成交退栈；`has_pending_ask` 防新盘口抢焦点；ACK 不挂询价；小写 `ref`；估值±BP 四舍五入 | R9–R12、R14、R136–R141、R165–R168、R66、R223、R36/R39 | 同上 |
| R9 | 撤回 `[withdraw msg]` 与口语撤单统一为 HARD_GATE（现状撤回分支未置 `gated_only`，模型仍可补槽，与 03 号文档描述不符） | R124；1138 条语料中 5 条 | `process_spot_message` |

> 行号已由 rules-design 对照当前代码核实；内存补丁实验表明：R6 必须与 R7 同批、R5 依赖 R6、R2+R3 必须带焦点交接；最小补丁合计 59→82，其余 54 条已逐条归因（见《规则层改造详细设计》）。

> 规则修复完成后，离线基线应从 59/136 大幅提升（按现有打分器口径，理论上限约 127/136；成交单投影口径与 32 条弱断言用例需业务确认后重算分母），这是后续接入大模型的起点。大模型的验收标准是在这个新基线上“不少一条”。

---

## 3. 总体架构

```mermaid
flowchart LR
  IM["外部 IM 采集端"] -->|"POST /v1/messages\nPOST /v1/files"| R["msg_receiver :18181\n接入·会话有序队列·存储·下游推送"]
  R -->|"POST /v1/parse/spot\n(message, state, history, images)"| P["msg_parser :18183\n规则引擎·解析报告·LLM 编排·合并裁决"]
  P -->|"并发 workflow API"| D1["F-A 残余口语抽取"]
  P --> D2["F-B 言语行为判定"]
  P --> D3["F-C 行情残余行抽取"]
  P -.->|"异步"| D4["F-D 只读复核"]
  P --> D5["F-E 图片转录"]
  D1 & D2 & D3 & D4 & D5 --- T["dify-test.frontnode.net\nqwen-plus-prem / qwen-vl-max"]
  R -->|"询价 / 成交 / 批量报价"| DS["行内下游"]
```

- **`msg_parser` 是无状态服务**：会话状态由 `msg_receiver` 保存，每次随请求传入，解析后返回新状态。会话顺序、幂等、持久化仍由接收服务负责；`msg_parser` 可以多实例横向扩展。
- **两种接入方式**：`MSG_PARSER_MODE=http`（独立服务，生产用）或 `embedded`（接收服务进程内直接调用同一套代码，测试和单机用）。两种方式行为完全一致。
- **资金域**不在本期范围，仍走现有资金工作流；`msg_parser` 预留 `/v1/parse/money` 路由，本期直接转发。
- 旧的单体现券工作流（`dify/huaxia-spot-bond-context.yml`）保留为回退驱动（`SPOT_ENGINE_DRIVER=dify_legacy`），稳定后下线。

### 3.1 代码结构

```
huaxia/msg_parser/
  service.py          # HTTP 服务（/v1/parse/spot、/v1/parse/money、/healthz）
  pipeline.py         # 单条消息编排：规则 → 解析报告 → LLM 并发 → 合并 → 复核排队
  rules/              # 规则层（迁移自 spot_bond_context / spot_bond_parser / spot_bond_workflow 中的代码节点逻辑）
    report.py         # 解析报告：片段状态、已消费 token、残余遮罩文本、候选目标
  llm/
    client.py         # dify-test workflow API 客户端（每流程独立限流/超时/重试/熔断）
    flows.py          # F-A~F-E 的输入构造与输出解析（JSON Schema 校验）
    prompts/          # 各流程提示词（与 dify/flows/*.yml 同源生成）
  merge.py            # 合并裁决：8 道硬校验 + 决策日志
  review.py           # 只读复核（异步）
  policy.py           # 类别级开关：off / shadow / assist
dify/flows/            # dify-test 小流程 DSL（纯 LLM 节点，无代码节点）
```

迁移原则：`spot_bond_context.py`、`spot_bond_parser.py` 保持为规则内核（离线 DSL 执行器、跑批脚本、旧驱动继续复用）；`spot_bond_workflow.py` 里 `prepare_spot_prompt`/`finalize_spot_context` 的编排与合并逻辑迁到 `msg_parser`，原函数保留薄封装，旧驱动不受影响。

---

## 4. 大模型分工与防恶化设计（核心）

### 4.1 解析报告：决定“要不要问模型、问什么”

规则引擎为每个口语片段（行或子句）输出一条报告：

| 字段 | 说明 |
| --- | --- |
| `segment_id`、`text`、`span` | 片段原文与位置 |
| `status` | `RESOLVED`（规则已确定）/ `HARD_GATED`（业务规定不动：疑问、ACK、`0X`、多券孤立尾数、撤回、成交锁定、`HOLD_CHAT`）/ `UNRESOLVED`（含数字或交易关键词、但规则没有消费完）/ `AMBIGUOUS`（规则有多个候选、无法唯一归属，**且不属于** HARD_GATE） / `IGNORED`（寒暄、无业务内容） |
| `consumed` | 已被规则消费的 token 及其含义（券码、简称、价格尾数、数量、交割、账户…） |
| `residual_masked` | 把已消费 token 替换成占位符后的残余文本（例如 `"25渤投01 80 bid 另外{QTY}也行"` → `"{BOND} {YIELD} bid 另外{QTY}也行"`） |
| `candidates` | 可归属的询价单/行情（id、券名、当前双侧槽位、方向） |
| `speech_act` | 规则判定的言语行为（`QUOTE_PROPOSE`/`PURE_CONFIRM`/`PARTIAL_CONFIRM`/`SUPPLEMENT_ONLY`/`HOLD_CHAT`/`UNKNOWN_ACT`） |
| `allowed_fields` | 按发言方算出的可写字段白名单 |

**只有** `UNRESOLVED`、`AMBIGUOUS`、`UNKNOWN_ACT` 和“行情残余行”会触发大模型调用。纯行情、成交单、撤回、门闩消息、已确定口语都直接走快路径。按当前语料估算，调用模型的消息比例会从现在的约 48%（548/1138）降到 15% 以下。

### 4.2 dify-test 小流程（纯 LLM 节点，温度 0，输出 JSON）

| 流程 | 触发 | 输入（动态裁剪） | 输出 | 并发 |
| --- | --- | --- | --- | --- |
| **F-A 残余口语抽取** `huaxia-spot-residual` | 片段 `UNRESOLVED` | `residual_masked`、发言方、`candidates`（只给 id/券名/当前槽位）、`allowed_fields`、最近 3 条相关原文 | `{events:[{target_ref, speech_act, fields{...}, evidence{field: 原文子串}, confidence}]}` | 每个片段一路调用，同一条消息内的多个片段并发 |
| **F-B 言语行为判定** `huaxia-spot-speech-act` | 规则给出 `UNKNOWN_ACT`，或拍板词边界模糊（如“行吧那就这样”） | 当前片段、上一轮提案方（`last_proposer`）、对方最新提案 | `{label: PURE_CONFIRM\|PARTIAL_CONFIRM\|QUOTE_PROPOSE\|QUESTION\|HOLD_CHAT\|CANCEL_INTENT\|OTHER, confidence, evidence}` | 与 F-A 并发 |
| **F-C 行情残余行抽取** `huaxia-spot-quote-residual` | 格式化消息里含券码/简称和数字、却没被切成报价的行 | **只送这些残余行**（已切出的行不送） | `{quotes:[{line_no, bond_code, bond_name, side, bid/ofr 价量, evidence}]}` | 按行分批并发 |
| **F-D 只读复核** `huaxia-spot-review` | 抽样或风险触发（新建询价、拍板、跨侧承接），**消息提交后异步执行** | 原文 + 规则最终结果摘要 | `{flags:[{code, field, suspected_value, reason}]}` | 后台队列，独立限流 |
| **F-E 图片转录** `huaxia-spot-vision` | 图片消息，且视觉开关为 `on/auto` | 原图（每次一张） | `{transcription}`，转录文本再交给**规则层**解析 | 每张图一路调用 |

- 模型：F-A~F-D 用 `qwen-plus-prem`；F-E 原定 `qwen-vl-max`，实测被上游拒绝（`400 model参数错误`），DSL 默认改为 `qwen3-vl-plus`，导入时需在 dify-test 已注册的视觉模型中确认。提示词在 `huaxia/msg_parser/llm/prompts/` 维护，由 `scripts/build_msg_parser_flows.py` 生成 `dify/flows/*.yml`，可导入包在 `dify/flows/import/`（DSL 0.1.5，适配 dify-test 0.15.3），每个流程一个 API Key。
- 实测（290 次调用）：文本流程严格 JSON 100%；经原型 G2–G8 门控后 30/30 正确、有害输出 0；但温度 0 也不完全确定，且有 6 次输出通过全部字段级校验仍然是错的，由此增加 M1–M13 约束（见《dify流程设计与实测》§6.2），其中 M1（格式化行情行不送 F-A）、M2（证据按 span 判定、不与已消费 token 重叠）、M7（方向只接受字面 bid/ofr）写入合并层。F-D 对正确结果误报率 3/6，默认 off、只进人工队列。
- **不回调本地服务**：F-A~F-E 都是纯 LLM 小流程，只允许 start / llm / end 节点（必要时加 if-else），不含 http-request、tool、code 等节点，也不访问 msg_receiver、msg_parser 或任何内网地址。调用方向始终是 msg_parser 主动请求 dify-test 的 workflow API、拿回 `text` 输出，所以只需要本机能单向访问 dify-test，不需要 shim 转发。DSL 校验脚本会强制检查这一点。
- 双侧正交字段：F-A 的 `fields` 只有 `our_direction/our_yield_pct/our_volume_wan/our_account_raw/settlement_raw/exercise_flag/bond_code`（我方发言时）或 `counter_yield_pct/counter_volume_wan/exercise_flag/bond_code`（对手发言时）。提示词直接给出该消息允许的字段清单，Schema 也按方向生成。
- 证据强制：每个字段必须给出原文子串 `evidence`，不给证据的字段直接丢弃。

### 4.3 合并裁决：8 道硬校验（任何一道不过即拒绝该字段，并记录原因）

| # | 校验 | 拒绝的情形（来自真实恶化案例） |
| --- | --- | --- |
| G1 | **结果只读**：规则已写入的字段、`RESOLVED`/`HARD_GATED` 片段对应的槽位一律不改 | 模型想纠正规则值 → 只登记 `LLM_DISAGREE` 复核标记 |
| G2 | **发言方单侧写槽**：对手消息只能写 `counter_*`，我方消息只能写 `our_*`/账户/交割 | R172、R214、R230 对手盘口写进我方槽 |
| G3 | **原文证据**：证据子串必须出现在 `residual_masked` 的**未遮罩**部分，并能解析出同一个数值 | R175 已被识别为价格尾数的 `80` 被填成数量 |
| G4 | **数值与范围**：收益率 0.3–15，数量 > 0 且符合常见单位；交割日、账户必须是原文原词 | 幻觉出提示词示例里的 `12.23+0` |
| G5 | **券身份一致**：`bond_code` 必须是券码格式，并且与同简称锚点一致或出现在原文里；`target_ref` 必须在 `candidates` 之内 | R198 指向别的券；MQ-13 借用了别的券的券码 |
| G6 | **状态机不变量**：不得跨侧复制（跨侧承接只能由规则拍板引擎触发）；不得修改已成交、已撤销的单；方向锁定后不得改向 | 拍板外的跨侧填充 |
| G7 | **意图白名单**：模型只能促成 `NEW_INQUIRY/MODIFY/COUNTER_QUOTE/SUPPLEMENT`；**不能**生成或撤销成交，不能产生 `CANCEL`，不能新建行情之外的实体 | R124 撤回单被写回 |
| G8 | **置信度与一致性**：置信度低于阈值（默认 0.8）丢弃；“新建询价”这类高风险动作要求 F-A 与 F-B 的言语行为一致 | 单次模型误判 |

另有三条兜底：
- **超时或失败即回退**：任何流程超时（默认 20s）、报错或 JSON 不合法，都直接使用规则结果，并记 `LLM_UNAVAILABLE`。不阻塞会话，也不抛错。
- **决策日志**：每个候选字段都记录 `{field, rule_value, llm_value, source, accepted, reject_gate}`，写入 `parser_trace`，用于离线评估和复盘。
- **复核不作数**：F-D 的结论只进入 `review_flags`，可以推给人工台，**不参与**合并。

### 4.4 逐类放开：off → shadow → assist

`policy.py` 按问题类别控制大模型参与方式（`residual_slots`、`speech_act`、`quote_residual`、`vision`、`review`）：

- `off`：不调用。
- `shadow`：调用、记录决策日志，但**不采用**补丁。用于评估。
- `assist`：通过 8 道校验的补丁才采用。

上线顺序：规则修复完成 → 全部类别 `shadow` → 在 136 条基准集 + 1138 条语料上比较：“采用后”准确率 ≥ 离线、逐轮恶化 0 条 → 逐类改为 `assist`。任何一类在线上出现恶化（复核标记或人工反馈），立即退回 `shadow`。

---

## 5. 并行与性能

| 层级 | 机制 |
| --- | --- |
| 会话之间 | `msg_receiver` 已有的有序队列：按会话串行、跨会话并行（`PARSE_WORKERS`） |
| 消息内部 | `pipeline.py` 用线程池同时发出 F-A（每个片段一路）、F-B、F-C、F-E；收集结果后统一合并 |
| 流程限流 | 每个流程独立并发上限（建议 4–8）+ 全局总闸 `LLM_GLOBAL_CONCURRENCY=12`、令牌桶、熔断；每线程复用 HTTPS 长连接（直连 p50 由 2.1–2.6s 降到 0.6–0.9s） |
| 重试 | 只对上游临时错误退避重试，包括“HTTP 200 但 `data.status=failed` 且含 5xx/429”以及网关 504 HTML；`400 model参数错误` 类永久错误不重试并告警。单次超时硬上限 55s（网关 60s 会 504），总耗时受单消息预算约束 |
| 异步复核 | F-D 放进独立后台队列，消息先提交、先推送下游，复核结果后补到 `review_flags` |
| 快路径 | 不需要模型的消息只跑规则，单条目标 < 50ms |

---

## 6. 接口契约

### 6.1 `POST /v1/parse/spot`（内部接口，Bearer `MSG_PARSER_API_KEY`）

请求：

```json
{
  "message": {"message_id": "...", "conversation_id": "...", "message_direction": "sent|received", "raw_text": "...",
              "message_time": "...", "reply_to_message_id": "...", "reply_snapshot": {}, "reply_context": {}, "attachments": [], "vision": "auto"},
  "state": {},
  "history": [],
  "images": [{"sha256": "...", "data_base64": "..."}],
  "options": {"llm_policy": {"residual_slots": "assist"}, "deadline_ms": 25000}
}
```

响应：

```json
{
  "result": {"schema_version": "spot-bond-context-1.0", "...": "与现有 engine_result 相同"},
  "state": {},
  "parser_trace": {
    "rule_version": "...", "fast_path": false,
    "segments": [{"segment_id": "s1", "status": "UNRESOLVED", "residual_masked": "..."}],
    "llm_calls": [{"flow": "F-A", "segment_id": "s1", "latency_ms": 2310, "status": "ok", "run_id": "..."}],
    "decisions": [{"field": "counter_volume_wan", "rule_value": null, "llm_value": 5000, "accepted": true, "gates_passed": ["G1","G2","G3","G4","G5","G6","G7","G8"]}]
  },
  "review_pending": true
}
```

- `result` 结构与现有 `engine_result` 完全一致。下游三路推送、数据库、测试台都不需要改。新增的 `parser_trace` 存入 `hx_messages` 的扩展列。
- 错误：400/422 入参不合法；500 内部错误（接收服务按原有重试策略处理）。LLM 失败**不会**导致 5xx。

### 6.2 msg_receiver 的改动

- 新驱动 `SPOT_ENGINE_DRIVER=msg_parser`（`http` 或 `embedded`）取代 `_run_spot_engine` 中的 Dify 客户端；`dsl`、`dify_legacy` 保留。
- 复核结果回写：`POST /v1/internal/review-flags`（仅内部模式开放），或者由 `msg_parser` 直接写库，二选一，开发时确定。

---

## 7. 配置

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MSG_PARSER_HOST` / `MSG_PARSER_PORT` | `127.0.0.1` / `18183` | 服务地址（18182 已被 msg_tester_web 占用） |
| `MSG_PARSER_API_KEY` | — | 内部鉴权 |
| `MSG_PARSER_MODE`（接收服务侧） | `embedded` | `http` / `embedded` |
| `DIFY_TEST_BASE_URL` | `https://dify-test.frontnode.net/v1` | 小流程所在的 Dify |
| `DIFY_FLOW_RESIDUAL_KEY` / `_SPEECH_ACT_KEY` / `_QUOTE_RESIDUAL_KEY` / `_REVIEW_KEY` / `_VISION_KEY` | — | 各流程的 API Key |
| `LLM_POLICY_*` | `shadow` | 各类别 off / shadow / assist |
| `LLM_FLOW_CONCURRENCY_*` / `LLM_TIMEOUT_MS` / `LLM_MESSAGE_DEADLINE_MS` | 8 / 20000 / 25000 | 并发与时限 |
| `LLM_MIN_CONFIDENCE` | `0.8` | G8 阈值 |

---

## 8. 开发计划

| 阶段 | 内容 | 产出 | 验收 |
| --- | --- | --- | --- |
| P0 ✅ | 基准评测框架（已完成）：doc/strict 双口径、231 轮逐轮比对、S01–S20 / B21–B29 检查 | `scripts/eval_spot_badcase.py` | 已零差异复现 59/136（离线）、50/136（旧在线） |
| P1 | 规则修复第一批：R9 + R1 + R4 | 规则层代码 + 单测 | 对应用例通过；逐轮 strict 不恶化 |
| P2 | 第二批：R6 + R7（必须同批）→ R5 | 同上 | 同上 |
| P2b | 第三批：R8 焦点栈 + R2 + R3（必须带焦点交接）→ R8 其余 | 同上 | 我方纯行情误建询价 0；doc ≥ 92%；1138 条语料与现有全量测试不回归 |
| P3 | `msg_parser` 骨架：无状态服务、embedded/http 两种模式、`/v1/parse/spot`，先只跑规则 | 服务 + 接收服务新驱动 | 与离线 DSL 执行器在 1138 条语料上**逐条结果一致** |
| P4 | 解析报告：片段状态、已消费 token、残余遮罩、候选目标、`allowed_fields` | `rules/report.py` | 报告单测；快路径比例统计 |
| P5 | dify-test 小流程 F-A~F-E：提示词、DSL 生成、导入发布、并发客户端 | `dify/flows/*.yml`、`llm/` | 每个流程的连通测试；JSON Schema 合规率 ≥ 99% |
| P6 | 合并裁决 G1–G8、决策日志、策略开关、异步复核 | `merge.py`、`policy.py`、`review.py` | 对抗性单测（模拟历次恶化输出）全部被拦截 |
| P7 | 影子评测 → 逐类放开 → 联调 | 评测报告 | 真模型 ≥ 离线，逐轮恶化 0 条；平均耗时不高于现状 |
| P8 | 文档、离线交付包、全量回归 | 文档与脚本 | WSL 全量回归全部通过；真实 dify-test 测试全部通过 |

---

## 9. 验收门禁

1. **工作簿2 纠错集**（`datasets/spot_bond/badcase_benchmark_v2.json`）：doc 口径 ≥ 92% 且 strict 口径不恶化；四大重点专项错例清零。
2. **格式化行情**：S01–S20 + B21–B29 切分完整；我方纯行情 0 条误建询价；S15 估值冒充报价 0 条；S14 同行对峙 100% 提取。
3. **零恶化**：在 dify-test 真模型 `assist` 模式下，按 231 轮逐轮 strict 比对离线结果——离线通过的轮次，在线必须同样通过（恶化 = 0，`compare` 的 `gate_passed`），总通过数 ≥ 离线。
4. **防恶化对抗集**：模拟 R124/R172/R175/R198/R214/R230 的模型错误输出，100% 被合并层拦截。
5. **并行与降级**：并发多会话压测没有串会话；任一流程超时或宕机时结果等于离线结果，无 5xx。
6. **全量回归**：`tests/` 全部通过；1138 条语料真实跑批全部成功。

---

## 10. 已定决策与待确认事项

已定（评审中由协调人拍板）：
- 默认端口 18183；Base URL 环境变量名 `DIFY_FLOW_BASE_URL`；5 个流程 Key 分别为 `DIFY_FLOW_RESIDUAL_KEY` / `_SPEECH_ACT_KEY` / `_QUOTE_RESIDUAL_KEY` / `_REVIEW_KEY` / `_VISION_KEY`。
- `LLM_UNAVAILABLE` 只记在 `parser_trace`，不写入 `result.issues`：任一路或全部 LLM 失败时，结果与策略全 off 时**逐字节相等**。请求里的 `options.llm_policy` 只能降级，不能升级。
- 复核结果由 msg_parser 回调接收服务写库（`POST /v1/internal/review-flags`），msg_parser 不持有数据库凭据；本期不开放复核台查询接口，`review_flags` 不作为第四路推送。
- `/v1/parse/money` 本期返回 501。
- F-B、F-C 和新建询价都以 `RuleHints` 交回规则状态机执行（规则层新增 `process_spot_message(..., hints=, segment_sink=)`，契约见《服务接口与工程设计》§13.3）。解析报告依赖规则层的 `segments_raw`。这两项分别作为 P4、P6 的前置。
- vision、review 两类默认 off；F-D 只进人工队列。
- P3 验收前，先按新规则重新生成旧 DSL，避免回退旧驱动时连带回退规则修复。

业务口径（2026-12-10 已确认，详见《业务口径确认记录》K1–K9，优先于基准集与其他文档）：
- K1/K2：我方转发行情、对手纯行情未命中在谈询价，都不建询价（以 PRD 为准）。
- K3：对手价取与我方方向相对的一侧（R174 → 2.34）。
- K4：我方说出确认语之前，我方价保持原值（R229–R235 为我方原报价 2.23；基准集中的 2.25 是原系统把“25”前缀当价格的残留错误）；说出确认语那一轮承接对手价量（R236 → 2.23/5000）。
- K5：询价单不承载成交；成交只出成交单，评测按成交投影打分。
- K6：“不更新”= 与上一轮相同，“为空”= 必须为空；32 条弱断言改为可判定断言，计入门禁分母。
- K7：R11 的 bond_code 是笔误，不校验。
- K8：我方单发“点”= 拍板（B1），承接对手价量，状态改为 matched。
- K9：在位消息不关联询价单。

dify-test 流程（用户已导入，Key 在 `msg_parser.env`，已被 git 忽略）：F-A、F-C、F-D 冒烟通过，独立流程实测结果与代理版一致；F-B 需要在控制台点发布；F-E 所选的 qwen-vl-max 上游已下线（404 Model not exist），需改为 qwen3-vl-plus 或 qwen-vl-max-0809 后重新发布。
