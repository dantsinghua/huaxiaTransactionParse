"""安琳的引用定位及量价修改合同：独立公开接口验收，不调用模型、不改旧金标。

仅通过 prepare_context 串联 message_json / state_json。预期取自用户合同，
不从产品解析器计算；缺接口、fast=no、猜目标或自动解除复核均应直接红灯。
operation/unit/target_resolution 的具体枚举尚未约定，验证其存在与非空，
数值则按万元、百分点验证。安全拒绝不允许回退到最新报价。
"""
import copy
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from huaxia.context_workflow import prepare_context


def message(mid, text, time="15:01:00", **extra):
    value = dict(
        message_id=mid, raw_text=text,
        source_account_id="amendment-acceptance-local",
        conversation_id="amendment-acceptance-conversation",
        sender_id="amendment-acceptance-local", message_direction="sent",
        message_time=f"2026-11-17T{time}+08:00",
        source_text_complete=True, content_type="text",
    )
    value.update(extra)
    return value


class ContextAmendmentsAcceptance(unittest.TestCase):
    def setUp(self):
        self.state_json = "{}"
        self.result = None

    def send(self, msg, history=None):
        prepared = prepare_context(
            json.dumps(msg, ensure_ascii=False), self.state_json,
            json.dumps(history or [], ensure_ascii=False),
        )
        self.assertEqual(prepared["fast"], "yes", "合同消息必须得到确定结果，不能以模型回退代替验收")
        for key in ("result_json", "state_json"):
            self.assertIsInstance(prepared[key], str, key)
        result = json.loads(prepared["result_json"])
        self.assertIsInstance(json.loads(prepared["state_json"]), dict)
        for key in ("business_records", "message_analysis", "amendment_results"):
            self.assertIn(key, list(result), f"公开接口缺少 {key}")
        self.assertIsInstance(result["business_records"], list)
        self.assertIsInstance(result["amendment_results"], list)
        analysis = result["message_analysis"]
        self.assertIsInstance(analysis, dict)
        self.assertIn(analysis["intent"], {
            "NEW_QUOTE", "NEW_INQUIRY", "MODIFY", "REMINDER", "OTHER", "AMBIGUOUS",
        })
        self.assertIn("target_quote_id", analysis)
        self.assertTrue(analysis.get("target_resolution"), "必须公开目标定位依据或拒绝原因")
        ids = []
        for row in result["business_records"]:
            self.assertIsInstance(row["quote_id"], str)
            self.assertTrue(row["quote_id"])
            self.assertIsInstance(row["fields"], dict)
            self.assertTrue(row.get("review_status"))
            ids.append(row["quote_id"])
        self.assertEqual(len(ids), len(set(ids)), "每个独立业务记录只能有一个稳定ID")
        for amendment in result["amendment_results"]:
            for key in ("quote_id", "base_version", "version", "operations",
                        "candidate_fields", "processing_status", "applied_to_candidate"):
                self.assertIn(key, amendment)
            self.assertEqual(amendment["processing_status"], "needs_clarification")
            self.assertIsInstance(amendment["candidate_fields"], dict)
            self.assertIsInstance(amendment["applied_to_candidate"], bool)
            self.assertIsInstance(amendment["operations"], list)
            for operation in amendment["operations"]:
                for key in ("field", "operation", "old_value", "delta", "new_value", "unit"):
                    self.assertIn(key, operation)
                self.assertTrue(operation["operation"])
                self.assertTrue(operation["unit"])
        self.state_json = prepared["state_json"]
        self.result = result
        return result

    def records(self):
        return {row["quote_id"]: row for row in self.result["business_records"]}

    def seed(self, text="出7D 1亿 1.5%", mid="msg1", time="09:00:00"):
        before = set(self.records()) if self.result else set()
        result = self.send(message(mid, text, time))
        self.assertEqual(result["message_analysis"]["intent"], "NEW_QUOTE")
        new = set(self.records()) - before
        self.assertEqual(len(new), 1, "独立报价应新增且仅新增一个quote_id")
        self.assertEqual(result["amendment_results"], [])
        return new.pop()

    def two_quotes(self):
        q1 = self.seed()
        q2 = self.seed("出7D 2亿 1.6%", "msg2", "15:00:00")
        self.assertNotEqual(q1, q2)
        self.assertEqual(len(self.records()), 2)
        self.assert_terms(q1, amount_wan=10000, rate_pct=1.5)
        self.assert_terms(q2, amount_wan=20000, rate_pct=1.6)
        return q1, q2

    def assert_terms(self, qid, **expected):
        row = self.records()[qid]
        for field, value in expected.items():
            self.assertEqual(row["fields"].get(field), value, (qid, field, row))
        return row

    def assert_target(self, qid, intent="MODIFY"):
        analysis = self.result["message_analysis"]
        self.assertEqual(analysis["intent"], intent)
        self.assertEqual(analysis["target_quote_id"], qid)

    def assert_amendment(self, qid, field, old, new, delta_magnitude=None):
        self.assert_target(qid)
        self.assertEqual(self.result["processing_status"], "needs_clarification")
        amendments = self.result["amendment_results"]
        self.assertEqual(len(amendments), 1)
        amendment = amendments[0]
        self.assertEqual(amendment["quote_id"], qid)
        self.assertIs(amendment["applied_to_candidate"], True)
        self.assertIsInstance(amendment["base_version"], int)
        self.assertEqual(amendment["version"], amendment["base_version"] + 1)
        self.assertEqual(amendment["candidate_fields"][field], new)
        self.assertEqual(len(amendment["operations"]), 1)
        operation = amendment["operations"][0]
        self.assertEqual(operation["field"], field)
        self.assertEqual(operation["old_value"], old)
        self.assertEqual(operation["new_value"], new)
        if delta_magnitude is not None:
            self.assertEqual(abs(operation["delta"]), delta_magnitude)
        row = self.assert_terms(qid, **{field: new})
        self.assertEqual(row["review_status"], "needs_clarification")
        self.assertEqual(amendment["candidate_fields"], row["fields"])
        return amendment

    def assert_refused(self, before):
        self.assertEqual(self.result["processing_status"], "needs_clarification")
        self.assertFalse(self.result["message_analysis"]["target_quote_id"],
                         "不可信或有歧义的引用不得回退到focus")
        self.assertEqual(set(self.records()), set(before))
        for qid, row in before.items():
            self.assertEqual(self.records()[qid]["fields"], row["fields"])
        for amendment in self.result["amendment_results"]:
            self.assertIs(amendment["applied_to_candidate"], False)

    def test_01_morning_and_afternoon_quotes_keep_distinct_ids(self):
        self.two_quotes()

    def test_02_reply_targets_original_quote_not_latest_focus(self):
        q1, q2 = self.two_quotes()
        untouched = copy.deepcopy(self.records()[q2])
        self.send(message("msg11", "+100w", reply_to_message_id="msg1"))
        self.assert_amendment(q1, "amount_wan", 10000, 10100, 100)
        self.assertEqual(self.records()[q2], untouched)
        self.assertEqual(len(self.records()), 2)

    def test_03_reply_to_amendment_preserves_original_quote_and_latest_base(self):
        q1, q2 = self.two_quotes()
        self.send(message("msg11", "+100w", reply_to_message_id="msg1"))
        first = self.assert_amendment(q1, "amount_wan", 10000, 10100, 100)
        self.send(message("msg12", "+1000w", "15:02:00", reply_to_message_id="msg11"))
        second = self.assert_amendment(q1, "amount_wan", 10100, 11100, 1000)
        self.assertEqual(second["base_version"], first["version"])
        self.assert_terms(q2, amount_wan=20000, rate_pct=1.6)

    def test_04_add_300w_to_11100_is_11400(self):
        qid = self.seed("出7D 1.11亿 1.5%")
        self.send(message("plus", "我加300w", reply_to_message_id="msg1"))
        self.assert_amendment(qid, "amount_wan", 11100, 11400, 300)

    def test_05_subtract_100w_is_delta(self):
        qid = self.seed("出7D 1.11亿 1.5%")
        self.send(message("minus", "减100w", reply_to_message_id="msg1"))
        self.assert_amendment(qid, "amount_wan", 11100, 11000, 100)

    def test_06_add_two_bp_is_1_point_52_percent(self):
        qid = self.seed()
        self.send(message("rate-add", "加2bp", reply_to_message_id="msg1"))
        amendment = self.assert_amendment(qid, "rate_pct", 1.5, 1.52)
        self.assertIsNotNone(amendment["operations"][0]["delta"])
        self.assert_terms(qid, amount_wan=10000)

    def test_07_explicit_rate_replaces_instead_of_adding(self):
        qid = self.seed()
        self.send(message("rate-replace", "改成1.6%", reply_to_message_id="msg1"))
        self.assert_amendment(qid, "rate_pct", 1.5, 1.6)
        self.assert_terms(qid, amount_wan=10000)

    def test_08_total_1_point_14_e_is_absolute_amount(self):
        qid = self.seed("出7D 1.11亿 1.5%")
        self.send(message("total", "总共1.14e", reply_to_message_id="msg1"))
        self.assert_amendment(qid, "amount_wan", 11100, 11400)
        self.assert_terms(qid, rate_pct=1.5)

    def test_09_multistep_amendments_use_latest_candidate_and_stay_needs(self):
        qid = self.seed("出7D 1.11亿 1.5%")
        previous_version = None
        steps = (
            ("我加300w", "amount_wan", 11100, 11400, 300),
            ("减100w", "amount_wan", 11400, 11300, 100),
            ("加2bp", "rate_pct", 1.5, 1.52, None),
            ("改成1.6%", "rate_pct", 1.52, 1.6, None),
            ("总共1.14e", "amount_wan", 11300, 11400, None),
        )
        for index, (text, field, old, new, delta) in enumerate(steps, 1):
            with self.subTest(text=text):
                self.send(message(f"step-{index}", text, f"15:{index:02d}:00",
                                  reply_to_message_id="msg1"))
                amendment = self.assert_amendment(qid, field, old, new, delta)
                if previous_version is not None:
                    self.assertEqual(amendment["base_version"], previous_version)
                previous_version = amendment["version"]
        self.assert_terms(qid, amount_wan=11400, rate_pct=1.6)

    def test_10_single_candidate_without_reference_accepts_delta(self):
        qid = self.seed()
        self.send(message("single", "+100w"))
        self.assert_amendment(qid, "amount_wan", 10000, 10100, 100)

    def test_11_multiple_candidates_without_reference_do_not_guess(self):
        self.two_quotes()
        before = copy.deepcopy(self.records())
        self.send(message("ambiguous", "+100w"))
        self.assertIn(self.result["message_analysis"]["intent"], ("MODIFY", "AMBIGUOUS"))
        self.assert_refused(before)
        for amendment in self.result["amendment_results"]:
            self.assertFalse(amendment["quote_id"])
            self.assertIsNone(amendment["candidate_fields"].get("amount_wan"))
            for operation in amendment["operations"]:
                self.assertIsNone(operation["old_value"])
                self.assertIsNone(operation["new_value"])

    def test_12_duplicate_message_does_not_apply_delta_or_version_twice(self):
        qid = self.seed()
        msg = message("same-id", "+100w", reply_to_message_id="msg1")
        self.send(msg)
        first = self.assert_amendment(qid, "amount_wan", 10000, 10100, 100)
        before = copy.deepcopy(self.records())
        self.send(msg)
        self.assertEqual(self.records(), before)
        for amendment in self.result["amendment_results"]:
            self.assertEqual(amendment["version"], first["version"])
        self.send(message("next-id", "+100w", "15:02:00", reply_to_message_id="msg1"))
        next_amendment = self.assert_amendment(qid, "amount_wan", 10100, 10200, 100)
        self.assertEqual(next_amendment["base_version"], first["version"])

    def test_13_missing_amount_never_treated_as_zero(self):
        qid = self.seed("出7D 1.5%")
        self.assert_terms(qid, amount_wan=None)
        self.send(message("no-base", "+100w", reply_to_message_id="msg1"))
        self.assert_target(qid)
        self.assertEqual(self.result["processing_status"], "needs_clarification")
        row = self.assert_terms(qid, amount_wan=None, rate_pct=1.5)
        self.assertEqual(row["review_status"], "needs_clarification")
        self.assertEqual(len(self.result["amendment_results"]), 1)
        amendment = self.result["amendment_results"][0]
        self.assertEqual(amendment["quote_id"], qid)
        self.assertIs(amendment["applied_to_candidate"], False)
        self.assertIsNone(amendment["candidate_fields"].get("amount_wan"))
        self.assertEqual(len(amendment["operations"]), 1)
        operation = amendment["operations"][0]
        self.assertEqual(operation["field"], "amount_wan")
        self.assertIsNone(operation["old_value"])
        self.assertIsNone(operation["new_value"])

    def test_14_nonexistent_reply_does_not_fallback_to_unique_candidate(self):
        self.seed()
        before = copy.deepcopy(self.records())
        self.send(message("bad-reply", "+100w", reply_to_message_id="missing-message"))
        self.assert_refused(before)

    def test_15_existing_nonbusiness_reply_does_not_fallback_to_focus(self):
        self.seed()
        self.send(message("greeting", "谢谢", "15:00:00"))
        before = copy.deepcopy(self.records())
        self.send(message("wrong-reply", "+100w", reply_to_message_id="greeting"))
        self.assert_refused(before)

    def test_16_reference_account_must_match_current_scope(self):
        self.seed()
        before = copy.deepcopy(self.records())
        self.send(message("foreign-account", "+100w", reply_to_message_id="msg1",
                          reference_source_account_id="another-account"))
        self.assert_refused(before)

    def test_17_reference_conversation_must_match_current_scope(self):
        self.seed()
        before = copy.deepcopy(self.records())
        self.send(message("foreign-conversation", "+100w", reply_to_message_id="msg1",
                          reference_conversation_id="another-conversation"))
        self.assert_refused(before)

    def test_18_matching_reference_scope_is_accepted(self):
        qid = self.seed()
        self.send(message("same-scope", "+100w", reply_to_message_id="msg1",
                          reference_source_account_id="amendment-acceptance-local",
                          reference_conversation_id="amendment-acceptance-conversation"))
        self.assert_amendment(qid, "amount_wan", 10000, 10100, 100)

    def test_19_future_message_in_history_cannot_be_used_as_reference(self):
        self.seed()
        before = copy.deepcopy(self.records())
        future = message("future", "出7D 2亿 1.6%", "16:00:00")
        self.send(message("future-reply", "+100w", reply_to_message_id="future"), [future])
        self.assert_refused(before)

    def test_20_future_record_in_state_cannot_be_modified_by_earlier_message(self):
        self.seed(time="16:00:00")
        before = copy.deepcopy(self.records())
        self.send(message("earlier", "+100w", reply_to_message_id="msg1"))
        self.assert_refused(before)

    def test_21_trusted_explicit_quote_id_selects_old_quote(self):
        q1, q2 = self.two_quotes()
        self.send(message("explicit", "+100w", target_quote_id=q1))
        self.assert_amendment(q1, "amount_wan", 10000, 10100, 100)
        self.assert_terms(q2, amount_wan=20000, rate_pct=1.6)

    def test_22_unknown_explicit_quote_id_does_not_fallback(self):
        self.seed()
        before = copy.deepcopy(self.records())
        self.send(message("unknown-target", "+100w", target_quote_id="nonexistent-quote"))
        self.assert_refused(before)

    def test_23_reminder_with_reference_preserves_fields_and_review_status(self):
        q1, _ = self.two_quotes()
        before = copy.deepcopy(self.records())
        self.send(message("reminder", "提醒张三处理一下", reply_to_message_id="msg1"))
        self.assert_target(q1, "REMINDER")
        self.assertEqual(self.result["amendment_results"], [])
        self.assertEqual(self.records(), before)

    def test_24_reply_to_reminder_still_targets_original_quote(self):
        q1, q2 = self.two_quotes()
        self.send(message("reminder", "提醒张三处理一下", reply_to_message_id="msg1"))
        self.assert_target(q1, "REMINDER")
        self.send(message("after-reminder", "+100w", "15:02:00", reply_to_message_id="reminder"))
        self.assert_amendment(q1, "amount_wan", 10000, 10100, 100)
        self.assert_terms(q2, amount_wan=20000)

    def test_25_explicit_new_trade_overrides_reply_to_old_quote(self):
        qid = self.seed()
        before = copy.deepcopy(self.records()[qid])
        self.send(message("new-trade", "另开一笔出7D 2亿 1.6%", reply_to_message_id="msg1"))
        self.assertEqual(self.result["message_analysis"]["intent"], "NEW_QUOTE")
        self.assertEqual(self.result["amendment_results"], [])
        self.assertEqual(len(self.records()), 2)
        self.assertEqual(self.records()[qid], before)
        new_id, = set(self.records()) - {qid}
        self.assert_terms(new_id, amount_wan=20000, rate_pct=1.6)

    def test_26_plain_ack_never_clears_amendment_review(self):
        for ack in ("好的", "收到", "OK"):
            with self.subTest(ack=ack):
                self.setUp()
                qid = self.seed()
                self.send(message("modify", "+100w", reply_to_message_id="msg1"))
                self.assert_amendment(qid, "amount_wan", 10000, 10100, 100)
                before = copy.deepcopy(self.records())
                self.send(message("ack", ack, "15:02:00"))
                self.assertEqual(self.result["message_analysis"]["intent"], "OTHER")
                self.assertEqual(self.result["amendment_results"], [])
                self.assertEqual(self.records(), before)
                self.assertEqual(self.records()[qid]["review_status"], "needs_clarification")

    def test_27_new_inquiry_has_distinct_intent(self):
        self.send(message("inquiry", "7天3000万，出不？"))
        self.assertEqual(self.result["message_analysis"]["intent"], "NEW_INQUIRY")
        self.assertEqual(self.result["amendment_results"], [])

    def test_28_nonbusiness_message_has_other_intent_and_no_amendment(self):
        self.send(message("other", "谢谢"))
        self.assertEqual(self.result["message_analysis"]["intent"], "OTHER")
        self.assertEqual(self.result["business_records"], [])
        self.assertEqual(self.result["amendment_results"], [])

    def test_29_explicit_quote_id_from_another_scope_is_rejected(self):
        for scope in ({"source_account_id": "foreign-account"},
                      {"conversation_id": "foreign-conversation"}):
            with self.subTest(scope=scope):
                self.setUp()
                self.send(message("msg1", "出7D 2亿 1.6%", "09:00:00", **scope))
                foreign_ids = set(self.records())
                self.assertEqual(len(foreign_ids), 1)
                foreign_id = foreign_ids.pop()
                self.setUp()
                self.seed()
                before = copy.deepcopy(self.records())
                self.send(message("foreign-explicit", "+100w", target_quote_id=foreign_id))
                self.assert_refused(before)

    def test_30_duplicate_original_quote_does_not_create_new_id(self):
        self.seed()
        before = copy.deepcopy(self.records())
        self.send(message("msg1", "出7D 1亿 1.5%", "09:00:00"))
        self.assertEqual(self.records(), before)
        self.assertEqual(self.result["amendment_results"], [])

    def test_31_reminder_after_amendment_preserves_needs_and_reference_chain(self):
        q1, q2 = self.two_quotes()
        self.send(message("msg11", "+100w", reply_to_message_id="msg1"))
        first = self.assert_amendment(q1, "amount_wan", 10000, 10100, 100)
        before = copy.deepcopy(self.records())
        self.send(message("reminder", "提醒张三处理一下", "15:02:00",
                          reply_to_message_id="msg11"))
        self.assert_target(q1, "REMINDER")
        self.assertEqual(self.records(), before)
        self.assertEqual(self.result["amendment_results"], [])
        self.send(message("msg12", "+1000w", "15:03:00", reply_to_message_id="reminder"))
        second = self.assert_amendment(q1, "amount_wan", 10100, 11100, 1000)
        self.assertEqual(second["base_version"], first["version"])
        self.assert_terms(q2, amount_wan=20000, rate_pct=1.6)

    def test_32_unknown_reference_with_this_trade_does_not_fallback_to_focus(self):
        self.two_quotes()
        before = copy.deepcopy(self.records())
        self.send(message("unknown-this-trade", "这笔加100w",
                          reply_to_message_id="never-existed"))
        self.assert_refused(before)

    def test_33_reply_to_unresolved_reminder_does_not_create_target_link(self):
        self.seed()
        before = copy.deepcopy(self.records())
        self.send(message("bad-reminder", "提醒张三处理一下",
                          reply_to_message_id="never-existed"))
        self.assertEqual(self.result["message_analysis"]["intent"], "REMINDER")
        self.assertEqual(self.result["amendment_results"], [])
        self.assert_refused(before)
        self.send(message("after-bad-reminder", "+100w", "15:02:00",
                          reply_to_message_id="bad-reminder"))
        self.assert_refused(before)

    def test_34_interleaved_new_quote_cannot_steal_existing_reference_chain(self):
        q1, q2 = self.two_quotes()
        self.send(message("msg11", "+100w", reply_to_message_id="msg1"))
        first = self.assert_amendment(q1, "amount_wan", 10000, 10100, 100)
        self.send(message("reminder", "提醒张三处理一下", "15:02:00",
                          reply_to_message_id="msg11"))
        self.assert_target(q1, "REMINDER")
        q3 = self.seed("出7D 3亿 1.7%", "msg3", "15:03:00")
        self.send(message("msg12", "+1000w", "15:04:00",
                          reply_to_message_id="reminder"))
        second = self.assert_amendment(q1, "amount_wan", 10100, 11100, 1000)
        self.assertEqual(second["base_version"], first["version"])
        self.assertEqual(len(self.records()), 3)
        self.assert_terms(q2, amount_wan=20000, rate_pct=1.6)
        self.assert_terms(q3, amount_wan=30000, rate_pct=1.7)

    def test_35_reply_to_explicit_new_trade_targets_new_quote_not_ancestor(self):
        q1 = self.seed()
        self.send(message("new-trade", "另开一笔出7D 2亿 1.6%",
                          reply_to_message_id="msg1"))
        self.assertEqual(self.result["message_analysis"]["intent"], "NEW_QUOTE")
        new_id, = set(self.records()) - {q1}
        self.send(message("modify-new", "+100w", "15:02:00",
                          reply_to_message_id="new-trade"))
        self.assert_amendment(new_id, "amount_wan", 20000, 20100, 100)
        self.assert_terms(q1, amount_wan=10000, rate_pct=1.5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
