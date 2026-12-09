# R4冻结后独立留出评估协议（2026-11-25）

安琳授权新增20案独立留出，全部为live_dify完整工作流案例。本说明仅披露接口和计分口径，不展示原文、具体标准名称、金额或单案答案。主控在R4冻结之前不得读取JSONL原文及expected；冻结后由runner执行并保留首次结果，不能依据本留出结果继续调整本轮规则、提示词或分支。

## 交付范围与当前状态

- 数据：production-holdout-20261125.jsonl。
- 固定20案，27条消息，27个公开检查点；每条消息均有对应检查点。
- 10案提供非空、独立版本的标准主数据，并在完整流程中检查原文户名抽取、机构归属和entity_matches；另外10案也执行完整工作流，不使用独立实体query或固定候选注入。
- 每案均提供明确角色和可证事实说明，放在title及rationale中；机构、账户、产品、机构ID均为虚构，URL使用保留的.invalid域。
- 本轮仅写这两个文件；只读取既有评估schema说明，没有读取当前产品源码或实际返回，没有调用产品函数、模型、Dify或其他服务，没有根据实际结果挑选简单案例。
- 既有80案、旧gold、产品、runner和测试文件均未修改。用户提供的R3汇总不作为留出答案来源。
- 当前仅静态结构、单位算术、引用与标注一致性核验完成；20案功能结果、实际模型覆盖和准确率均未测。

## 沿用的schema

沿用production-evaluation-20261125.md所定义的数据结构及断言运算，未新增操作符：

| 层级 | 字段 |
|---|---|
| 案例 | case_id、suite、origin、expected_kind、execution_mode、case_isolation、title、rationale |
| 固定标签 | suite=live_dify；origin=synthetic_unseen；expected_kind=public_conversation_checkpoints；execution_mode=real_dify_workflow |
| 输入 | input.messages、input.master_data、input.initial_history |
| 消息 | message_id、source_account_id、conversation_id、sender_id、message_direction、message_time、raw_text、content_type、source_text_complete；部分消息含reply_to_message_id |
| 标准快照 | version、records；每条记录含entity_id/entity_type/name/aliases/reviewed/version/metadata |
| 检查点 | expected.checkpoints[].after_message_id/assertions/bindings |
| 断言 | path、op、value，以及可选where/select_path |

所有案例从空状态开始，使用独立source_account_id和conversation_id。message_id全文件唯一；引用只指向本案此前消息，不能使用上一案例的focus或公开ID。每轮重跑都需重置整案，只传递同案真实返回的后续状态。

只评分Dify返回的公开result_json，使用business_records、amendment_results、entity_matches、message_analysis及issues。state只可作为后续请求的不透明输入，禁止从内部state补答案，也不准调用本地解析器代替模型或Dify结果。

## 完整流程实体断言

含主数据的案例均通过普通文本消息明确登记本方询价，并给出户名、角色和金融条件。快照仅传入master_data_json；消息里提到的名称必须由实际工作流抽成合法raw字段。没有input.entity_queries，没有input.candidate_fields，没有预制模型事件。

- 必要原文字段为our_account_raw、counterparty_account_raw、counterparty_institution_raw；同时在公开business_records.fields检查原文及金融事实。
- 产品本身作为account主数据，通过metadata.product_id关联。不要求模型生成product_name_raw，也不把metadata.product_id注入模型抽取字段。
- 实体行用公开result_path和field定位：current_results[0].fields.<原文字段>。这些案例明确要求单笔询价，定位该公开询价的匹配行应恰好一条。它是公开输出路径，不是内部state路径。
- 存在性由count_eq=1单独验证；随后all_equal核对同field全部公开匹配行的raw_name/entity_type/match_status/entity_id/standard_name/snapshot_version，防止业务视图之间出现相互矛盾的身份结论。
- all_equal本身沿用原协议允许空数组的语义，但实体案例前置count_eq=1，不允许以缺失全部匹配行而空集通过。
- 需要候选的案例还核对candidates长度，唯一候选时核对candidates[0].entity_id。不锁定分数、概率、理由文本或算法细节。
- 未命中、冲突、失效或待复核不能写入非空entity_id/standard_name。相似原文不能被改写成标准全名再冒充raw。
- 如runner不支持上述公开路径或已有操作符，必须报告适配器失败，不能静默忽略断言；不得为了通过而退回独立实体模块测试。

## 数值、引用与可证事实

每案rationale说明本方/对手角色、方向依据、哪些值可从当前原文证明、哪些可由经过验证的引用推导。缺失的信息不强求补齐，也不允许按当前产品限制降低应有的原文约束。

单位沿用用户合同：1k=1000元=0.1万元，1kw=1000万元，1e=10000万元；金额输出单位万元。rate_pct为百分点，1bp=0.01个百分点。数值断言按Decimal语义比较，bool不得视作数字，拒绝NaN/Infinity。

引用案例通过bindings从公开business_records选中唯一quote_id，再用$ref比较。q1/q2不得相同；先登记当前检查点bindings，再执行该检查点断言。明确另开新单、引用原单修改、只催阅三种意图按原文分别评分，不以当前focus替代引用目标。

计算修改保持needs_clarification，候选值不表示成交。检查公开candidate_fields及operations.old_value/new_value；保留原34/80案既有评分边界，不用内部状态判定通过。

## 冻结、分母与真实模型证据

1. 主控先冻结R4源码、DSL、提示词、模型配置、schema适配器及部署身份，记录各自哈希或版本。之后才读取JSONL，核对本文件所列哈希并执行；本文件不能证明R4已经冻结。
2. 固定分母为20案、27条消息、27个检查点；完整主数据子集分母为10案。首轮超时、节点错误、解析失败、缺少公开字段都计入固定分母，并另列执行状态。
3. 每条保存真实workflow_run_id、workflow_id、模型节点执行证据、provider/model、原始输入输出及延迟。走快速代码路径的消息单列，工作流调用成功不能冒称模型已执行。
4. 报告本留出独立成绩和模型覆盖率，不混入80案或既有基线准确率。模型覆盖率分母为27；模型实际成功子集正确率同时披露分子/分母、节点失败和未走模型数。
5. 实际输出有错，保留本轮失败作为留出结果，不能根据留出结果再调本轮规则、提示词、输入措辞或主数据。不允许在修复后反复跑本集并继续称其为未见留出。
6. 若必须后续修复，应另立研发轮次，明确本集已被查看；本轮冻结版结果保留，不覆盖首轮证据。

## 标注错误的独立业务规则审计

本轮预期来自用户合同、人工构造的主数据事实及人工算术，未以当前产品返回为答案。静态自检与运行效果必须区分，不能把自检称为另一名独立评审者的业务审查。

如后续发现可能错标，停止该项结论判定并提交独立业务规则审计：记录case_id、原字段/原值、用户合同依据、修订建议、发现时间与是否已查看运行结果；保留修订前完整副本及哈希。审计者应按业务合同判断，不能以“产品当前这样返回”为修订依据。确认错标后另记修订版和原分母状态，不私下修改本轮gold、不把该项直接移出分母，也不以此扩大本轮规则调整范围。

## 静态交付标识

- JSONL SHA256：64be0ca3e4ee672011f9ee59f42ab1d793c096a19f85a35d975c24b9d22c9f1d
- 案例20；非空主数据案例10；消息27；公开检查点27。
- 尚未运行模型或产品。主控冻结R4后执行并报告首次结果。
