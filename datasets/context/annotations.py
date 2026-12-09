"""独立人工答案。这里只展开明确写出的预期，不解析消息、不读取被测程序。

金额单位万，利率单位百分数。refs 是源 K 单元格或合成消息编号。
辅助函数仅压缩人工标注的重复结构；所有语义值和状态均由标注者给定。
"""
from datetime import datetime, timedelta

KEYS = {"own": "our_account_raw", "direction": "funding_direction", "repo": "huaxia_repo_direction",
        "tenor": "tenor", "amount": "amount_wan", "rate": "rate_pct", "cp": "counterparty_account_raw"}


def at(value, *refs, note=None):
    return value, list(refs), note


def patch(ref, status, **values):
    result = {"status": at(status, ref)}
    for short, value in values.items():
        item = value if isinstance(value, tuple) else at(value, ref)
        result[KEYS[short]] = item
        if short == "direction":
            result["huaxia_repo_direction"] = at(
                {"借": "正回购", "出": "逆回购", None: None}[item[0]], *item[1], note=item[2])
    return result


def step(ref, note="", remove=(), **records):
    return ref, {"records": records, "remove": list(remove), "note": note or "按明确关联的原文更新当前笔。"}


def spec(tags, *steps, review_notes=(), replay=None):
    result = {"tags": tags.split(), "transitions": dict(steps), "review_notes": list(review_notes)}
    if replay is not None:
        result["replay"] = replay
    return result


def synthetic(number, title, lines, answer, times=None, senders=None):
    cid = f"synthetic_{number:02d}"
    conversation = f"fixture-s{number:04d}"
    start = datetime.fromisoformat("2026-11-14T09:00:00+08:00")
    messages = []
    for i, (direction, text) in enumerate(lines):
        ref = f"m{i+1:02d}"
        messages.append({"message_id": f"syn-{number:02d}-{ref}", "fixture_ref": ref,
                         "conversation_id": conversation, "source_account_id": "fixture-local-01",
                         "sender_id": (senders or {}).get(i + 1, "fixture-local-01" if direction == "sent" else "fixture-peer-01"),
                         "message_direction": direction,
                         "message_time": (times or {}).get(i + 1, (start + timedelta(minutes=i)).isoformat()),
                         "raw_text": text, "source": {"kind": "synthetic", "cell": None,
                                                       "time_basis": "authored_fixture_time"},
                         "image_available": False, "contains_image_placeholder": "[/pic/" in text})
    return ({"case_id": cid, "source": {"kind": "synthetic", "title": title,
                                         "unseen_variant": True,
                                         "unseen_scope": "newly_authored_not_selected_from_old_gold_not_a_claim_about_model_training",
                                         "conversation_id_basis": "fixture_route_only_not_semantic_answer_key"},
             "conversation_id": conversation, "messages": messages}, answer)


def annotations():
    originals = {}
    originals["original_positive_case1"] = spec(
        "original full_27_messages context_accumulation matched_quote collateral_no_price_change no_extra_ok borrow_requires_counterparty",
        step("K9", "只有行情；不能提前产生未来国金账户或1.85亿询价。"),
        step("K11", "同会话同对手隔夜报价K9匹配本笔；尚缺对手户，不能提前用K24补户。",
             i1=patch("K11", "draft", own="国金证券2号", direction="借", tenor="1D", amount=18500,
                      rate=at(1.51, "K9", "K11"))),
        step("K20", "打折-5/-10是对券折算信息；不得修改1.51%资金利率。"),
        step("K24", "对手户补齐即confirmed；无需等待K25的OK。周美为可选交易员，不纳入必填。",
             i1=patch("K24", "confirmed", cp="外贸信托—3号", amount=18500)),
        review_notes=["终态与用户补正及L3示例一致；L3不是消息证据。",
                      "原文账户名保留，不宣称主数据归属已验证；confirmed仅表示解析完整。"])
    originals["original_positive_case3"] = spec(
        "original price_change matched_quote bare_account no_extra_ok",
        step("K60", i1=patch("K60", "draft", own="汇盈2号", direction="借", tenor="7D", amount=30000,
                             rate=at(1.52, "K59", "K60"))),
        step("K61", i1=patch("K61", "draft", rate=1.52)),
        step("K63", "仅当前一笔询价；裸户名补为对手户，不将后续金元宝对券问句当作户更正。",
             i1=patch("K63", "confirmed", cp="添利宝")))
    originals["original_positive_case6"] = spec(
        "original context_accumulation bare_account no_extra_ok",
        step("K118", "分档行情尚不替代明确的本笔价格。",
             i1=patch("K118", "draft", own="汇盈2号", direction="借", tenor="7D", amount=16500)),
        step("K120", i1=patch("K120", "draft", rate=1.51)),
        step("K122", i1=patch("K122", "confirmed", cp="金元宝")))
    originals["original_reverse_case1"] = spec(
        "original price_change amount_decrease context_accumulation percent_display lend_optional_counterparty no_extra_ok collateral_no_price_change",
        step("K11", "对手开始明确本笔量，继承本方隔夜出资与最近价格答复；本方户仍未知。",
             i1=patch("K11", "draft", direction=at("出", "K6", "K11"), tenor=at("1D", "K6", "K11"),
                      amount=52000, rate=at(1.45, "K7", "K8"))),
        step("K13", "43？是议价问句；下一条本方明确1.43%后更新，仍不填未来户名。"),
        step("K14", i1=patch("K14", "draft", rate=1.43)),
        step("K17", i1=patch("K17", "draft", amount=12000)),
        step("K21", "完整要素已足够；逆回购允许缺少对手户，张林是可选交易员。",
             i1=patch("K21", "confirmed", own="中粮信托智睿6号", tenor="1D", amount=12000, rate=1.43,
                      cp=at(None, note="本方出资允许未提供对手户；不得从发送者机构臆造账户。"))),
        step("K23", "农行-5是质押券折扣，不是资金利率。"))
    originals["original_reverse_case7"] = spec(
        "original tenor_correction multiple_inquiries no_automatic_allocation no_extra_ok",
        step("K143", i1=patch("K143", "draft", direction=at("出", "K140", "K143"), tenor="1D", amount=6050,
                              rate=at(1.6, "K140", "K143"))),
        step("K144", "明确将同笔隔夜更正为4D。", i1=patch("K144", "draft", tenor="4D")),
        step("K147", i1=patch("K147", "confirmed", own="中粮信托智睿6号", tenor="4D", amount=6050, rate=1.6,
                              cp=at(None, note="本方出资，对手户可缺。"))),
        step("K150", "单位裁决20261114-r2：用户指定k千，3K=0.3万；另一笔单独保留，不能提前用K153的0.3亿补成3000万。",
             i2=patch("K150", "draft", direction=at("出", "K140", "K149", "K150"),
                      tenor=at("4D", "K149"), amount=0.3, rate=at(1.6, "K140", "K149", "K150"))),
        step("K151", i2=patch("K151", "draft", cp="中信信托户")),
        step("K153", i2=patch("K153", "confirmed", own="中粮信托智睿6号", amount=3000, tenor="4D", rate=1.6)))
    originals["original_reverse_case10"] = spec(
        "original amount_increase price_change context_accumulation no_extra_ok",
        step("K211", "46来5E是本笔价格提议；本方户尚未出现。",
             i1=patch("K211", "draft", direction=at("出", "K199", "K200", "K211"),
                      tenor=at("1D", "K200"), amount=50000)),
        step("K213", i1=patch("K213", "draft", rate=at(1.46, "K209", "K211", "K213"))),
        step("K214", i1=patch("K214", "confirmed", own="中粮信托未央5号", amount=50000, tenor="1D", rate=1.46,
                              cp=at(None, note="出资允许对手户未提供。"))),
        step("K216", i1=patch("K216", "confirmed", amount=61400)),
        step("K221", "原文同时给出合计6.29E；使用明示合计，不重复加1500。",
             i1=patch("K221", "confirmed", amount=62900)))
    originals["original_reverse_case14"] = spec(
        "original price_change amount_decrease percent_display no_extra_ok collateral_no_price_change",
        step("K297", "57是对提价行情的议价请求；本笔金额与户名未知。",
             i1=patch("K297", "draft", direction=at("出", "K295", "K297"), tenor=at("7D", "K295", "K297"))),
        step("K299", i1=patch("K299", "draft", rate=1.58)),
        step("K302", "3e多不是精确金额，不造出30000。",
             i1=patch("K302", "draft", amount=at(None, "K302", note="只有3e多，精确量未知。"))),
        step("K303", i1=patch("K303", "draft", amount=14000)),
        step("K305", i1=patch("K305", "confirmed", own="中粮信托福临广盈7号", tenor="7D", amount=14000, rate=1.58,
                              cp=at(None, note="出资允许对手户未提供。"))))
    originals["original_reverse_case18"] = spec(
        "original matched_quote price_change no_extra_ok",
        step("K361", i1=patch("K361", "draft", direction=at("出", "K360", "K361"), tenor="1D", amount=5500,
                              rate=at(1.5, "K360", "K361"))),
        step("K367", i1=patch("K367", "draft", rate=1.48)),
        step("K369", i1=patch("K369", "confirmed", own="中粮信托未央5号", tenor="1D", amount=5500, rate=1.48,
                              cp=at(None, note="出资允许对手户未提供。"))))
    originals["original_reverse_case26"] = spec(
        "original explicit_multiple_accounts no_automatic_allocation multiple_inquiries",
        step("K533", "尚无本方出资答复，先保留金额期限，不猜方向。",
             aggregate=patch("K533", "draft", amount=38200, tenor="7D")),
        step("K534", "安琳2026-11-14裁决：收到出不问句询问华夏是否出资，填写出/逆回购，仍为草稿；承接K533金额期限，不补户或价格。",
             aggregate=patch("K534", "draft", direction="出")),
        step("K535", aggregate=patch("K535", "draft", direction="出")),
        step("K537", aggregate=patch("K537", "draft", rate=1.5)),
        step("K541", "仅要求拆2笔，尚未给各笔金额与户名；禁止自动分配。"),
        step("K545", "按原文明示的0.89亿和2.93亿分别保留，替换未分笔草稿，不额外保留总量重复计数。",
             remove=["aggregate"],
             i1=patch("K545", "confirmed", own="中粮信托福临广盈7号", direction=at("出", "K535"), tenor="7D",
                      amount=8900, rate=at(1.5, "K537"), cp=at(None, note="出资允许对手户未提供。")),
             i2=patch("K545", "confirmed", own="中粮信托未央5号", direction=at("出", "K535"), tenor="7D",
                      amount=29300, rate=at(1.5, "K537"), cp=at(None, note="出资允许对手户未提供。"))),
        step("K547", "对方要素单两笔均明确金穗9为借入方；本方仍为出资。",
             i1=patch("K547", "confirmed", cp="金穗9"), i2=patch("K547", "confirmed", cp="金穗9")))

    pending = {
        "original_reverse_case2": ["K36的3700w与K39的1.07亿存在数量/分笔关联疑问，待业务确认，不直接套用L27。"],
        "original_reverse_case5": ["K92说原先两笔里面一笔，当前摘录未完整给出两笔关联；加300w及1.14e已保留，待业务确认。", "K99只有图片占位，无原图，不猜图中户名或金额。"],
        "original_positive_case7": ["撤回标记、追加取消与原B机构笔需逐笔业务核对；不把被撤回文本当有效完整单。"],
        "original_positive_case9": ["隔夜询价的本方具体账户与K205裸户名关联尚待确认；不因表名或发送者机构补本方户。"],
        "original_positive_case12": ["借入询价、出资行情及两户出资交错；需逐笔核对，不强合一、不自动分户。"],
        "original_positive_case13": ["K289为图片占位，原图不可用；K293文本完整单可供后续逐字段标注，本期未声明整例完成。"],
        "original_reverse_case6": ["隔夜、7D交错，隔夜明示两对手户；需逐笔标注，不自动分配至本方账户。"],
        "original_reverse_case11": ["最终明示4.5亿与2.5亿两笔；后续标注必须替换总量草稿，不能累计成14亿。"],
        "original_reverse_case21": ["明示四笔对手户与全称映射，需分别保留并核对别名；不能只出一条4亿结果。"],
        "original_reverse_case22": ["K451的1.585与K453显示1.58%的更正关系需业务确认；本期不擅自裁决。"],
        "original_reverse_case24": ["3+3+0.8亿后又提出拆笔，最终拆法不明；保留原文，不自行分配。"],
        "original_reverse_case28": ["文本折扣更正与K599图片占位需区分；无原图，不能假造图中值。"],
        "original_reverse_case31": ["K682完整原文明确9200万与10300万两笔，合计19500万；待逐笔独立标注，不误认单笔减至9200。"],
    }

    synth = []
    synth.append(synthetic(1, "分散要素、裸数字和裸户名逐步累积", [
        ("sent", "青禾稳健19号借隔夜。"), ("received", "这笔要多少万？"), ("sent", "7300"),
        ("sent", "这笔年利率多少？"), ("received", "1.463%"),
        ("sent", "这笔发哪个对手户？"), ("received", "海岳信托锦程8号")], spec(
            "synthetic_holdout context_accumulation bare_number bare_account no_extra_ok borrow_requires_counterparty",
            step("m01", i1=patch("m01", "draft", own="青禾稳健19号", direction="借", tenor="1D")),
            step("m03", i1=patch("m03", "draft", amount=at(7300, "m02", "m03"))),
            step("m05", i1=patch("m05", "draft", rate=at(1.463, "m04", "m05"))),
            step("m07", i1=patch("m07", "confirmed", cp=at("海岳信托锦程8号", "m06", "m07"))))))
    synth.append(synthetic(2, "完整借入单出现即确认，没有额外OK", [
        ("sent", "青禾稳健19号 借 7D 4725万 1.537% 发海岳信托锦程8号")], spec(
            "synthetic_holdout complete_terms no_extra_ok",
            step("m01", i1=patch("m01", "confirmed", own="青禾稳健19号", direction="借", tenor="7D",
                                 amount=4725, rate=1.537, cp="海岳信托锦程8号")))))
    synth.append(synthetic(3, "出资单缺对手户仍完整", [
        ("sent", "青禾稳健19号 出14天 0.372亿 年利率1.612%")], spec(
            "synthetic_holdout complete_terms lend_optional_counterparty no_extra_ok",
            step("m01", i1=patch("m01", "confirmed", own="青禾稳健19号", direction="出", tenor="14D",
                                 amount=3720, rate=1.612, cp=at(None, note="本方出资允许无对手户。"))))))
    synth.append(synthetic(4, "同笔改价、减量、增量、更正和取消保留历史", [
        ("sent", "青禾稳健19号借7D，6200万，1.57%，发海岳信托锦程8号。"),
        ("sent", "上面这笔利率改成1.543%，其他不动。"),
        ("sent", "这笔减到4800万。"), ("sent", "还是这笔，再增加650万，总计5450万。"),
        ("sent", "更正这笔本方户为青禾稳健20号，其余沿用。"), ("sent", "取消这笔青禾稳健20号借入，不再做。")], spec(
            "synthetic_holdout price_change amount_decrease amount_increase account_correction cancellation",
            step("m01", i1=patch("m01", "confirmed", own="青禾稳健19号", direction="借", tenor="7D", amount=6200, rate=1.57, cp="海岳信托锦程8号")),
            step("m02", i1=patch("m02", "confirmed", rate=1.543)),
            step("m03", i1=patch("m03", "confirmed", amount=4800)),
            step("m04", i1=patch("m04", "confirmed", amount=5450)),
            step("m05", i1=patch("m05", "confirmed", own="青禾稳健20号")),
            step("m06", "取消后保留最后有效要素和此前各版本，不删除记录。", i1=patch("m06", "cancelled")))))
    synth.append(synthetic(5, "两笔交错，方向和期限不得串单", [
        ("sent", "第一笔：青禾稳健19号借隔夜8100万，1.49%，发海岳信托锦程8号。"),
        ("sent", "另起第二笔：青禾稳健19号出7D 2650万，1.56%。"),
        ("sent", "第一笔隔夜金额改为7950万。"), ("sent", "第二笔7天利率更正为1.552%。"),
        ("sent", "第一笔隔夜取消，第二笔7天保持。")], spec(
            "synthetic_holdout interleaved multiple_inquiries price_change amount_decrease cancellation",
            step("m01", i1=patch("m01", "confirmed", own="青禾稳健19号", direction="借", tenor="1D", amount=8100, rate=1.49, cp="海岳信托锦程8号")),
            step("m02", i2=patch("m02", "confirmed", own="青禾稳健19号", direction="出", tenor="7D", amount=2650, rate=1.56, cp=at(None, note="出资允许缺户。"))),
            step("m03", i1=patch("m03", "confirmed", amount=7950)),
            step("m04", i2=patch("m04", "confirmed", rate=1.552)),
            step("m05", i1=patch("m05", "cancelled")))))
    synth.append(synthetic(6, "修改对象不明先澄清，不能猜最近一笔", [
        ("sent", "第一笔青禾稳健19号出1D 6200万，1.47%。"),
        ("sent", "第二笔澄江安盈7号出1D 9300万，1.48%。"),
        ("received", "其中有一笔价格改为1.46%，先别猜是哪笔。"),
        ("received", "刚才只改第一笔青禾稳健19号，第二笔保持原价。")], spec(
            "synthetic_holdout ambiguous_target needs_clarification multiple_inquiries price_change",
            step("m01", i1=patch("m01", "confirmed", own="青禾稳健19号", direction="出", tenor="1D", amount=6200, rate=1.47, cp=at(None, note="出资允许缺户。"))),
            step("m02", i2=patch("m02", "confirmed", own="澄江安盈7号", direction="出", tenor="1D", amount=9300, rate=1.48, cp=at(None, note="出资允许缺户。"))),
            step("m03", "两笔保留旧价格，均标记关联待澄清，1.46不得强加给任何一笔。",
                 i1=patch("m03", "needs_clarification", rate=at(1.47, "m01", "m03", note="保留旧值；改价目标不明。")),
                 i2=patch("m03", "needs_clarification", rate=at(1.48, "m02", "m03", note="保留旧值；改价目标不明。"))),
            step("m04", i1=patch("m04", "confirmed", rate=at(1.46, "m03", "m04")),
                 i2=patch("m04", "confirmed", rate=at(1.48, "m02", "m04"))))))
    synth.append(synthetic(7, "对券通过与折算率不修改资金价格", [
        ("sent", "澄江安盈7号借14D 4200万 1.68% 发海岳信托锦程8号。"),
        ("sent", "这笔对券：102500123 测试债券A，112600987 测试存单B。"),
        ("received", "102500123 95折通过；112600987 90折通过，折算率0.90。"),
        ("sent", "OK，对券结果收到。")], spec(
            "synthetic_holdout collateral_no_price_change collateral_ack",
            step("m01", i1=patch("m01", "confirmed", own="澄江安盈7号", direction="借", tenor="14D", amount=4200, rate=1.68, cp="海岳信托锦程8号")),
            step("m03", "95、90、0.90均是券折算率，不能覆盖1.68资金利率。")) ))
    synth.append(synthetic(8, "图片只有占位，不能猜缺失户和利率", [
        ("sent", "青禾稳健19号借隔夜6900万。"), ("received", "对手户和价格都在这张图：[/pic/missing-context-08.png]"),
        ("sent", "收到")], spec(
            "synthetic_holdout missing_image needs_clarification no_fabrication",
            step("m01", i1=patch("m01", "draft", own="青禾稳健19号", direction="借", tenor="1D", amount=6900)),
            step("m02", i1=patch("m02", "needs_clarification",
                                 rate=at(None, "m02", note="只有图片占位，无原图无法读取利率。"),
                                 cp=at(None, "m02", note="只有图片占位，无原图无法读取对手户。"))))))
    synth.append(synthetic(9, "跨日明确另起一笔，不继承昨日价格", [
        ("sent", "今天青禾稳健19号借1D 7100万 1.46%，发海岳信托锦程8号。"),
        ("sent", "今天另起一笔，昨天那笔不改：青禾稳健19号借隔夜3600万，发海岳信托锦程8号，今天价格待报。"),
        ("received", "今天这笔利率1.503%。")], spec(
            "synthetic_holdout cross_day new_inquiry no_stale_price multiple_inquiries",
            step("m01", i1=patch("m01", "confirmed", own="青禾稳健19号", direction="借", tenor="1D", amount=7100, rate=1.46, cp="海岳信托锦程8号")),
            step("m02", i2=patch("m02", "draft", own="青禾稳健19号", direction="借", tenor="1D", amount=3600, cp="海岳信托锦程8号",
                                 rate=at(None, "m02", note="明确另起且今日价格待报，不继承昨日报价。"))),
            step("m03", i2=patch("m03", "confirmed", rate=1.503))),
        times={1: "2026-11-13T15:59:00+08:00", 2: "2026-11-14T09:01:00+08:00", 3: "2026-11-14T09:02:00+08:00"}))
    synth.append(synthetic(10, "跨日明确更正昨日记录，保留原笔", [
        ("sent", "青禾稳健19号出1D 8700万 1.47%。"),
        ("sent", "更正昨天青禾稳健19号那笔记录，金额写错，改为8600万，不是今天新借出。")], spec(
            "synthetic_holdout cross_day explicit_historical_correction amount_decrease",
            step("m01", i1=patch("m01", "confirmed", own="青禾稳健19号", direction="出", tenor="1D", amount=8700, rate=1.47, cp=at(None, note="出资允许缺户。"))),
            step("m02", i1=patch("m02", "confirmed", amount=8600))),
        times={1: "2026-11-13T16:00:00+08:00", 2: "2026-11-14T09:01:00+08:00"}))
    synth.append(synthetic(11, "同消息ID重复投递不能重复加量或回滚", [
        ("sent", "青禾稳健19号出7D 4100万 1.53%。"),
        ("sent", "这笔增加700万。"), ("sent", "这笔利率改为1.521%。")], spec(
            "synthetic_holdout duplicate_delivery idempotence explicit_delta price_change",
            step("m01", i1=patch("m01", "confirmed", own="青禾稳健19号", direction="出", tenor="7D", amount=4100, rate=1.53, cp=at(None, note="出资允许缺户。"))),
            step("m02", i1=patch("m02", "confirmed", amount=at(4800, "m01", "m02"))),
            step("m03", i1=patch("m03", "confirmed", rate=1.521)),
            replay=["m01", "m01", "m02", "m02", "m03", "m02", "m01"])))
    synth.append(synthetic(12, "不同ID同文两次加量是两次有效变化", [
        ("sent", "青禾稳健19号出7D 4100万 1.53%。"),
        ("sent", "这笔增加700万。"), ("sent", "这笔增加700万。")], spec(
            "synthetic_holdout repeated_text_distinct_ids explicit_delta amount_increase",
            step("m01", i1=patch("m01", "confirmed", own="青禾稳健19号", direction="出", tenor="7D", amount=4100, rate=1.53, cp=at(None, note="出资允许缺户。"))),
            step("m02", i1=patch("m02", "confirmed", amount=at(4800, "m01", "m02"))),
            step("m03", i1=patch("m03", "confirmed", amount=at(5500, "m01", "m02", "m03"))))))
    synth.append(synthetic(13, "无关联的裸数字户名不形成完整询价", [
        ("received", "1.49"), ("received", "海岳信托锦程8号"), ("sent", "好")], spec(
            "synthetic_holdout unbound_fragments no_fabrication", step("m01", "没有询价、方向或最近问题，不能凭数字创建完整单。"))))
    synth.append(synthetic(14, "明确分两笔保留，禁止自动合并或再分户", [
        ("sent", "两笔出资：青禾稳健19号出7D 2300万，1.54%；澄江安盈7号出7D 3700万，1.55%。两笔分开保留。"),
        ("sent", "澄江安盈7号那笔期限更正为14D，其余不动。")], spec(
            "synthetic_holdout explicit_multiple_accounts no_automatic_allocation tenor_correction multiple_inquiries",
            step("m01", i1=patch("m01", "confirmed", own="青禾稳健19号", direction="出", tenor="7D", amount=2300, rate=1.54, cp=at(None, note="出资允许缺户。")),
                 i2=patch("m01", "confirmed", own="澄江安盈7号", direction="出", tenor="7D", amount=3700, rate=1.55, cp=at(None, note="出资允许缺户。"))),
            step("m02", i2=patch("m02", "confirmed", tenor="14D")))))
    synth.append(synthetic(15, "无关广播与第三方消息不覆盖当前笔", [
        ("sent", "青禾稳健19号借隔夜5600万，1.47%，发海岳信托锦程8号。"),
        ("received", "群发行情：出7D 2亿，1.65%。"),
        ("received", "我是另一家对手，出隔夜1.39%，不是你们刚才那笔。")], spec(
            "synthetic_holdout unrelated_broadcast third_party_isolation no_stale_price",
            step("m01", i1=patch("m01", "confirmed", own="青禾稳健19号", direction="借", tenor="1D", amount=5600, rate=1.47, cp="海岳信托锦程8号")),
            step("m03", "第三方行情不覆盖已明确绑定的当前笔。")), senders={3: "fixture-peer-02"}))
    synth.append(synthetic(16, "完整外观但金额冲突，澄清后才完整", [
        ("sent", "青禾稳健19号借7D，金额写的是6200万，也写了6800万，哪个正确待核；利率1.55%，发海岳信托锦程8号。"),
        ("sent", "上面那笔金额以6800万为准，6200万写错。")], spec(
            "synthetic_holdout conflicting_terms needs_clarification amount_correction no_extra_ok",
            step("m01", i1=patch("m01", "needs_clarification", own="青禾稳健19号", direction="借", tenor="7D", rate=1.55, cp="海岳信托锦程8号",
                                 amount=at(None, "m01", note="同笔6200/6800冲突且明确待核，不猜金额。"))),
            step("m02", i1=patch("m02", "confirmed", amount=6800)))))
    synth.append(synthetic(17, "借方有OK但缺对手户仍不完整", [
        ("sent", "青禾稳健19号借14D 8300万，1.63%。"), ("received", "OK"), ("sent", "好")], spec(
            "synthetic_holdout borrow_requires_counterparty ack_not_completeness",
            step("m01", i1=patch("m01", "draft", own="青禾稳健19号", direction="借", tenor="14D", amount=8300, rate=1.63)))))
    synth.append(synthetic(18, "取消后收到好，不自动复活", [
        ("sent", "青禾稳健19号出7D 3300万，1.53%。"), ("sent", "上面这笔取消。"), ("received", "好")], spec(
            "synthetic_holdout cancellation ack_no_reopen",
            step("m01", i1=patch("m01", "confirmed", own="青禾稳健19号", direction="出", tenor="7D", amount=3300, rate=1.53, cp=at(None, note="出资允许缺户。"))),
            step("m02", i1=patch("m02", "cancelled")))))
    return originals, synth, pending
