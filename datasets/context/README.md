# 上下文序列数据（2026-11-14）

安琳，本目录是独立人工答案与测试输入，依据本轮计划、context-contract及当前用户补正；不是被测程序输出。旧单条491/491不计入本轮。confirmed仅表示当前笔要素有依据、完整且无冲突，**不表示成交、下单或交易执行**，不要求双方另回OK。借需对手户，出可缺对手户。

## 文件与覆盖

- `source-inventory.jsonl`：正回购13例、逆回购33例，共46例、848条源消息；全部保留，未混入合成消息。
- `cases.jsonl`：9例原始完整序列的独立标注，加18例新写的合成变体，共27例、222个逐消息检查点。每例可能多笔；不得强合一。
- `annotations.py`：人工编写的字段值、状态、消息证据和不确定说明；修改答案需由答案维护方依据原文复核，不准由被测输出反推。
- `validation-report.json`：构建检查、标签覆盖和37例待业务确认清单。`accuracy=null`、`product_model_run=not_executed`；构建成功不等于产品通过。
- `manifest.json`：绑定extract、显示元数据、契约、构建器、人工答案和生成文件SHA256。
- `test_build_context_dataset.py`：数据构建器自检和拒绝错误数据的反例，不替代独立业务验收。

已标注原例：正case1/3/6；逆case1/7/10/14/18/26。其余37例仍是完整原始清单，未假标为有完整答案。未见合成变体指本期新写、未从旧gold选取；不声称模型训练中从未见过相似语料。合成例不得冒称真实聊天或现场实测。

## 输入与证据

每消息保留`message_id/conversation_id/source_account_id/sender_id/message_direction/message_time/raw_text`。原例另有`source.sheet/cell/role_cell/role_raw/time_cell/time_raw/stored_value/original_cells`，便于逐值追溯A至K列。保持单元格换行、空白、制表符、NBSP和图片占位；不剥离撤回标记，不根据未来内容重新拼接消息。

Excel数值型百分比以已存显示元数据恢复，例如逆case1 K8底层`0.0145`显示`1.45%`；底层值和格式同时保留。其余raw_text与extract的K列逐字一致。时间从J列Excel 1900序列转换，四舍五入到秒，**Asia/Shanghai是显式测试假设，源表没有时区**；不改成当前日期。相同时间按源行顺序处理。源账号/发送者来自C/G列；机构标签、昵称不替代资金账户主数据。

`source.source_examples`保留L列说明作为审阅参考，不能当聊天、字段证据或提前提供给解析器。图片只有占位时`image_available=false`，不生成图中金额、账户或价格。

会话ID是固定、无业务含义的测试路由键；不用于生产语义提示、整句答案查询或按ID取答案。回放适配器只能把消息字段作为输入：账号、会话、消息ID用于隔离/去重；**不向语义提示传递case_id、fixture_ref、expected、checkpoints、tags、review_notes、source_examples或整条测试对象**。发送者ID用于角色隔离；原始source细节只供审计。答案文件不得被产品模块导入。

## 答案结构与回放

每case提供用户要求的`expected_final`及`checkpoints:[{after_message_id,expected:[...]}]`，二者记录结构相同。`inquiry_id`仅标识测试中同一笔，以数组保留多笔。字段包括本方原始户名、本方借/出、正/逆回购、期限、万元金额、百分数利率、对手原始户名、状态。

每字段（包括status）都有`field_sources`消息ID列表、`field_uncertainty`说明；无不确定性为null，未知值为null并说明原因。缺字段的draft不提前填未来信息；needs_clarification表示存在冲突、关联不明或缺少图片证据。已完整的出资单可保留对手户null及可缺说明。原始户名不等于主数据归属已验证。周美是正case1可选对手交易员，本期不将其加入必填答案。

每条消息后保存一份完整预期，未修改字段继承此前证据，明确改价改量只更新关联字段；取消保留原值和取消状态。正case1完整27条为K3–K29：K11首次出现询价，K9的同对手隔夜1.51报价提供价格依据；K20对券不改价；K24补户即confirmed，不等待K25。终态为国金证券2号/借/正回购/1D/18500万/1.51%/外贸信托—3号。

逆case26只在K545原文明示0.89亿、2.93亿及两个本方户后展开两笔；此前拆单请求不做自动资金分配。原总量草稿在该检查点被替换，不能连总量重复统计。取消与拆分替换有不同含义。

重复投递用synthetic_11的`delivery_replay`：canonical messages中的ID唯一，重复投递同ID不重复加量，也不能把较早消息重放成回滚。每次投递另附`expected`。synthetic_12相同文本但不同ID/时间表示两次明确加量，不能按整句去重。跨日两例分别明确“今日另起”和“更正昨日”，**不擅自定义无明确关联时的跨日继承、过期或TTL政策**。

`source-inventory`统一`expectation_available=false`，不是评分输入；即使已标注原例在清单中也仅作来源索引。必须使用`cases.jsonl`里`expectation_available=true`的记录；未标注清单的`expected_final=[]`绝不能解释为“预期无询价”并记通过。synthetic_13有逐步空预期且明确标注，才是真正的“无可绑定询价”测试。

## 重建与验证

在项目根目录执行：

```bash
PYTHONDONTWRITEBYTECODE=1 python3 scripts/build_context_dataset.py
PYTHONDONTWRITEBYTECODE=1 python3 scripts/build_context_dataset.py --check
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s datasets/context -p 'test_*.py' -v
```

只用标准库，不联网、不调用模型、评分器或产品，不改原gold。构建器只写本目录四个生成文件，`--check`在内存重建并比较字节。构建验证涵盖来源清单、每消息检查点、字段证据前缀、状态完整性、方向及多笔唯一性、重复幂等和确定性。负例验证器测试故意植入未来证据、缺对手户confirmed、冲突confirmed、重复ID及旧消息回滚，须全部拒绝。

## 报主控的待决项和边界

- 逆case2：3700w与最终1.07亿关联不清；逆case5：提到“原先两笔”且有缺图；逆case22：1.585与1.58%更正关系。本期仅留原始序列与原因，等待业务裁决。
- 逆case31 K682实际含9200万和10300万两笔，不能因只读首行当作单笔减量；该例尚未逐字段标注。
- 群聊未明确引用、无时间边界的跨日含糊关联、撤回标记对历史版本的具体规则尚需主控确定；本期不扩写用户口径。
- 本目录不实现分户算法、持久化、生产去重、采集、模型解析或评分；未执行真实模型、真实企点回放、业务验收与性能测试。

本期停止条件是来源保真、人工预期有据且可重建、自检通过；产品链路通过必须由后续独立回放提供证据。
