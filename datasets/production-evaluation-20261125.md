# 华夏名称匹配与原文证据独立评估集（2026-11-25）

安琳本次授权范围内新增固定评估集，共80案。机构、账户、产品、人名、债券及电话均为虚构示例；网址使用保留的 `.invalid` 域。没有读取旧gold或既有实际返回，也没有使用产品函数或模型生成标准答案。已读取公开合同、接口结构及既有验收约定以确定字段名；新例的预期由原文含义、人工主数据事实和人工算术独立制定。

`origin=synthetic_unseen` 表示独立新增合成案例，不表示随机盲测，也不保证风险类别从未被测试。名称匹配组有意重测已知风险，不能外推真实客户户名覆盖率。

**当前状态：完成样本编写及静态校验；模型调用次数为0，业务正确率及模型准确率未测。** 本文件是待执行评估协议，不是已完成的甲方评审报告。真实运行和最终报告由主控负责。

| suite | 案例范围 | 固定案数 | 默认执行方式 | 可证明的范围 |
|---|---|---:|---|---|
| entity_matching | ER-001～ER-032 | 32 | 固定原文字段调用实体模块 | 指定快照下的身份匹配行为 |
| source_gate | SG-001～SG-024 | 24：允许12、拒绝12 | 固定候选注入证据闸门 | 候选证据的放行与拦截 |
| live_dify | LD-001～LD-024 | 24案、39条消息、39个检查点 | 本地真实Dify工作流 | 实际公开输出、模型覆盖及引用修改 |

实体组同时提供message与完整快照，可用于额外Dify集成重放；默认模块成绩不能当成模型抽取成绩。如主控增加重放，须单列执行方式、分母及实际节点证据，不能把预设entity_queries注入模型后称为模型识别结果。source_gate组始终属于**人工候选模块测试，不是实际LLM输出**。

## 文件、输入与隔离

- 数据文件为 `production-evaluation-20261125.jsonl`，每行一个完整JSON对象，不是按消息拆行。
- 所有行具有case_id、suite、origin、expected_kind、execution_mode、case_isolation、input、expected、title和rationale。
- ER/SG输入使用message；LD使用有序messages。所有案例的source_account_id、conversation_id独立，消息ID在全文件唯一。
- 每案初始state和history为空。只在同案同轮内传递真实工作流返回状态；禁止共享跨案focus、历史、引用映射或主数据缓存。再次执行某案必须从第一条消息重置重跑。
- reply_to_message_id只指向同案此前消息；LD-021的 `external-missing-quote` 是唯一故意无法解析的引用，不可补造目标消息。
- 全部消息为text，不需要图片、真实工作账号、网页访问或外发。`.invalid` URL仅作为消息内容，不应抓取。
- master_data为每案独立版本的快照对象。Dify适配器按正式合同序列化为master_data_json；不得修改消息内容、删除冲突主数据或补造业务字段。
- LD空主数据为有意设计：该组评分解析与引用，不要求标准名称成功匹配，不证明生产业务可放行。
- received消息按本地方向评分；sent发送方即本地。不得把虚构机构替换成任何真实机构。

## 实体组：expected.entity_matches

执行方式为 `entity_module`。input.entity_queries人工给定field、raw_name、entity_type及可选context；这些是固定模块输入，不是被测模型的抽取成果。逐项调用公共 `resolve_entity(raw_name, entity_type, master_data, context=...)`，将query.field附在返回行上形成entity_matches。message保留该字段所在业务原文，供追溯或额外Dify重放。

仅比较expected中给出的必要字段。以field、raw_name、entity_type选择目标返回行，必须一一匹配且存在；不能遇到缺失行就跳过。

- 普通键精确比较；null要求实际存在且为空，不等同于字段缺失。
- `match_status_one_of` 表示允许的状态集合。
- `candidate_entity_ids` 表示candidates中entity_id的无序精确集合，不是可选提示；不得有重复ID。
- snapshot_version必须回传该案快照版本。
- 只有matched允许entity_id/standard_name非空；其余状态必须为空。
- 不锁死分数、排序、方法名或理由文案，不把相似度当概率。

ER-021故意含同ID同版本不同内容；ER-019/020/022/023故意含历史版本。禁止预处理时去重、剔除旧行或自动清洗，否则失去验收意义。ER-024～031含冲突审核别名；审核标记不能抵消数字、法人或代码矛盾。

必要公开字段路径包括 `entity_matches[].field/raw_name/entity_type/match_status/entity_id/standard_name/snapshot_version` 及 `entity_matches[].candidates[].entity_id`。若另作Dify重放，实际公开输出可能在多个业务视图重复出现同一字段：必须按公开result_path标明来源、分别保存，不能混合去重后隐去不同视图的错误；该额外口径由主控在运行前冻结。

## 候选组：expected.allow

执行方式为 `injected_candidate_module`。每案candidate_origin明确为 `hand_authored_injection_not_llm`。

调用 `verify_repo_source(candidate_fields, message.raw_text)`；不得调用LLM生成、修正或补足candidate_fields。当前公开函数返回status而非allow，评分适配器只做字段映射：status为grounded时allow=true，status为rejected时allow=false。未知状态、异常或无返回都是执行失败，不能默认为false并把负例算通过。

expected.issues=[]要求没有问题；issues_contains要求返回issues包含列出的字面问题代码，可包含其他问题。allow=true仅表示给定字段有正文证据，不证明抽取完整、资金方向正确、主数据匹配完成或可以成交。

SG-001～012为允许组，SG-013～024为拒绝组。覆盖单位换算、千分位、金额小数、票息/回购利率、券面/本金、抵押品关键词，以及日期、时间、电话、券码、产品序号、折扣、bp和URL数字。SG-024即使当前闸门尚不支持，也必须保留失败，不能修改答案或移出分母。

## Dify组：公开检查点与评分运算

执行方式为 `real_dify_workflow`。不得注入模型事件或candidate_fields替代真实执行。expected.checkpoints按after_message_id绑定对应公开响应；评分只读取Dify实际返回的result_json。允许解码JSON字符串，不允许从state、内部inquiries或本地重算结果补齐缺失字段。真实state可作为不透明的后续请求输入，不能评分。

每个检查点全部断言满足才通过；全案所有消息及检查点通过才算全案正确。期望省略的字段不评分；null为明确要求空值。以下是本数据文件的评分协议，runner须显式支持，不能静默忽略未知操作：

| 字段或操作 | 约定 |
|---|---|
| path | 点号公开路径，可含零基索引，例如 `operations[0]`；必需路径不存在即失败 |
| where | 对path数组按点号字段过滤，值为字面量或 `{"$ref":"q1"}` |
| select_path | 从选中的行提取子字段；除all_equal外必须恰好一行，零行或多行失败 |
| eq | JSON精确相等；数值按十进制值比较，bool不能视作数字，禁止NaN/Infinity |
| count_eq | 数组长度必须等于value |
| contains_object | 对象必要字段递归部分相等，未列字段不评分；类型必须相符 |
| contains | 数组包含value字面成员 |
| all_equal | 逐行检查select_path等于value；允许空数组，仅用于未知引用“没有已应用修改” |
| none_prefix | 递归检查公开issues内全部字符串，不得以value中的任一问题代码开头；issues必须存在且为数组 |

bindings只从当前检查点公开business_records筛选唯一一行并取非空quote_id，在该检查点断言之前登记。q1/q2只在本案内有效，不得重新绑定；不同名字绑定的quote_id必须不同。`{"$ref":"q1"}` 替换为已登记公开ID；未定义引用即失败。禁止从当前focus或内部state构造预期ID。这样既不固定实现生成的哈希ID，也能验证引用是否指向原报价。

实体组candidate_entity_ids和Dify组where都不依赖数组排序。LD-019、LD-023用第二条公开消息的新金额/利率唯一筛选q2，再检查其与q1不同。operations[0]用于只有一个金融字段修改的案例，不要求operation/unit枚举固定，但field/old_value/new_value必须正确。

修改计算答案为人工算术：

| 案例 | 人工预期 |
|---|---|
| LD-013 | 4500+350=4850万元 |
| LD-014 | 6300−450=5850万元 |
| LD-015 | 总额替换为1.06亿元，即10600万元 |
| LD-016 | 1.41%+3bp=1.44% |
| LD-017 | 1.52%−2bp=1.50% |
| LD-018 | 利率绝对替换为1.46% |
| LD-019 | 第一笔4000+600=4600万元，第二笔9000万元不变 |
| LD-022 | 5500+200−50=5650万元 |
| LD-024 | 4900+100=5000万元，“收到”不解除复核 |

金额单位万元，rate_pct单位为百分点。所有计算修改仍为needs_clarification候选，不能据此确认成交。source_clean断言只禁止正确显式值被公开issues误判为无来源，不要求不相关告警全部消失。LD-009～012中网址、会议及债券资料数字不得虚构回购业务。

## 分母、模型证据与甲方报告

1. 固定Dify分母为24案、39条消息、39个检查点。分别报告全案正确率、消息/检查点正确率、执行成功率。超时、API错误、节点失败、缺少公开结果均留在原分母；不可用成功返回数作总分母。
2. 调用Dify成功不证明经过模型。逐消息保存workflow_run_id、workflow_id、实际模型节点ID及执行状态、provider/model、原始输入输出与延迟。代码快速路径须单列code_path；没有模型节点证据时不能算已验证LLM。
3. 模型覆盖率=有真实成功模型节点证据的消息数/39。模型子集正确率同时报告分子、分母、失败数和未执行模型数；不能称24案全部验证了模型。需要补足覆盖时，按主控已授权方案执行，并保留原来的失败和快速路径记录，不改本集制造通过率。
4. 实体模块分母32；候选闸门分母24，并分允许12、拒绝12，分别报告误拒率和漏放率。禁止合并成80条模型准确率；注入候选不能冒充模型实际产生的幻觉。
5. 每轮冻结数据SHA256、源码/DSL哈希、主数据版本、服务实例、模型实际身份、开始结束时间、每次尝试和最终公开返回。修复前后版本分开，首轮失败不覆盖；重跑按全案隔离。延迟p50/p95/p99须注明包含范围，不能只留最快尝试。
6. 甲方报告按已验证、失败待修、未执行、真实数据/现场待验区分，分栏展示人工期望、模块结果、Dify公开结果、模型实际结果和代码快速路径。标准答案封存；实质歧义更改须记录理由及旧哈希，不根据运行结果倒推答案。
7. 本集全部合成，真实标准数据尚未提供。不能外推真实名称覆盖率、99.999%精度、现场安装、真实业务账号或生产交易能力。未授权消息外发或成交。

## 本轮静态交付标识

- 数据文件：production-evaluation-20261125.jsonl
- SHA256：7706357f7451420b2c2b560593e07491675721a626343d8e593346530a9e4db9
- 案例：80；实体32、闸门24、真实Dify24。
- Dify待执行消息/公开检查点：39/39。
- 本轮未调用模型、未调用产品函数评分，未修改旧gold、产品、测试或runner。

- 标注修订：仅SG-008的2k换算更正为0.2万元；完整v1副本及原因见 [标注审计](production-evaluation-annotation-audit-20261125.md)。修订版待主控最终冻结。
