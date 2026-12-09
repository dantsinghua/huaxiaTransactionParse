"""安琳的独立上下文验收；人工事件，不调用模型，不修改产品或金标。

运行：PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p test_context_acceptance.py -v
SQLite只使用临时目录。通过仅证明本地归并/存储/适配层，不证明真实模型链路。
"""
import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from huaxia import context_engine as engine
from huaxia import context_workflow as workflow
from huaxia.context_store import ContextStore, scope_key


def message(mid, text, minute=0, **extra):
    value = dict(message_id=mid, conversation_id="acceptance-conversation",
                 source_account_id="acceptance-local", sender_id="acceptance-local",
                 message_direction="sent", message_time=f"2026-11-14T09:{minute:02d}:00+08:00",
                 raw_text=text, source_text_complete=True)
    value.update(extra)
    return value


def event(kind, fields=None, target=None, **extra):
    value = dict(event_type=kind, fields=fields or {})
    if target is not None:
        value["target_id"] = target
    value.update(extra)
    return value


def terms(**extra):
    value = dict(our_account_raw="青禾19号", funding_direction="借", tenor="1D",
                 amount_wan=7300, rate_pct=1.51, counterparty_account_raw="海岳8号")
    value.update(extra)
    return value


def seed():
    msg = message("seed", "青禾19号借隔夜7300万，1.51%，发海岳8号。", 1)
    out = engine.apply_events(msg, None, [event("open", terms())])
    return msg, out, out["current_results"][0]["inquiry_id"]


class ContextAcceptance(unittest.TestCase):
    def assert_ok(self, out):
        self.assertEqual(out["processing_status"], "ok", str(out.get("issues")))

    def assert_blocked(self, out):
        self.assertEqual(out["final_results"], [], "不得重新输出未澄清的旧confirmed")
        self.assertTrue(all(i["status"] != "confirmed" for i in out["current_results"]),
                        "current_results也不能泄露旧confirmed")

    def test_01_original_case1_full_27_and_price_correction(self):
        """源K3-K29逐条回放；K24补户即完整，对券不改价；追加更正只改利率。"""
        sheet = next(s for s in json.loads((ROOT / "datasets/source-extract.json").read_text())
                     if s["sheet"]["name"] == "询价结果-正回购")
        state = None
        count = 0
        for row in sheet["rows"]:
            n = int(row["row"])
            if not 3 <= n <= 29:
                continue
            c = {x["cell"].rstrip("0123456789"): x["value"] for x in row["cells"]}
            dt = datetime(1899, 12, 30, tzinfo=timezone(timedelta(hours=8))) + timedelta(seconds=round(Decimal(c["J"]) * 86400))
            msg = message(f"case1-K{n}", c["K"], source_account_id=c["C"],
                          sender_id=c["C"] if c["B"] == "发送" else c["G"],
                          message_direction="sent" if c["B"] == "发送" else "received",
                          message_time=dt.isoformat())
            events = [event("noop")]
            if n in (3, 4, 5, 8):
                events = [event("quote", dict(funding_direction="借", tenor="1D",
                                             rate_pct={3: 1.54, 4: 1.53, 5: 1.53, 8: 1.48}[n]))]
            elif n == 9:
                events = [event("quote", dict(funding_direction="借", tenor=t, rate_pct=r))
                          for t, r in [("1D", 1.51), ("7D", 1.5)]]
            elif n == 11:
                events = [event("open", dict(our_account_raw="国金证券2号", funding_direction="借",
                                              tenor="1D", amount_wan=18500))]
            elif n in (13, 14, 17, 20):
                events = [event("collateral")]
            elif n == 24:
                events = [event("update", dict(counterparty_account_raw="外贸信托—3号", amount_wan=18500),
                                state["inquiries"][0]["inquiry_id"])]
            out = engine.apply_events(msg, state, events)
            self.assert_ok(out)
            state = out["state"]
            count += 1
            if n < 11:
                self.assertEqual(out["current_results"], [])
            else:
                inquiry = out["current_results"][0]
                self.assertEqual(inquiry["fields"]["rate_pct"], 1.51)
                self.assertEqual(inquiry["status"], "draft" if n < 24 else "confirmed")
                if n < 24:
                    self.assertIsNone(inquiry["fields"]["counterparty_account_raw"])
        self.assertEqual(count, 27)
        record = out["final_results"][0]
        expected = terms(our_account_raw="国金证券2号", amount_wan=18500,
                         counterparty_account_raw="外贸信托—3号")
        self.assertEqual({k: record["fields"][k] for k in expected}, expected)
        self.assertEqual(record["fields"]["huaxia_repo_direction"], "正回购")
        self.assertEqual(record["field_sources"]["rate_pct"]["message_ids"], ["case1-K9"])
        amendment = dict(msg, message_id="case1-authored-amendment", raw_text="这笔利率更正为1.487%，其他要素不动。",
                         message_direction="sent", sender_id=msg["source_account_id"],
                         message_time=(dt + timedelta(minutes=1)).isoformat())
        changed = engine.apply_events(amendment, state, [event("update", {"rate_pct": 1.487}, record["inquiry_id"])])
        self.assert_ok(changed)
        self.assertEqual(changed["final_results"][0]["fields"]["rate_pct"], 1.487)
        self.assertEqual(changed["final_results"][0]["fields"]["amount_wan"], 18500)

    def test_02_source_binding_foreign_inquiry_and_future_history(self):
        """另笔价格不能补本笔；不可将未来消息交给模型。"""
        _, original, _ = seed()
        other = message("other", "另起一笔：澄江7号借7D 4200万，发海岳9号，价格待定。", 2)
        fields = terms(our_account_raw="澄江7号", tenor="7D", amount_wan=4200, counterparty_account_raw="海岳9号")
        out = engine.apply_events(other, original["state"], [event("open", fields,
                                  field_sources={"rate_pct": ["seed"]})])
        self.assertEqual(out["processing_status"], "needs_clarification", "另一笔独占的1.51被用于新询价")
        future = message("future", "明天才知道的本笔价格1.88%", 9)
        prepared = workflow.prepare_context(json.dumps(other), json.dumps(original["state"]), json.dumps([future]))
        prompt = workflow.prepare_prompt(prepared["message_json"], prepared["state_json"], prepared["history_json"])
        payload = json.loads(prompt["payload_json"])
        self.assertNotIn("future", [m["message_id"] for m in payload["recent_messages"]])

    def test_03_scope_and_stale_cas(self):
        """真实临时SQLite双连接：账号隔离；过期租约被接管后旧响应不得提交。"""
        with tempfile.TemporaryDirectory(prefix="context-acceptance-") as directory:
            store = ContextStore(Path(directory) / "context.sqlite")
            other = ContextStore(store.path)
            try:
                first = message("a", "早", 0)
                second = message("b", "早", 0, source_account_id="another-account")
                store.ingest([first, second])
                self.assertNotEqual(scope_key(first), scope_key(second))
                self.assertEqual(store.stats()["conversations"], 2)
                with self.assertRaises(ValueError):
                    engine.apply_events(second, engine.initial_state(first), [])
                with patch("huaxia.context_store.time.time", return_value=100):
                    stale = store.claim(scope_key(first), lease_seconds=1)
                with patch("huaxia.context_store.time.time", return_value=102):
                    live = other.claim(scope_key(first), lease_seconds=30)
                self.assertIsNotNone(live)
                response = engine.apply_events(first, stale["state"], [event("noop")])
                with self.assertRaisesRegex(ValueError, "STALE"):
                    store.commit_result(stale, response, 0.01)
                self.assertEqual(store.stats()["runs"], 0)
                other.commit_result(live, response, 0.01)
                self.assertEqual(store.stats()["runs"], 1)
                self.assertEqual(store.stats()["message_status"], {"pending": 1, "processed": 1})
            finally:
                other.close()
                store.close()

    def test_04_missing_direction_retains_fields_never_confirms(self):
        msg = message("no-direction", "青禾19号，隔夜7300万，1.51%，海岳8号。")
        fields = terms()
        del fields["funding_direction"]
        out = engine.apply_events(msg, None, [event("open", fields)])
        self.assert_ok(out)
        self.assertEqual(out["final_results"], [])
        record = out["current_results"][0]
        self.assertEqual(record["status"], "draft")
        self.assertIsNone(record["fields"]["funding_direction"])
        self.assertIsNone(record["fields"]["huaxia_repo_direction"])
        self.assertEqual(record["fields"]["amount_wan"], 7300)

    def test_05_invalid_or_late_then_ack_stays_blocked_until_new_evidence(self):
        for cause in ("invalid", "late"):
            with self.subTest(cause=cause):
                _, initial, target = seed()
                msg = message("bad", "这笔利率改为1.46%。", 2 if cause == "invalid" else 0)
                out = engine.apply_events(msg, initial["state"], [event("update", {"rate_pct": 1.45}, target)])
                self.assertEqual(out["processing_status"], "needs_clarification")
                self.assert_blocked(out)
                ack = workflow.prepare_context(json.dumps(message("ack", "好", 3)), json.dumps(out["state"]))
                self.assertEqual(ack["fast"], "yes")
                self.assert_blocked(json.loads(ack["result_json"]))
                state = json.loads(ack["state_json"])
                bad_resolution = engine.apply_events(message("bad-resolve", "好", 4), state,
                    [event("update", {"rate_pct": 1.51}, target, resolve_issues=True)])
                self.assert_blocked(bad_resolution)
                resolved = engine.apply_events(message("resolved", "明确更正这笔利率为1.46%。", 5),
                    bad_resolution["state"], [event("update", {"rate_pct": 1.46}, target, resolve_issues=True)])
                self.assert_ok(resolved)
                self.assertEqual(resolved["final_results"][0]["fields"]["rate_pct"], 1.46)

    def test_06_partial_text_goes_to_model_but_never_confirms_or_inherits(self):
        msg = message("partial", "青禾19号借隔夜7300万，1.51%，发海岳8号。", source_text_complete=False)
        prepared = workflow.prepare_context(json.dumps(msg))
        self.assertEqual(prepared["fast"], "no", "可见正文应送模型提取，不能fast返回空")
        prompt = workflow.prepare_prompt(prepared["message_json"], prepared["state_json"])
        self.assertIs(json.loads(prompt["payload_json"])["current_message"]["source_text_complete"], False)
        out = engine.apply_events(msg, None, [event("open", terms())])
        self.assertEqual(out["current_results"][0]["fields"]["amount_wan"], 7300)
        self.assertEqual(out["current_results"][0]["status"], "needs_clarification")
        self.assert_blocked(out)
        quote = message("partial-quote", "出隔夜1.51%", source_text_complete=False,
                        message_direction="received", sender_id="peer")
        quoted = engine.apply_events(quote, None, [event("quote", dict(funding_direction="借", tenor="1D", rate_pct=1.51))])
        self.assert_ok(quoted)
        self.assertIs(quoted["state"]["quotes"][0].get("source_text_complete"), False)
        opening = message("open", "青禾19号借隔夜7300万，发海岳8号。", 1)
        fields = terms()
        del fields["rate_pct"]
        result = engine.apply_events(opening, quoted["state"], [event("open", fields)])
        self.assertIsNone(result["current_results"][0]["fields"]["rate_pct"])
        self.assertEqual(result["final_results"], [])
        historical = engine.apply_events(opening, quoted["state"], [event("open", terms(),
                                         field_sources={"rate_pct": ["partial-quote"]})])
        self.assertEqual(historical["current_results"][0]["status"], "needs_clarification")
        self.assertEqual(historical["final_results"], [])

    def test_07_duplicate_does_not_repeat_delta_or_persist_twice(self):
        _, initial, target = seed()
        delta = message("delta", "这笔增加700万。", 2)
        once = engine.apply_events(delta, initial["state"], [event("update", target=target, amount_delta_wan=700)])
        self.assert_ok(once)
        twice = engine.apply_events(delta, once["state"], [event("update", target=target, amount_delta_wan=700)])
        self.assertEqual(twice["processing_status"], "duplicate")
        self.assertEqual(twice["state"], once["state"])
        self.assertEqual(twice["current_results"][0]["fields"]["amount_wan"], 8000)
        with tempfile.TemporaryDirectory(prefix="context-acceptance-") as directory:
            store = ContextStore(Path(directory) / "context.sqlite")
            try:
                self.assertEqual(store.ingest([delta, delta]), 1)
                changed = dict(delta, raw_text="这笔增加900万。")
                with self.assertRaisesRegex(ValueError, "CONTENT_CONFLICT"):
                    store.ingest([changed])
                self.assertEqual(store.stats()["messages"], 1)
            finally:
                store.close()

    def test_08_ocr_source_survives_two_native_history_messages(self):
        """图片原生空文本+OCR后，连续两条历史回放不冲突、不覆盖转录。"""
        native = message("image", "", content_type="image", source_text_complete=False)
        prepared = workflow.prepare_context(json.dumps(native), images_present=True)
        text = "青禾19号借隔夜7300万，1.51%，发海岳8号。"
        prompt = workflow.prepare_prompt(prepared["message_json"], prepared["state_json"],
                                         ocr_output=json.dumps({"transcription": text}))
        parsed = workflow.contextual_result(json.dumps({"events": [event("open", terms())]}),
                                            prompt["message_json"], prepared["state_json"])
        state = json.loads(parsed["state_json"])
        self.assertEqual(state["sources"]["image"]["source_raw_text"], "")
        history = [native]
        for i in (1, 2):
            msg = message(f"next-{i}", "收到", i)
            next_result = workflow.prepare_context(json.dumps(msg), json.dumps(state), json.dumps(history))
            state = json.loads(next_result["state_json"])
            self.assertEqual(state["sources"]["image"]["raw_text"], text)
            self.assertIs(state["sources"]["image"]["source_text_complete"], False)
            self.assert_blocked(json.loads(next_result["result_json"]))
            history.append(msg)
        altered = dict(native, raw_text="原始消息被篡改")
        with self.assertRaisesRegex(ValueError, "SOURCE_CONTENT_CHANGED"):
            workflow.prepare_context(json.dumps(message("next-3", "收到", 3)), json.dumps(state), json.dumps([altered]))

    def test_09_unitless_amount_requires_semantic_context_or_pending_question(self):
        explicit = message("explicit", "青禾19号借隔夜3000，1.51%，发海岳8号。")
        out = engine.apply_events(explicit, None, [event("open", terms(amount_wan=3000))])
        with self.subTest(amount_context="explicit_borrow"):
            self.assert_ok(out)
            self.assertEqual(out["final_results"][0]["fields"]["amount_wan"], 3000)
        opening = message("open", "青禾19号借隔夜，1.51%，发海岳8号。")
        fields = terms()
        del fields["amount_wan"]
        initial = engine.apply_events(opening, None, [event("open", fields)])
        target = initial["current_results"][0]["inquiry_id"]
        bare = message("number", "3000", 2)
        refused = engine.apply_events(bare, initial["state"], [event("update", {"amount_wan": 3000}, target)])
        self.assertEqual(refused["processing_status"], "needs_clarification")
        asked = engine.apply_events(message("question", "这笔借多少万？", 1), initial["state"],
                                    [event("question", target=target, question_field="amount_wan")])
        answered = engine.apply_events(bare, asked["state"], [event("update", {"amount_wan": 3000}, target)])
        self.assert_ok(answered)
        self.assertEqual(answered["final_results"][0]["fields"]["amount_wan"], 3000)

    def test_10_current_message_must_independently_support_cross_inquiry_value(self):
        """夹带当前消息ID不能洗白另一笔独占的价格证据。"""
        _, initial, _ = seed()
        msg = message("other", "另一笔澄江7号借7D 4200万，发海岳9号，价格待定。", 2)
        fields = terms(our_account_raw="澄江7号", tenor="7D", amount_wan=4200, counterparty_account_raw="海岳9号")
        invalid = engine.apply_events(msg, initial["state"], [event("open", fields,
                                      field_sources={"rate_pct": ["seed", "other"]})])
        self.assertEqual(invalid["processing_status"], "needs_clarification", "当前消息无价格，不能借另一笔1.51过门")
        genuine = dict(msg, raw_text="另一笔澄江7号借7D 4200万，1.51%，发海岳9号。")
        valid = engine.apply_events(genuine, initial["state"], [event("open", fields,
                                    field_sources={"rate_pct": ["seed", "other"]})])
        self.assert_ok(valid)
        self.assertEqual(len(valid["final_results"]), 2)


if __name__ == "__main__":
    unittest.main()
