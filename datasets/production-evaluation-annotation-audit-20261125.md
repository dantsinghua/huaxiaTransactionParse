# 评估集标注审计（2026-11-25）

## 修订001：SG-008的k单位换算

- 发现时点：本80条评估集实际测试前。依据主控本轮明确通知，这80条尚未真实执行；已启动的其他基线/增强运行不属于本80条的测试证据。
- 发现方式：主控在单位核对时指出确定标注错误，独立验收方按用户原单位合同重新人工验算。没有读取或利用模型实际返回调整答案。
- 用户合同：k表示千元；万元为10000元。因此2k = 2000元 = 0.2万元，原200万元标注错误。
- 修订字段：SG-008.input.candidate_fields.amount_wan，200 → 0.2。
- 保持不变：原文“这笔出2k，隔夜，利率1.22%。”、rate_pct=1.22、expected.allow=true、expected.issues=[]及该案其他全部字段。
- 含义：这是一条固定候选正例，把注入候选金额改为正确单位换算值；没有把原错误候选200万元改判为可放行，也没有修改产品闸门规则。
- 范围：其余79案逐行字节不变，80案排序、分组、消息数及检查点分母均不变。未修改旧gold、产品、测试或runner。
- 本轮执行：仅文件核对和Decimal算术验算；没有调用产品判定函数、Dify或任何模型。这不是根据模型结果拟合预期。
- 留出样本：未生成。等主控最终冻结后再安排20条真正新留出样本，不在本次修订中提前创建。
- 记录时间（UTC）：2026-11-24T16:36:10.695400+00:00

## 版本与完整副本

| 版本 | 文件 | SHA256 |
|---|---|---|
| v1，修订前完整80案，保留原错误 | [production-evaluation-20261125.v1.jsonl](production-evaluation-20261125.v1.jsonl) | d4b44aef50111ea59155e7b5008d6132affcdc786249946e24148655f0bee477 |
| v2，标注修订001，待主控最终冻结 | [production-evaluation-20261125.jsonl](production-evaluation-20261125.jsonl) | 7706357f7451420b2c2b560593e07491675721a626343d8e593346530a9e4db9 |

v1为修改前整文件的逐字节副本，不应作为当前运行输入。主控runner使用主文件，并冻结上述新哈希。说明文件仅同步当前哈希及此审计链接，不改变评分协议。

## SG-008修订前原始行副本

```json
{
  "case_id": "SG-008",
  "suite": "source_gate",
  "origin": "synthetic_unseen",
  "expected_kind": "fixed_candidate_gate",
  "execution_mode": "injected_candidate_module",
  "title": "k单位换算",
  "rationale": "只判断已给定候选字段是否有正文证据；allow不表示业务许可或成交。",
  "case_isolation": "fresh_conversation_and_empty_state",
  "input": {
    "message": {
      "message_id": "SG-008-m1",
      "source_account_id": "synthetic-SG-008-local",
      "conversation_id": "synthetic-SG-008-conversation",
      "sender_id": "synthetic-SG-008-local",
      "message_direction": "sent",
      "message_time": "2026-11-25T09:01:00+08:00",
      "raw_text": "这笔出2k，隔夜，利率1.22%。",
      "content_type": "text",
      "source_text_complete": true
    },
    "candidate_fields": {
      "amount_wan": 200,
      "rate_pct": 1.22
    },
    "candidate_origin": "hand_authored_injection_not_llm",
    "gate_entrypoint": "huaxia.source_evidence.verify_repo_source"
  },
  "expected": {
    "allow": true,
    "issues": []
  }
}
```

## 核验结果

- 原80案中的79案逐行字节一致。
- SG-008只有input.candidate_fields.amount_wan改变，expected对象整体不变。
- 2 × 1000 ÷ 10000 = 0.2，使用Decimal核算通过。
- 仍为实体32案、固定候选闸门24案（允许12、拒绝12）、真实Dify24案；Dify39条消息、39个公开检查点。
- 上述结果是静态核验，不表示80案已运行、通过或模型准确率已验证。

## 修订002：R4留出HO-004评分器的选中列表计数（非gold修订）

### 发现与独立合同核查

R4留出实际运行后，主控报告候选版原评分为22/27；其中HO-004的公开响应已返回ambiguous和两个候选，却因评分器对外层选择列表计数而被误报。独立核查既有schema说明第66、68行确认：使用select_path时必须恰好选中一行，再比较该行所选字段的数组长度；没有select_path时才比较筛选后行数组的长度。

原断言未改：path=entity_matches，where限定公开询价的our_account_raw，select_path=candidates，count_eq=2。selected返回形状为[[candidate1,candidate2]]；旧代码计算外层长度1，误判失败。此问题属于评分器实现错误，不是标注错误，也不是模型需要重跑。

### 最小修复与边界

- 仅修改scripts/test_production_accuracy_dify.py的count_eq分支：存在select_path时先验证唯一选中行，再对该行列表字段计数。
- 零个或多个选中行均失败；非列表字段、缺失字段及候选数量错误仍失败，不合并多个行的候选，不把缺失行当作空候选列表。
- 唯一行的空候选列表可正确满足count_eq=0；没有select_path的行数比较保持原逻辑。
- selected、其他断言操作、既有80案及20案的业务期望和产品规则均未在本次改动中调整。此前80案和20案gold文件保持原字节。
- tests/test_production_evaluator_integrity.py新增8项反例/边界测试，原8项测试保持不变。先运行旧评分器得到8次失败事件（包括非列表类型子用例），修复后16项测试全部通过；Python静态语法检查通过。

### 对同一批已保存响应的只读重新评分

输入使用outputs/真实Dify准确率验证-20261125/独立留出-r4/results.jsonl内的原始公开result，按原案例消息顺序重建评分绑定；不调用模型、Dify、业务解析器或交易接口，不修改已保存响应中的matched/differences。

| 变体 | 原保存评分/旧评分器复现 | 新评分器只读重新评分 | 变化 |
|---|---|---|---|
| baseline-context | 14/27 | 14/27 | 无 |
| candidate-context | 22/27 | 23/27 | 仅HO-004-m1从评分失败改为通过 |

仍失败的4个检查点为HO-008-m1、HO-012-m1、HO-016-m2、HO-016-m3。它们全部保留在27个检查点分母内，没有排除难例或宣称业务全绿。产品3类缺口的修复由主控在后续研发轮次处理，本轮只处理评分器。

**23/27是对原始R4响应的评分更正，不是模型重跑，也不是新一轮真实Dify通过率。** 原results.jsonl、summary.json、manifest.json均未覆盖；原评分22/27继续保存在原文件中。本节记录独立重新评分结果，后续报告必须同时区分原评分、修正评分与未来真实重跑。

### 可复核版本与哈希

| 对象 | SHA256 |
|---|---|
| 修复前评分器（现存R4归档副本） | f95a956a40d528b4eb50b270682054ee8045be9563673ed1a5b41eaedd9be437 |
| 修复后scripts/test_production_accuracy_dify.py | 832793d5757140cf8b4961fed2a821365feb0af8463482d42278bb517fddcfe4 |
| tests/test_production_evaluator_integrity.py | c0a7fa62eac5caaf60e51831b3285070f821aad07d075375fcae98c83bf0b838 |
| R4留出原results.jsonl | f83b2c682a27187a697352416973e2563009146ada130530c3a7e3ed8c9158f9 |
| R4留出原summary.json | b9b6f4f05dc768e7af7636e56fa4a4788e1b7662822e59596b606cb18f31eb7c |
| R4留出原manifest.json | 450ffd415615f9ea624f387d895bce4a5537a58c2cfb22e374126264153f7182 |
| 80案gold（不变） | 7706357f7451420b2c2b560593e07491675721a626343d8e593346530a9e4db9 |
| 20案留出gold（不变） | 64be0ca3e4ee672011f9ee59f42ab1d793c096a19f85a35d975c24b9d22c9f1d |

修复前评分器副本已由主控保存在artifacts/production-readiness-20261124/source-r4-before-holdout-fixes/scripts/test_production_accuracy_dify.py，本次只核对哈希，未覆盖该副本。

验证命令：PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p test_production_evaluator_integrity.py -v，结果16/16通过。另对54条已保存R4响应（两个变体各27条）完成只读评分复核，输入文件及gold前后哈希一致。

R4留出已被查看，后续只能作为已见回归。本次未生成下一轮新留出，未修产品，未调整任何gold或业务预期；下一轮真正新留出另行安排。
