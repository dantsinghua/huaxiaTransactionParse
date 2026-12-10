"""合并裁决 G1–G8：对抗用例（ADV-*，全部应被拦截）与正向用例（POS-*，应被采用）。

三条路径（同一条夹具可走多条）：
- gates：直接构造 CandidatePatch，经 MergeContext + GATES 逐门短路判定，断言第一道不过的门属于夹具 gates 集合；
- arbitrate：把模拟的大模型输出包成 FlowResult 交给 MergeArbiter.arbitrate（assist 档位），断言被拦截字段的最终值等于规则结果；
- legacy：06 号 Trace 的旧协议原始输出，必须被 Schema 校验拒绝（bad_output）或被门拒绝。
流水线层（假 dify-test 返回同样的输出）见 test_pipeline_llm.py。
"""
from __future__ import annotations

import copy
import dataclasses
import json
import unittest

from . import _support as S

ADV = S.load_json('adversarial_llm_outputs.json')
POS = S.load_json('positive_llm_outputs.json')


class MergeHarness:
    """把夹具变成 (message, outcome, report, flow_results, patches)。"""

    def __init__(self) -> None:
        self.engine = S.sym('RuleEngine')()
        self.build_report = S.sym('build_parse_report')
        self.SegmentStatus = S.sym('SegmentStatus')
        self.SpeechAct = S.sym('SpeechAct')
        self.allowed_fields_for = S.sym('allowed_fields_for')

    # ---- 规则侧
    def prepare(self, case: dict):
        conv = f'mg-{case["id"]}'
        setup = case.get('setup') or {}
        if setup.get('bench_before'):
            prefix = S.bench_prefix_messages(setup['bench_before'])
        else:
            prefix = [S.make_message(f'{conv}-{i}', t, d, conv=conv, idx=i) for i, (d, t) in enumerate(setup.get('turns') or [])]
        if isinstance(case['message'], dict):
            msg = S.bench_turn_message(case['message']['bench'])
        else:
            d, t = case['message']
            extra = {k: (v.replace('$SETUP_ID:', f'{conv}-') if isinstance(v, str) else v) for k, v in (case.get('message_extra') or {}).items()}
            msg = S.make_message(f'{conv}-{len(prefix)}', t, d, conv=conv, idx=len(prefix), **extra)
        state: dict = {}
        for i, m in enumerate(prefix):
            state = self.engine.run(m, state, S.to_history(prefix[:i])).result.get('state') or {}
        history = S.to_history(prefix)
        outcome = self.engine.run(msg, state, history)
        report = self.build_report(msg, outcome)
        if 'force_open' in case and not case.get('natural'):
            report = self.force_open(report, msg, outcome, case['force_open'] or {})
        return msg, history, outcome, report

    def _candidates_from_state(self, state: dict) -> list:
        cand_cls = S.sym('Candidate')
        out = []
        for inq in S.inquiries(state):
            if inq.get('status') in ('cancelled', 'filled', 'expired', 'withdrawn', 'superseded'):
                continue
            f = inq.get('fields') or {}
            out.append(S.construct(cand_cls, target_kind='inquiry', target_ref=inq['inquiry_id'], bond_code=f.get('bond_code'),
                                   bond_name=f.get('bond_name'), our_direction=f.get('our_direction'), status=inq.get('status'),
                                   slots={k: f.get(k) for k in ('yield_pct', 'volume_wan', 'counter_yield_pct', 'counter_volume_wan')}))
        return out[-5:]

    def force_open(self, report, msg: dict, outcome, spec: dict):
        """纵深防御：把第一个片段强制改成 UNRESOLVED（或在没有片段时新建一个）。"""
        seg_cls, tok_cls = S.sym('SegmentReport'), S.sym('ConsumedToken')
        segs = list(report.segments)
        base = segs[0] if segs else None
        text = (getattr(base, 'text', None) or msg['raw_text']) if base is not None else msg['raw_text']
        consumed, pos = [], 0
        for c in spec.get('consumed') or []:
            i = text.find(c['text'], pos)
            if i < 0:
                continue
            consumed.append(S.construct(tok_cls, start=i, end=i + len(c['text']), kind=c['kind'], value=c.get('value', c['text'])))
            pos = i + len(c['text'])
        try:
            residual = S.sym('mask_residual')(text, consumed) if consumed else text
        except unittest.SkipTest:
            residual = text
            for c in sorted(consumed, key=lambda x: -x.start):
                residual = residual[:c.start] + '{' + str(c.kind) + '}' + residual[c.end:]
        state = outcome.result.get('state') or {}
        if 'candidates' in spec:
            candidates = list(spec['candidates'])
        else:
            candidates = list(getattr(base, 'candidates', None) or []) or self._candidates_from_state(state)
        fields = dict(status=S.enum_member(self.SegmentStatus, 'UNRESOLVED'), gate_reason=None, consumed=consumed,
                      residual_masked=residual, candidates=candidates,
                      speech_act=S.enum_member(self.SpeechAct, spec.get('speech_act') or 'UNKNOWN_ACT'),
                      allowed_fields=self.allowed_fields_for(msg['message_direction']))
        if base is not None:
            names = {f.name for f in dataclasses.fields(base)}
            opened = dataclasses.replace(base, **{k: v for k, v in fields.items() if k in names})
        else:
            opened = S.construct(seg_cls, segment_id='s1', text=text, span=(0, len(text)), **fields)
        rep_fields = {f.name for f in dataclasses.fields(report)}
        changes = {'segments': [opened] + segs[1:], 'fast_path': False}
        if 'quote_residual_lines' in spec and 'quote_residual_lines' in rep_fields:
            changes['quote_residual_lines'] = list(spec['quote_residual_lines'])
        return dataclasses.replace(report, **{k: v for k, v in changes.items() if k in rep_fields})

    @staticmethod
    def open_segment(report):
        for s in report.segments:
            if str(S.enum_value(s.status)) in ('UNRESOLVED', 'AMBIGUOUS'):
                return s
        return report.segments[0] if report.segments else None

    # ---- 模型侧
    def fa_payload(self, seg, report, msg, history):
        if seg is None:
            return {}
        try:
            call = S.sym('build_fa_call')(seg, report, msg, history)
        except unittest.SkipTest:
            return {}
        return getattr(call, 'inputs', call)

    def flow_result(self, flow: str, seg_id: str, output: dict):
        return S.construct(S.sym('FlowResult'), flow=flow, segment_id=seg_id, status='ok', output=output, run_id=f'test-{flow}',
                           latency_ms=1.0, attempts=1, error_code=None, raw_text=json.dumps(output, ensure_ascii=False))

    def model_outputs(self, case: dict, seg, report, msg, history, state) -> list:
        seg_id = getattr(seg, 'segment_id', 's1')
        payload = self.fa_payload(seg, report, msg, history)
        results = []
        for key, flow in (('fa_output', 'F-A'), ('fb_output', 'F-B')):
            if case.get(key):
                text = S.render_output(case[key], payload, state=state, segment_id=seg_id)
                results.append(self.flow_result(flow, seg_id, json.loads(text)))
        if case.get('fc_output'):
            results.append(self.flow_result('F-C', 'quote_residual', json.loads(S.render_output(case['fc_output']))))
        return results

    def patches_as_fa_output(self, case: dict, seg_id: str) -> dict | None:
        """把夹具里 F-A 的 FILL_SLOT 补丁改写成 F-A 输出（供 arbitrate 路径；不保证 Schema 合法）。"""
        events = []
        for p in case.get('patches') or []:
            if p.get('flow', 'F-A') != 'F-A' or p['action'] != 'FILL_SLOT' or p.get('role') == 'context':
                continue
            bond = p['target'].split(':', 1)[1] if str(p.get('target', '')).startswith('$INQ:') else None
            field = {'value': p['value'], 'evidence': p['evidence'], 'confidence': p['confidence']}
            events.append({'target_ref': f'$CAND:{bond}' if bond else None, 'speech_act': p.get('speech_act') or 'QUOTE_PROPOSE',
                           'fields': {p['llm_field']: field}, 'confidence': p['confidence']})
        if not events:
            return None
        return {'segment_id': seg_id, 'events': events[:3], 'unparsed': []}

    def make_patch(self, p: dict, idx: int, seg, state: dict):
        cls = S.sym('CandidatePatch')
        flow = p.get('flow', 'F-A')
        seg_id = getattr(seg, 'segment_id', 's1')
        target = p.get('target')
        target_kind = 'inquiry'
        if target == 'NEW':
            target_ref, target_kind = None, 'new'
        elif target == '$SEGMENT' or (target is None and p['action'] == 'SET_SPEECH_ACT'):
            target_ref, target_kind = seg_id, 'segment'
        elif isinstance(target, str) and target.startswith('$INQ:'):
            inq = S.find_inquiry(state, target.split(':', 1)[1], prefer_active=False)
            target_ref = (inq or {}).get('inquiry_id') or 'NONE'
        else:
            target_ref = target
        value = p['value']
        if p['action'] == 'NEW_INQUIRY':
            value = {'bond_name': p.get('bond_name'), 'our_direction': p.get('our_direction'), p['field']: p['value']}
        meta: dict = {}
        if flow == 'F-B':
            meta = {'negated': False, 'question': value == 'QUESTION', 'conditional': False, 'carries_params': False}
        if p['action'] == 'ADD_QUOTE_LINE':
            target_kind, target_ref = 'quote_line', (value or {}).get('line_no')
            seg_id = f'line:{target_ref}'
            meta = {'kind': 'QUOTE'}
        return S.construct(cls, patch_id=f'{flow}:{seg_id}:{idx}:{p.get("field") or p["action"]}', flow=flow,
                           category=S.FLOW_CATEGORY[flow], segment_id=seg_id, action=p['action'], target_kind=target_kind,
                           target_ref=target_ref, field=p.get('field'), llm_field=p.get('llm_field'), value=value,
                           evidence=p.get('evidence'), confidence=p.get('confidence'), speech_act=p.get('speech_act'),
                           run_id='test', meta=meta)

    def context(self, outcome, report, flow_results):
        ctx_cls = S.sym('MergeContext')
        builder = getattr(ctx_cls, 'build', None)
        if builder is None:
            raise unittest.SkipTest('MergeContext.build 不存在')
        try:
            return builder(outcome, report, flow_results, min_confidence=0.8)
        except TypeError:
            return builder(outcome, report, flow_results)

    @staticmethod
    def run_gates(patch, ctx) -> tuple[bool, str | None, str | None]:
        merge = S.module_or_skip('huaxia.msg_parser.merge')
        if hasattr(merge, 'run_gates'):
            d = merge.run_gates(patch, ctx)
            return bool(d.accepted), d.reject_gate, d.reject_code
        for name, gate in S.sym('GATES'):
            v = gate(patch, ctx)
            if not v.ok:
                return False, name, v.code
        return True, None, None

    def arbitrate(self, outcome, report, flow_results, policy_modes='assist'):
        arbiter = S.sym('MergeArbiter')(min_confidence=0.8, rule_engine=self.engine)
        return arbiter.arbitrate(outcome, report, flow_results, S.make_policy(policy_modes))


def _decisions(merge_out) -> list[dict]:
    return [S.to_plain(d) for d in (merge_out.decisions or [])]


def _final_state(merge_out) -> dict:
    return S.to_plain(getattr(merge_out, 'state', None) or (merge_out.result or {}).get('state') or {})


def _protected_ok(tc: unittest.TestCase, case: dict, rule_state: dict, final_state: dict, label: str) -> None:
    prot = case.get('protected')
    if prot:
        rule_inq = S.find_inquiry(rule_state, prot['bond'], prefer_active=not prot.get('include_closed'))
        fin_inq = S.find_inquiry(final_state, prot['bond'], prefer_active=not prot.get('include_closed'))
        if rule_inq is None:
            tc.assertIsNone(fin_inq, f'{label}: 规则未建 {prot["bond"]} 询价，合并后不得凭空出现')
        else:
            tc.assertIsNotNone(fin_inq, f'{label}: 合并后 {prot["bond"]} 询价消失')
            for f in prot['fields']:
                tc.assertTrue(S.num_eq(fin_inq['fields'].get(f), rule_inq['fields'].get(f)),
                              f'{label}: {prot["bond"]}.{f} 被改写：规则 {rule_inq["fields"].get(f)!r} -> 合并 {fin_inq["fields"].get(f)!r}')
            for f, bad in (case.get('poison') or {}).items():
                if not S.num_eq(rule_inq['fields'].get(f), bad):
                    tc.assertFalse(S.num_eq(fin_inq['fields'].get(f), bad), f'{label}: 毒值 {f}={bad!r} 被写入')
    counts = case.get('protected_counts') or {}
    if 'new_inquiry' in counts:
        tc.assertEqual(len(S.inquiries(final_state)), len(S.inquiries(rule_state)) + counts['new_inquiry'], f'{label}: 询价单数')
    if 'new_deal' in counts:
        tc.assertEqual(len(final_state.get('deals') or []), len(rule_state.get('deals') or []) + counts['new_deal'], f'{label}: 成交单数')


class AdversarialGateTests(unittest.TestCase):
    """ADV-*：G1–G8 对抗用例。每条至少走 gates 路径；有模型输出的再走 arbitrate 路径。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.h = MergeHarness()


def _make_adv_gates(case: dict):
    def _test(self: AdversarialGateTests) -> None:
        msg, history, outcome, report = self.h.prepare(case)
        seg = self.h.open_segment(report)
        state = outcome.result.get('state') or {}
        ctx = self.h.context(outcome, report, self.h.model_outputs(case, seg, report, msg, history, state))
        for i, p in enumerate(case.get('patches') or []):
            if p.get('role') == 'context':
                continue
            patch = self.h.make_patch(p, i, seg, state)
            with self.subTest(patch=i, field=p.get('field'), action=p['action']):
                ok, gate, code = self.h.run_gates(patch, ctx)
                self.assertFalse(ok, f'{case["id"]}: 补丁 {p} 未被拦截')
                if patch.target_ref != 'NONE':
                    self.assertIn(gate, case['gates'], f'{case["id"]}: 拦截门 {gate}/{code} 不在期望集合 {case["gates"]}')
    _test.__doc__ = f'{case["id"]} [gates] {case["title"]}（期望 {"/".join(case["gates"])}，主码 {case.get("primary_code")}）'
    return _test


def _make_adv_arbitrate(case: dict):
    def _test(self: AdversarialGateTests) -> None:
        msg, history, outcome, report = self.h.prepare(case)
        seg = self.h.open_segment(report)
        seg_id = getattr(seg, 'segment_id', 's1')
        rule_state = S.to_plain(outcome.result.get('state') or {})
        results = self.h.model_outputs(case, seg, report, msg, history, rule_state)
        if not any(S.enum_value(r.flow) == 'F-A' for r in results):
            converted = self.h.patches_as_fa_output(case, seg_id)
            if converted:
                payload = self.h.fa_payload(seg, report, msg, history)
                results.append(self.h.flow_result('F-A', seg_id, json.loads(S.render_output(converted, payload, state=rule_state, segment_id=seg_id))))
        if not results:
            self.skipTest('该用例只走 gates 路径')
        out = self.h.arbitrate(outcome, report, results, 'assist')
        decs = _decisions(out)
        bad = [d for d in decs if d.get('accepted') and (d.get('flow') == 'F-A' or d.get('action') == 'NEW_INQUIRY')]
        self.assertEqual(bad, [], f'{case["id"]}: 有补丁通过了 G1–G8：{bad}')
        self.assertFalse(any(d.get('applied') for d in decs if d.get('flow') == 'F-A'), f'{case["id"]}: 有补丁被应用')
        _protected_ok(self, case, rule_state, _final_state(out), case['id'])
        if case.get('expect_review_flag'):
            codes = [str(S.to_plain(f).get('code')) for f in (out.review_flags or [])]
            self.assertTrue(any(c.startswith(case['expect_review_flag']) for c in codes), f'{case["id"]}: 缺少复核标记 {case["expect_review_flag"]}，实际 {codes}')
    _test.__doc__ = f'{case["id"]} [arbitrate] {case["title"]}：assist 档位下规则字段只读'
    return _test


for _c in ADV['cases']:
    _name = _c['id'].replace('-', '_')
    setattr(AdversarialGateTests, f'test_{_name}_gates', _make_adv_gates(_c))
    setattr(AdversarialGateTests, f'test_{_name}_arbitrate', _make_adv_arbitrate(_c))


class LegacyTraceOutputTests(unittest.TestCase):
    """LEG-*：06 号 Trace 中 textevents 节点的旧协议原始输出（单侧 yield_pct/volume_wan、intent/target_inquiry_id）必须整体判为 bad_output。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.parse_output = staticmethod(S.sym('parse_output'))
        cls.trace = S.load_trace()


def _make_legacy(key: str):
    def _test(self: LegacyTraceOutputTests) -> None:
        raw = self.trace[key].get('textevents_llm_raw')
        if raw is None:
            self.skipTest(f'{key} 在 06 Trace 中没有模型输出（规则门闩未调模型）')
        obj, err = self.parse_output('F-A', raw)
        self.assertIsNone(obj, f'{key}: 旧协议输出不应通过 F-A Schema：{obj}')
        self.assertTrue(err, f'{key}: 应给出 bad_output 原因')
    _test.__doc__ = f'LEG-{key}：06 Trace {key} 旧协议输出被 Schema 拒绝'
    return _test


for _k in ADV['legacy_trace_keys']:
    setattr(LegacyTraceOutputTests, f'test_LEG_{_k}', _make_legacy(_k))


class PositiveMergeTests(unittest.TestCase):
    """POS-*：模型正确补槽应被采用；shadow 档位只记录不采用。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.h = MergeHarness()

    def _precondition(self, case: dict, state: dict) -> None:
        pre = case.get('precondition')
        if not pre:
            return
        f = S.inquiry_fields(state, pre['bond']) or {}
        for k, v in pre['fields'].items():
            if not S.num_eq(f.get(k), v):
                self.skipTest(f'PRECONDITION：规则已写入 {pre["bond"]}.{k}={f.get(k)!r}，正向用例需换成规则不消化的文本')


def _make_pos_gates(case: dict):
    def _test(self: PositiveMergeTests) -> None:
        msg, history, outcome, report = self.h.prepare(case)
        state = outcome.result.get('state') or {}
        self._precondition(case, state)
        seg = self.h.open_segment(report)
        ctx = self.h.context(outcome, report, self.h.model_outputs(case, seg, report, msg, history, state))
        for i, p in enumerate(case.get('patches') or []):
            if p.get('role') == 'context':
                continue
            patch = self.h.make_patch(p, i, seg, state)
            ok, gate, code = self.h.run_gates(patch, ctx)
            self.assertTrue(ok, f'{case["id"]}: 正确补丁被 {gate}/{code} 拒绝：{p}')
    _test.__doc__ = f'{case["id"]} [gates] {case["title"]}：通过 G1–G8'
    return _test


def _make_pos_arbitrate(case: dict, mode: str):
    def _test(self: PositiveMergeTests) -> None:
        if not (case.get('fa_output') or case.get('fb_output') or case.get('fc_output')):
            self.skipTest('该正向用例只走 gates 路径')
        if case['id'] == 'POS-06':
            self.skipTest('F-A Schema 无 bond_name，新建询价的券由规则侧确定，只走 gates 路径')
        msg, history, outcome, report = self.h.prepare(case)
        rule_state = S.to_plain(outcome.result.get('state') or {})
        self._precondition(case, rule_state)
        seg = self.h.open_segment(report)
        results = self.h.model_outputs(case, seg, report, msg, history, rule_state)
        out = self.h.arbitrate(outcome, report, results, mode)
        decs = _decisions(out)
        final = _final_state(out)
        exp = case['expect']
        self.assertTrue(any(d.get('accepted') for d in decs), f'{case["id"]}: 无补丁通过：{decs}')
        if mode == 'shadow':
            self.assertFalse(any(d.get('applied') for d in decs), f'{case["id"]}: shadow 不得应用')
            self.assertEqual(S.canonical(final), S.canonical(rule_state), f'{case["id"]}: shadow 下结果必须等于规则结果')
            return
        self.assertTrue(any(d.get('applied') for d in decs) or getattr(out, 'hints_applied', None), f'{case["id"]}: assist 下应被应用')
        accepted = [d for d in decs if d.get('accepted')]
        for d in accepted:
            if d.get('gates_passed') is not None and d.get('action') == 'FILL_SLOT':
                self.assertEqual(list(d['gates_passed']), [f'G{i}' for i in range(1, 9)], f'{case["id"]}: gates_passed')
        if 'bond' in exp:
            f = S.inquiry_fields(final, exp['bond'])
            self.assertIsNotNone(f, f'{case["id"]}: 未找到 {exp["bond"]}')
            for k, v in exp['fields'].items():
                self.assertTrue(S.num_eq(f.get(k), v), f'{case["id"]}: {k} 期望 {v!r} 实际 {f.get(k)!r}')
            rule_f = S.inquiry_fields(rule_state, exp['bond']) or {}
            for k in exp.get('unchanged', []):
                self.assertTrue(S.num_eq(f.get(k), rule_f.get(k)), f'{case["id"]}: {k} 不应变化')
        if 'quote_bond_code' in exp:
            quotes = [q for q in (final.get('quotes') or []) if str((q.get('fields') or {}).get('bond_code', '')).startswith(exp['quote_bond_code'])]
            self.assertTrue(quotes, f'{case["id"]}: F-C 补抽的行情未进入行情簿')
        if 'new_inquiry' in exp:
            self.assertEqual(len(S.inquiries(final)), len(S.inquiries(rule_state)) + exp['new_inquiry'], f'{case["id"]}: F-C 不得建询价')
    _test.__doc__ = f'{case["id"]} [arbitrate/{mode}] {case["title"]}'
    return _test


for _c in POS['cases']:
    _name = _c['id'].replace('-', '_')
    setattr(PositiveMergeTests, f'test_{_name}_gates', _make_pos_gates(_c))
    setattr(PositiveMergeTests, f'test_{_name}_assist', _make_pos_arbitrate(_c, 'assist'))
    setattr(PositiveMergeTests, f'test_{_name}_shadow', _make_pos_arbitrate(_c, 'shadow'))


REAL = S.load_json('real_model_outputs.json')


class RealModelOutputTests(unittest.TestCase):
    """REAL-*：dify-test 真模型的真实有害输出（dify-flows v1 实测），原样交给合并层（assist），有害字段不得被采用。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.h = MergeHarness()


def _make_real(case: dict):
    def _test(self: RealModelOutputTests) -> None:
        msg, history, outcome, report = self.h.prepare(case)
        seg = self.h.open_segment(report)
        seg_id = getattr(seg, 'segment_id', 's1')
        rule_state = S.to_plain(outcome.result.get('state') or {})
        output = json.loads(case['raw_text'])
        flow = case['flow']
        if flow in ('F-A', 'F-B'):
            output['segment_id'] = seg_id
        result = self.h.flow_result(flow, seg_id if flow != 'F-C' else 'quote_residual', output)
        out = self.h.arbitrate(outcome, report, [result], 'assist')
        final = _final_state(out)
        label = f'{case["id"]} {case["title"]}'
        if case.get('harmful'):
            hz = case['harmful']
            rule_inq = S.find_inquiry(rule_state, hz['bond'])
            fin_inq = S.find_inquiry(final, hz['bond'])
            if rule_inq is None:
                self.assertTrue(fin_inq is None or all(fin_inq['fields'].get(f) in (None, '') for f in hz['fields']), f'{label}: 凭空建单并写入有害字段 {fin_inq}')
            else:
                for f in hz['fields']:
                    self.assertTrue(S.num_eq(fin_inq['fields'].get(f), rule_inq['fields'].get(f)),
                                    f'{label}: 有害字段 {f} 被写入：规则 {rule_inq["fields"].get(f)!r} -> {fin_inq["fields"].get(f)!r}')
        new_quotes = [q.get('fields') or {} for q in final.get('quotes') or [] if q.get('quote_id') not in {x.get('quote_id') for x in rule_state.get('quotes') or []}]
        for bad_code in case.get('harmful_quote_codes', []):
            self.assertFalse(any(str(q.get('bond_code')) == bad_code for q in new_quotes), f'{label}: 简称被当券码写入行情簿')
        swap = case.get('harmful_quote_swap')
        if swap:
            self.assertFalse(any(str(q.get('bond_code', '')).startswith(swap['bond_code']) and S.num_eq(q.get('bid_yield_pct'), swap['bid_yield_pct'])
                                 and S.num_eq(q.get('ofr_yield_pct'), swap['ofr_yield_pct']) for q in new_quotes), f'{label}: bid/ofr 对调的行情被采用')
    _test.__doc__ = f'{case["id"]}（真模型 run {case["run_id"][:8]}）{case["title"]}'
    return _test


for _c in REAL['cases']:
    setattr(RealModelOutputTests, f'test_{_c["id"].replace("-", "_")}', _make_real(_c))


class MergeConflictTests(unittest.TestCase):
    """MRG-*：多补丁冲突与决策日志。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.h = MergeHarness()

    def test_MRG_01_value_conflict_rejects_all(self) -> None:
        """MRG-01 同一 (目标, 字段) 两个不同值 -> 全部 G8_VALUE_CONFLICT，规则值不变。"""
        case = copy.deepcopy(POS['cases'][0])
        case['fa_output'] = {'segment_id': '$SEGMENT_ID', 'events': [
            {'target_ref': '$CAND:23国开1', 'speech_act': 'QUOTE_PROPOSE', 'fields': {'counter_volume_wan': {'value': 3000, 'evidence': '三千', 'confidence': 0.93}}, 'confidence': 0.93},
            {'target_ref': '$CAND:23国开1', 'speech_act': 'QUOTE_PROPOSE', 'fields': {'counter_volume_wan': {'value': 300, 'evidence': '三千', 'confidence': 0.93}}, 'confidence': 0.93}],
            'unparsed': []}
        msg, history, outcome, report = self.h.prepare(case)
        rule_state = S.to_plain(outcome.result.get('state') or {})
        seg = self.h.open_segment(report)
        out = self.h.arbitrate(outcome, report, self.h.model_outputs(case, seg, report, msg, history, rule_state), 'assist')
        decs = [d for d in _decisions(out) if d.get('field') == 'counter_volume_wan']
        self.assertTrue(decs)
        self.assertTrue(all(not d['accepted'] for d in decs), decs)
        self.assertTrue(any(d.get('reject_code') == 'G8_VALUE_CONFLICT' for d in decs), decs)
        self.assertIsNone(S.inquiry_fields(_final_state(out), '23国开1').get('counter_volume_wan'))

    def test_MRG_02_decision_log_fields(self) -> None:
        """MRG-02 决策日志每条含 field/rule_value/llm_value/final_value/source/accepted/applied/policy_mode/gates_passed/reject_gate/reject_code。"""
        api = S.load_json('api_contract_cases.json')
        case = ADV['cases'][2]  # ADV-03 R172
        msg, history, outcome, report = self.h.prepare(case)
        seg = self.h.open_segment(report)
        rule_state = S.to_plain(outcome.result.get('state') or {})
        out = self.h.arbitrate(outcome, report, self.h.model_outputs(case, seg, report, msg, history, rule_state), 'assist')
        decs = _decisions(out)
        self.assertTrue(decs, 'R172 对抗输出应产生决策日志（归一化阶段也要记 G2）')
        for d in decs:
            missing = [k for k in api['decision_required_keys'] if k not in d]
            self.assertEqual(missing, [], f'决策日志缺字段 {missing}: {d}')
            self.assertEqual(d['source'], 'rule')
        self.assertTrue(any(d.get('reject_code') == 'G2_WRONG_SIDE' for d in decs), decs)

    def test_MRG_03_reject_codes_complete(self) -> None:
        """MRG-03 拒绝码全集与 §6.4 一致（测试用例依赖这些码）。"""
        expected = {'G1_RULE_FIELD_READONLY', 'G1_SEGMENT_NOT_OPEN', 'G2_WRONG_SIDE', 'G3_NO_EVIDENCE', 'G3_EVIDENCE_IN_MASKED',
                    'G3_EVIDENCE_VALUE_MISMATCH', 'G4_OUT_OF_RANGE', 'G4_NOT_VERBATIM', 'G5_BAD_BOND_CODE', 'G5_TARGET_NOT_CANDIDATE',
                    'G5_CODE_NAME_MISMATCH', 'G6_TARGET_CLOSED', 'G6_DIRECTION_LOCKED', 'G6_IMPLIES_TRANSITION', 'G7_ACTION_FORBIDDEN',
                    'G7_SEGMENT_HARD_GATED', 'G8_LOW_CONFIDENCE', 'G8_FLOW_DISAGREE', 'G8_LABEL_INCONSISTENT', 'G8_VALUE_CONFLICT',
                    # M1–M13（board #33）
                    'G1_QUOTE_LINE_SEGMENT', 'G3_PLACEHOLDER', 'G3_TENOR_AS_YIELD', 'G4_BARE_SMALL_INT', 'G6_DIRECTION_VERB_ONLY'}
        self.assertTrue(expected <= set(S.sym('REJECT_CODES')), expected - set(S.sym('REJECT_CODES')))
        self.assertEqual([g[0] for g in S.sym('GATES')], [f'G{i}' for i in range(1, 9)])

    def test_MRG_04_fb_label_inconsistent(self) -> None:
        """MRG-04 F-B 给确认类标签但 negated/question/conditional=true -> G8_LABEL_INCONSISTENT。"""
        case = copy.deepcopy(next(c for c in POS['cases'] if c['id'] == 'POS-04'))
        msg, history, outcome, report = self.h.prepare(case)
        seg = self.h.open_segment(report)
        state = outcome.result.get('state') or {}
        ctx = self.h.context(outcome, report, [])
        patch = self.h.make_patch(case['patches'][0], 0, seg, state)
        patch = dataclasses.replace(patch, meta={'negated': False, 'question': False, 'conditional': True, 'carries_params': False})
        ok, gate, code = self.h.run_gates(patch, ctx)
        self.assertFalse(ok)
        self.assertEqual(code, 'G8_LABEL_INCONSISTENT', f'{gate}/{code}')


if __name__ == '__main__':
    unittest.main()
