"""规则层 R1–R8 用例（RL-*）与格式化行情门禁（FMT-*）。

驱动：msg_parser 嵌入式流水线，全部 LLM 类别 policy=off（只跑规则）。
数据：datasets/msg_parser/rule_layer_cases.json、formatted_quote_samples.json；基准集 datasets/spot_bond/badcase_benchmark_v2.json。
"""
from __future__ import annotations

import unittest

from . import _support as S

RULE_DATA = S.load_json('rule_layer_cases.json')
FMT_DATA = S.load_json('formatted_quote_samples.json')
SAMPLES = {s['id']: s for s in FMT_DATA['samples']}


def _slots(state: dict) -> dict:
    return {inq.get('inquiry_id'): {k: (inq.get('fields') or {}).get(k) for k in S.SLOT_FIELDS} for inq in S.inquiries(state)}


def check_expect(tc: unittest.TestCase, expect: dict, prev_state: dict, resp: dict, *, label: str) -> None:
    result = resp.get('result') or {}
    state = resp.get('state') or result.get('state') or {}
    ma = result.get('message_analysis') or {}

    def _assert_fields(bond: str, fields: dict, *, allow_absent: bool = False) -> None:
        f = S.inquiry_fields(state, bond)
        if f is None:
            if allow_absent:
                return
            tc.fail(f'{label}: 未找到 {bond} 的询价单；现有 {[i["fields"].get("bond_name") for i in S.inquiries(state)]}')
        for k, v in fields.items():
            tc.assertTrue(S.num_eq(f.get(k), v), f'{label}: {bond}.{k} 期望 {v!r} 实际 {f.get(k)!r}；全部槽位 { {x: f.get(x) for x in S.SLOT_FIELDS} }')

    if 'inquiry' in expect:
        _assert_fields(expect['inquiry']['bond'], expect['inquiry']['fields'])
    for item in expect.get('inquiries', []):
        _assert_fields(item['bond'], item['fields'])
    if 'inquiry_or_absent' in expect:
        _assert_fields(expect['inquiry_or_absent']['bond'], expect['inquiry_or_absent']['fields'], allow_absent=True)
    if expect.get('no_new_inquiry'):
        tc.assertEqual(len(S.inquiries(state)), len(S.inquiries(prev_state)),
                       f'{label}: 本轮不应新建询价；新增 {[i["fields"].get("bond_name") for i in S.inquiries(state)[len(S.inquiries(prev_state)):]]}')
    unchanged = expect.get('unchanged_from_previous')
    if unchanged is True:
        before, after = _slots(prev_state), _slots(state)
        for iid, slots in before.items():
            tc.assertEqual(after.get(iid), slots, f'{label}: 询价 {iid} 槽位被改动（应零副作用）')
    elif isinstance(unchanged, list):
        bond = expect['unchanged_bond']
        before = S.find_inquiry(prev_state, bond, prefer_active=False)
        after_inq = next((i for i in S.inquiries(state) if before and i.get('inquiry_id') == before.get('inquiry_id')), None)
        tc.assertIsNotNone(before, f'{label}: 上一轮没有 {bond} 的询价单')
        tc.assertIsNotNone(after_inq, f'{label}: 本轮 {bond} 的询价单消失')
        for k in unchanged:
            tc.assertTrue(S.num_eq(after_inq['fields'].get(k), before['fields'].get(k)), f'{label}: {bond}.{k} 不应改变')
    if 'quote_count' in expect:
        tc.assertEqual(len(result.get('quote_results') or []), expect['quote_count'], f'{label}: 行情条数')
    if expect.get('quote_yields_all_null'):
        for q in result.get('quote_results') or []:
            qf = q.get('fields') or {}
            tc.assertTrue(all(qf.get(k) is None for k in ('bid_yield_pct', 'ofr_yield_pct', 'yield_pct')),
                          f'{label}: 估值冒充报价 {qf.get("bond_name")} {qf}')
    if 'deal_count' in expect:
        tc.assertEqual(len(result.get('deal_results') or []), expect['deal_count'], f'{label}: 成交条数')
    if 'deal' in expect:
        deals = result.get('deal_results') or []
        tc.assertTrue(deals, f'{label}: 未产生成交单')
        df = deals[0].get('fields') or {}
        for k, v in expect['deal'].items():
            tc.assertTrue(S.num_eq(df.get(k), v), f'{label}: deal.{k} 期望 {v!r} 实际 {df.get(k)!r}')
    if 'target_bond' in expect:
        ids = ma.get('target_inquiry_ids') or []
        tc.assertTrue(ids, f'{label}: 本轮未挂载询价')
        tc.assertIn(expect['target_bond'], str(S.bond_of_inquiry(state, ids[0])), f'{label}: 挂载券错误')
    if expect.get('target_inquiry_ids_empty'):
        tc.assertEqual(ma.get('target_inquiry_ids') or [], [], f'{label}: 不应挂载询价')
    if 'focus_bond' in expect:
        tc.assertIn(expect['focus_bond'], str(S.bond_of_inquiry(state, state.get('focus_inquiry_id'))), f'{label}: 焦点券错误')
    if 'inquiry_status_in' in expect:
        spec = expect['inquiry_status_in']
        inq = S.find_inquiry(state, spec['bond'], prefer_active=False)
        tc.assertIsNotNone(inq, f'{label}: 未找到 {spec["bond"]}')
        tc.assertIn(inq.get('status'), spec['status'], f'{label}: 状态')
    for bond in expect.get('no_inquiry_for', []):
        tc.assertIsNone(S.find_inquiry(state, bond, prefer_active=False), f'{label}: 不应存在 {bond} 的询价单（K1/K2）')
    if 'state_deal' in expect:
        spec = expect['state_deal']
        deals = [x for x in state.get('deals') or [] if spec['bond'] in str((x.get('fields') or {}).get('bond_name') or '')]
        tc.assertTrue(deals, f'{label}: state.deals 中没有 {spec["bond"]} 的成交单（K5）')
        df = deals[-1].get('fields') or {}
        for k, v in spec['fields'].items():
            tc.assertTrue(S.num_eq(df.get(k), v), f'{label}: 成交单 {k} 期望 {v!r} 实际 {df.get(k)!r}')
    for intent in expect.get('intents_include', []):
        tc.assertIn(intent, ma.get('intents') or [], f'{label}: 意图')


class _PipelineMixin:
    pipeline = None
    _seg_cache: dict = {}

    @classmethod
    def setUpClass(cls) -> None:
        cls.pipeline = S.build_pipeline('off')
        cls._seg_cache = {}

    @classmethod
    def segment_responses(cls, seg_idx: int) -> list[dict]:
        if seg_idx not in cls._seg_cache:
            sess = S.PipelineSession(cls.pipeline)
            for msg in S.segment_messages(seg_idx):
                sess.send(msg)
            cls._seg_cache[seg_idx] = sess.responses
        return cls._seg_cache[seg_idx]

    def run_case(self, case: dict) -> tuple[dict, dict]:
        """返回 (上一轮 state, 本轮响应)。"""
        if case.get('bench_id'):
            si, pi = S.locate_turn(case['bench_id'])
            resps = self.segment_responses(si)
            prev = (resps[pi - 1].get('state') or {}) if pi > 0 else {}
            return prev, resps[pi]
        if case.get('sample'):
            s = SAMPLES[case['sample']]
            sess = S.run_turns(self.pipeline, [(case['role'], s['raw_text'])], conv=f'rl-{case["id"]}')
            return {}, sess.responses[-1]
        turns = [tuple(t) for t in case['turns']]
        sess = S.run_turns(self.pipeline, turns, conv=f'rl-{case["id"]}')
        prev = (sess.responses[-2].get('state') or {}) if len(sess.responses) > 1 else {}
        return prev, sess.responses[-1]


class RuleLayerTests(_PipelineMixin, unittest.TestCase):
    """RL-R1-* … RL-R8-*：每个修复点取基准集 Bad Case 与 S/B 样例的逐字段期望。"""


def _make_rule_test(case: dict):
    def _test(self: RuleLayerTests) -> None:
        prev, resp = self.run_case(case)
        check_expect(self, case['expect'], prev, resp, label=f'{case["id"]}[{case.get("bench_id") or case.get("sample") or "synthetic"}] {case["purpose"]}')
    _test.__doc__ = f'{case["id"]} {case["fix"]} {"/".join(case["fr"])}：{case["purpose"]}'
    return _test


for _case in RULE_DATA['cases']:
    setattr(RuleLayerTests, 'test_' + _case['id'].replace('-', '_'), _make_rule_test(_case))


class FormattedQuoteGateTests(_PipelineMixin, unittest.TestCase):
    """FMT-*：S01–S20 两种角色、B01–B29 切分完整性（PRD §4 门禁 2）。"""

    def _single(self, role: str, text: str, tag: str) -> dict:
        return S.run_turns(self.pipeline, [(role, text)], conv=f'fmt-{tag}-{role}').responses[-1]


def _make_sample_test(sample: dict, role: str):
    exp = sample['as_sent'] if role == 'sent' else sample['as_received']

    def _test(self: FormattedQuoteGateTests) -> None:
        resp = self._single(role, sample['raw_text'], sample['id'])
        result = resp['result']
        state = resp.get('state') or result.get('state') or {}
        label = f'{sample["id"]}({sample["template"]}) as {role}'
        self.assertEqual(len(result.get('quote_results') or []), exp['quote_count'], f'{label}: 行情切分条数')
        if 'new_inquiry_count' in exp:
            self.assertEqual(len(S.inquiries(state)), exp['new_inquiry_count'], f'{label}: 纯行情不得建询价 {[i["fields"].get("bond_name") for i in S.inquiries(state)]}')
        if exp.get('quote_yields_all_null'):
            for q in result.get('quote_results') or []:
                qf = q.get('fields') or {}
                self.assertTrue(all(qf.get(k) is None for k in ('bid_yield_pct', 'ofr_yield_pct', 'yield_pct')), f'{label}: 估值冒充报价 {qf.get("bond_name")}')
        if exp.get('trailing_standoff'):
            ts = exp['trailing_standoff']
            f = S.inquiry_fields(state, ts['bond_name_contains'])
            self.assertIsNotNone(f, f'{label}: 尾部对峙未提取')
            for k in ('our_direction', 'yield_pct', 'counter_yield_pct'):
                self.assertTrue(S.num_eq(f.get(k), ts[k]), f'{label}: {k} 期望 {ts[k]} 实际 {f.get(k)}')
    _test.__doc__ = f'FMT {sample["id"]} {role}：{sample["title"]}'
    return _test


def _make_batch_test(item: dict):
    def _test(self: FormattedQuoteGateTests) -> None:
        resp = self._single('received', item['raw_text'], item['id'])
        result = resp['result']
        state = resp.get('state') or result.get('state') or {}
        n = len(result.get('quote_results') or [])
        if item['kind'] == 'pledge_quote':
            # 质押折扣清单：不得当现券报价建询价；切分条数按基准集口径
            self.assertEqual(len(S.inquiries(state)), 0, f'{item["id"]}: 质押清单不得建询价')
        self.assertEqual(n, item['expected_quote_count'], f'{item["id"]}: 批量切分条数 {n} != {item["expected_quote_count"]}')
        has_trailing_standoff = any(
            s['raw_text'] == item['raw_text'] and (s.get('as_received') or {}).get('trailing_standoff')
            for s in FMT_DATA['samples']
        )
        if not has_trailing_standoff:
            self.assertEqual(len(S.inquiries(state)), 0, f'{item["id"]}: 对手纯批量行情不得建询价')
    _test.__doc__ = f'FMT {item["id"]}：批量语料切分完整（期望 {item["expected_quote_count"]} 条）'
    return _test


for _s in FMT_DATA['samples']:
    for _role in ('sent', 'received'):
        if (_s['as_sent'] if _role == 'sent' else _s['as_received']) is None:
            continue
        setattr(FormattedQuoteGateTests, f'test_FMT_{_s["id"]}_{_role}', _make_sample_test(_s, _role))
for _b in FMT_DATA['batch_corpus']:
    setattr(FormattedQuoteGateTests, f'test_FMT_{_b["id"]}', _make_batch_test(_b))


if __name__ == '__main__':
    unittest.main()
