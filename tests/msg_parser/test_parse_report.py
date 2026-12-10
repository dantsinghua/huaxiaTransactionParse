"""解析报告用例（RPT-*）：片段状态、残余遮罩、候选、allowed_fields、快路径判定（P4，rules/report.py）。"""
from __future__ import annotations

import statistics
import time
import unittest

from . import _support as S

DATA = S.load_json('report_cases.json')
OPEN = ('UNRESOLVED', 'AMBIGUOUS')


def _status(seg) -> str:
    return str(S.enum_value(getattr(seg, 'status', None)))


def _act(seg) -> str:
    return str(S.enum_value(getattr(seg, 'speech_act', None)))


class _ReportMixin:
    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = S.sym('RuleEngine')()
        cls.build_report = staticmethod(S.sym('build_parse_report'))

    def run_report(self, setup: list, message: list, *, conv: str, extra: dict | None = None):
        state: dict = {}
        history: list[dict] = []
        for i, (d, t) in enumerate(setup):
            m = S.make_message(f'{conv}-{i}', t, d, conv=conv, idx=i)
            out = self.engine.run(m, state, S.to_history(history))
            state = out.result.get('state') or {}
            history.append(m)
        extra = {k: (v.replace('$SETUP_ID:', f'{conv}-') if isinstance(v, str) else v) for k, v in (extra or {}).items()}
        msg = S.make_message(f'{conv}-{len(setup)}', message[1], message[0], conv=conv, idx=len(setup), **extra)
        outcome = self.engine.run(msg, state, S.to_history(history))
        return msg, outcome, self.build_report(msg, outcome)


class ParseReportCaseTests(_ReportMixin, unittest.TestCase):
    """RPT-01 … RPT-16。"""


def _check(tc: unittest.TestCase, case: dict, outcome, report) -> None:
    e = case['expect']
    label = f'{case["id"]} {case["title"]}'
    segs = list(report.segments)
    statuses = [_status(s) for s in segs]
    if 'fast_path' in e:
        tc.assertEqual(bool(report.fast_path), e['fast_path'], f'{label}: report.fast_path {statuses}')
        tc.assertEqual(bool(outcome.fast_path), e['fast_path'], f'{label}: outcome.fast_path')
    if 'statuses_subset' in e:
        tc.assertTrue(set(statuses) <= set(e['statuses_subset']), f'{label}: 状态 {statuses}')
    if 'has_status' in e:
        tc.assertIn(e['has_status'], statuses, f'{label}: 状态 {statuses}')
    for st in e.get('no_status', []):
        tc.assertNotIn(st, statuses, f'{label}: 不应出现 {st}：{[(s.text, _status(s), s.gate_reason) for s in segs]}')
    if 'gate_reason_any' in e:
        reasons = ' '.join(str(s.gate_reason or '') for s in segs if _status(s) == 'HARD_GATED').lower()
        tc.assertTrue(any(k.lower() in reasons for k in e['gate_reason_any']), f'{label}: gate_reason={reasons!r}')
    open_segs = [s for s in segs if _status(s) in OPEN]
    if 'residual_contains' in e:
        tc.assertTrue(any(e['residual_contains'] in (s.residual_masked or '') for s in open_segs),
                      f'{label}: 残余 {[s.residual_masked for s in open_segs]}')
    for token in e.get('residual_excludes', []):
        for s in segs:
            tc.assertNotIn(token, s.residual_masked or '', f'{label}: 已消费 token {token!r} 未遮罩：{s.residual_masked!r}')
    for kind_kw, value in e.get('consumed_values', []):
        found = any(kind_kw.lower() in str(S.enum_value(c.kind)).lower() and S.num_eq(c.value, value) for s in segs for c in (s.consumed or []))
        tc.assertTrue(found, f'{label}: consumed 中缺少 ({kind_kw}, {value})：{[(c.kind, c.value) for s in segs for c in s.consumed or []]}')
    if 'allowed_fields' in e:
        ref = set(S.sym('ALLOWED_FIELDS_SENT' if e['allowed_fields'] == 'sent' else 'ALLOWED_FIELDS_RECEIVED'))
        for s in open_segs:
            tc.assertEqual(set(s.allowed_fields), ref, f'{label}: allowed_fields')
    for bond in e.get('candidates_include', []):
        tc.assertTrue(any(bond in str(c.bond_name or '') for s in open_segs for c in s.candidates), f'{label}: 候选缺少 {bond}')
    for bond in e.get('candidates_exclude', []):
        for s in segs:
            tc.assertFalse(any(bond in str(c.bond_name or '') for c in s.candidates), f'{label}: 候选不应含已结案的 {bond}')
    if 'speech_act_in' in e:
        acts = [_act(s) for s in segs if _status(s) != 'IGNORED']
        tc.assertTrue(acts and all(a in e['speech_act_in'] for a in acts), f'{label}: speech_act {acts}')
        if 'UNKNOWN_ACT' in acts and 'if_unknown_act_fast_path' in e:
            tc.assertEqual(bool(report.fast_path), e['if_unknown_act_fast_path'], f'{label}: UNKNOWN_ACT 不应走快路径')
    if e.get('quote_residual_lines_empty'):
        tc.assertEqual(list(report.quote_residual_lines or []), [], f'{label}: 已切出的行不应送 F-C')


def _make(case: dict):
    def _test(self: ParseReportCaseTests) -> None:
        _msg, outcome, report = self.run_report(case['setup'], case['message'], conv=f'rpt-{case["id"]}', extra=case.get('message_extra'))
        _check(self, case, outcome, report)
    _test.__doc__ = f'{case["id"]}：{case["title"]}'
    return _test


for _c in DATA['cases']:
    setattr(ParseReportCaseTests, 'test_' + _c['id'].replace('-', '_'), _make(_c))


class ParseReportPropertyTests(_ReportMixin, unittest.TestCase):
    """RPT-P1 … RPT-P5：报告的全局性质。"""

    def test_RPT_P1_allowed_fields_whitelists(self) -> None:
        """RPT-P1 allowed_fields：我方/对手清单互斥于对侧槽位，均不含成交与剩余量字段。"""
        allowed_for = S.sym('allowed_fields_for')
        sent, recv = set(S.sym('ALLOWED_FIELDS_SENT')), set(S.sym('ALLOWED_FIELDS_RECEIVED'))
        self.assertEqual(set(allowed_for('sent')), sent)
        self.assertEqual(set(allowed_for('received')), recv)
        self.assertEqual(sent, {'bond_code', 'our_direction', 'exercise_flag', 'settlement_raw', 'our_account_raw', 'yield_pct', 'volume_wan'})
        self.assertEqual(recv, {'bond_code', 'exercise_flag', 'counter_yield_pct', 'counter_volume_wan'})
        self.assertFalse({f for f in sent if f.startswith('counter_')})
        self.assertFalse(recv & {'yield_pct', 'volume_wan', 'our_direction', 'settlement_raw', 'our_account_raw'})
        for forbidden in ('filled_volume_wan', 'remaining_volume_wan', 'deal_id', 'status'):
            self.assertNotIn(forbidden, sent | recv)
        aliases = S.sym('LLM_FIELD_ALIASES')
        self.assertEqual(aliases.get('our_yield_pct'), 'yield_pct')
        self.assertEqual(aliases.get('our_volume_wan'), 'volume_wan')

    def _replay_reports(self, messages: list[dict]):
        state: dict = {}
        history: list[dict] = []
        for m in messages:
            t0 = time.perf_counter()
            outcome = self.engine.run(m, state, S.to_history(history))
            report = self.build_report(m, outcome)
            yield m, outcome, report, (time.perf_counter() - t0) * 1000
            state = outcome.result.get('state') or {}
            history.append(m)

    def test_RPT_P2_masking_invariant_over_231_turns(self) -> None:
        """RPT-P2 残余遮罩：231 轮每个已消费 token 的原文不在其片段 residual_masked 中以原样残留（数字/券码类）。"""
        for si in range(len(S.benchmark_segments())):
            for m, _o, report, _ms in self._replay_reports(S.segment_messages(si)):
                for seg in report.segments:
                    text = seg.text or ''
                    residual = seg.residual_masked or ''
                    for c in seg.consumed or []:
                        start, end = getattr(c, 'start', None), getattr(c, 'end', None)
                        if start is None or end is None or not text:
                            continue
                        token = text[start:end] if 0 <= start < end <= len(text) else ''
                        if len(token) >= 2 and any(ch.isdigit() for ch in token) and token not in text.replace(token, '', 1):
                            with self.subTest(msg=m['message_id'], token=token):
                                self.assertNotIn(token, residual, f'{m["message_id"]} 已消费 {token!r}（{c.kind}）未遮罩：{residual!r}')

    def test_RPT_P3_formatted_samples_fully_cut(self) -> None:
        """RPT-P3 S01–S20、B01–B29 两种角色下 quote_residual_lines 为空（已切出的行不送 F-C）。"""
        fmt = S.load_json('formatted_quote_samples.json')
        items = [(s['id'], s['raw_text']) for s in fmt['samples']] + [(b['id'], b['raw_text']) for b in fmt['batch_corpus'] if b['kind'] != 'pledge_quote']
        for sid, text in items:
            for role in ('sent', 'received'):
                with self.subTest(sample=sid, role=role):
                    _m, _o, report = self.run_report([], [role, text], conv=f'rptp3-{sid}-{role}')
                    self.assertEqual(list(report.quote_residual_lines or []), [], f'{sid} {role}')

    def test_RPT_P4_fast_path_latency_and_ratio_231(self) -> None:
        """RPT-P4 231 轮：规则快路径单条中位数 < 50ms；快路径比例仅记录。"""
        lat, fast = [], 0
        total = 0
        for si in range(len(S.benchmark_segments())):
            for _m, outcome, report, ms in self._replay_reports(S.segment_messages(si)):
                total += 1
                if report.fast_path:
                    fast += 1
                    lat.append(ms)
        self.assertTrue(lat, '231 轮中没有任何快路径消息')
        self.assertLess(statistics.median(lat), 50.0, f'快路径中位耗时 {statistics.median(lat):.1f}ms')
        print(f'\n[RPT-P4] fast_path {fast}/{total} = {fast / total:.1%}; median {statistics.median(lat):.1f}ms')

    @unittest.skipUnless(S.FULL_CORPUS, '需 HUAXIA_MSG_PARSER_CORPUS=1（1138 条语料）')
    def test_RPT_P5_fast_path_ratio_1138_corpus(self) -> None:
        """RPT-P5 1138 条语料快路径比例 >= 85%（草案 §4.1：调用模型的消息 < 15%）。"""
        import json
        total = fast = 0
        for line in S.CORPUS_PATH.read_text(encoding='utf-8').splitlines():
            case = json.loads(line)
            msgs = [S.make_message(m['message_id'], m['raw_text'], m['message_direction'], conv=case['case_id'], idx=i)
                    for i, m in enumerate(case['messages']) if m.get('message_direction') in ('sent', 'received')]
            for _m, _o, report, _ms in self._replay_reports(msgs):
                total += 1
                fast += 1 if report.fast_path else 0
        self.assertGreaterEqual(fast / max(total, 1), 0.85, f'快路径 {fast}/{total}')


if __name__ == '__main__':
    unittest.main()
