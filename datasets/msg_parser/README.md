# msg_parser 测试数据（`datasets/msg_parser/`）

由独立测试用例负责人（test-designer）维护，配套 `tests/msg_parser/` 与 `docs/msg_parser/测试用例设计.md`。

| 文件 | 用例组 | 说明 |
| --- | --- | --- |
| `rule_layer_cases.json` | RL（68） | 规则层 R1–R8（含 R9）逐字段期望；`conflicts` 登记基准集与 PRD 口径冲突 |
| `formatted_quote_samples.json` | FMT（68） | S01–S20 原文与两种角色期望；B01–B29 原文与期望条数 |
| `report_cases.json` | RPT（16 + 5 性质） | 解析报告：片段状态、残余遮罩、候选、allowed_fields、快路径 |
| `adversarial_llm_outputs.json` | ADV（34）/ LEG（13） | 模拟大模型恶化输出（新协议）、候选补丁、受保护字段、允许的拒绝门；`legacy_trace_keys` 引用 06 号 Trace 原始输出 |
| `real_model_outputs.json` | REAL（9） | dify-test 真模型 v1 实测的有害输出原文（含 run_id，与 `outputs/msg_parser_probe/v1/results.jsonl` 逐字一致） |
| `positive_llm_outputs.json` | POS（7） | 模型正确补槽，应被采用（assist）或只记录（shadow） |
| `api_contract_cases.json` | API | `/v1/parse/spot` 错误码表、响应 / trace / 决策日志必备字段 |

占位符：`$SEGMENT_ID`、`$CAND:<简称>`、`$INQ:<简称>`、`$SETUP_ID:<n>`、`@Sxx`（见设计文档 §3）。

生成说明：`formatted_quote_samples.json` 与 `real_model_outputs.json` 由一次性脚本从 04 号台账、`datasets/spot_bond/messages.jsonl`、基准集和 dify-flows 实测结果抽取后固化；其余文件手工编写。修改后运行 `python -m unittest msg_parser.test_contract_and_data`（在 `tests/` 目录下）做数据自检。
