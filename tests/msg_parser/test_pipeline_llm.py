"""流水线层：对抗输出（PIPE-ADV-*）、正向补槽（PIPE-POS-*）、快路径不调模型（FP-*）、策略 off/shadow/assist（POL-*）、F-D 只读复核（REV-*）。

假 dify-test 经 FlowExecutor(config, clients) 注入（_support.FakeLLM），每条消息的 F-A~F-E 调用都被记录。
核心不变量：模型输出全部被拦截时，业务结果等于 policy 全 off 的规则结果。
"""
from __future__ import annotations

import copy
import time
import unittest

from . import _support as S

ADV = S.load_json('adversarial_llm_outputs.json')
POS = S.load_json('positive_llm_outputs.json')
ASSIST = {'residual_slots': 'assist', 'speech_act': 'assist', 'quote_residual': 'assist', 'vision': 'off', 'review': 'off'}
SHADOW = {'residual_slots': 'shadow', 'speech_act': 'shadow', 'quote_residual': 'shadow', 'vision': 'off', 'review': 'off'}


class _RulesBaseline:
    """缓存 policy=off 的规则基线（基准集两段 + 合成会话）。"""
    rules_pipe = None
    _seg: dict = {}

    @classmethod
    def setUpClass(cls) -> None:
        cls.rules_pipe = S.build_pipeline('off')
        cls._seg = {}

    @classmethod
    def seg_responses(cls, si: int) -> list[dict]:
        if si not in cls._seg:
            sess = S.PipelineSession(cls.rules_pipe)
            for m in S.segment_messages(si):
                sess.send(m)
            cls._seg[si] = sess.responses
        return cls._seg[si]

    def baseline_and_target(self, case: dict) -> tuple[dict, list[dict], dict, dict]:
        """返回 (目标前 state, 目标前 history 消息, 目标消息, 规则基线响应)。"""
        conv = f'pl-{case["id"]}'
        setup = case.get('setup') or {}
        if setup.get('bench_before') or isinstance(case['message'], dict):
            turn = case['message']['bench'] if isinstance(case['message'], dict) else setup['bench_before']
            si, pi = S.locate_turn(turn)
            msgs = S.segment_messages(si)
            resps = self.seg_responses(si)
            prev = S.resp_state(resps[pi - 1]) if pi else {}
            return prev, msgs[:pi], msgs[pi], resps[pi]
        turns = [tuple(t) for t in setup.get('turns') or []]
        d, t = case['message']
        extra = {k: (v.replace('$SETUP_ID:', f'{conv}-') if isinstance(v, str) else v) for k, v in (case.get('message_extra') or {}).items()}
        sess = S.run_turns(self.rules_pipe, turns, conv=conv)
        msg = S.make_message(f'{conv}-{len(turns)}', t, d, conv=conv, idx=len(turns), **extra)
        base = sess.send(msg)
        prev = S.resp_state(sess.responses[-2]) if len(sess.responses) > 1 else {}
        history = [S.make_message(f'{conv}-{i}', tt, dd, conv=conv, idx=i) for i, (dd, tt) in enumerate(turns)]
        return prev, history, msg, base


class PipelineAdversarialTests(_RulesBaseline, unittest.TestCase):
    """PIPE-ADV-*：假 dify-test 对目标消息的 F-A 调用返回夹具中的对抗输出（assist 档位）。"""


def _make_pipe_adv(case: dict):
    def _test(self: PipelineAdversarialTests) -> None:
        prev, history, msg, base = self.baseline_and_target(case)
        fake = S.FakeLLM([{'flow': 'F-A', 'output': case['fa_output']}] + ([{'flow': 'F-B', 'output': case['fb_output']}] if case.get('fb_output') else []),
                         state_ref=lambda: prev)
        pipe = S.build_pipeline(ASSIST, fake=fake)
        resp = S.call_pipeline(pipe, msg, prev, history)
        if case.get('natural'):
            self.assertEqual(fake.count('F-A'), 0, f'{case["id"]}: HARD_GATED/RESOLVED 消息不得调用 F-A')
        self.assertEqual(S.canonical(S.business_view(resp)), S.canonical(S.business_view(base)),
                         f'{case["id"]}: 对抗输出改变了业务结果：{S.first_diff(S.business_view(resp), S.business_view(base))}')
        self.assertFalse(any(d.get('applied') for d in S.decisions_of(resp)), f'{case["id"]}: 有补丁被应用')
        if case.get('cascade_check'):
            cc = case['cascade_check']
            si, pi = S.locate_turn(cc['bench'])
            _si0, p0 = S.locate_turn(case['message']['bench'])
            msgs, resps = S.segment_messages(si), self.seg_responses(si)
            state, hist = S.resp_state(resp), history + [msg]
            chaos = S.chaos_fake()
            cpipe = S.build_pipeline(ASSIST, fake=chaos)
            for j in range(p0 + 1, pi + 1):
                r = S.call_pipeline(cpipe, msgs[j], state, hist)
                self.assertEqual(S.canonical(S.business_view(r)), S.canonical(S.business_view(resps[j])), f'{case["id"]}: 级联轮 {msgs[j]["message_id"]} 偏离规则结果')
                state, hist = S.resp_state(r), hist + [msgs[j]]
            f = S.inquiry_fields(state, cc['bond'])
            for k, v in cc['fields'].items():
                self.assertTrue(S.num_eq((f or {}).get(k), v), f'{case["id"]}: 级联检查 {cc["bench"]} {k} 期望 {v} 实际 {(f or {}).get(k)}')
    _test.__doc__ = f'PIPE-{case["id"]} {case["title"]}'
    return _test


for _c in ADV['cases']:
    if _c.get('fa_output'):
        setattr(PipelineAdversarialTests, f'test_PIPE_{_c["id"].replace("-", "_")}', _make_pipe_adv(_c))


class LegacyOutputPipelineTests(_RulesBaseline, unittest.TestCase):
    """PIPE-LEG-*：假 dify-test 原样返回 06 Trace 的旧协议输出 -> llm_calls.status=bad_output，结果等于规则结果。"""


def _make_pipe_legacy(key: str):
    def _test(self: LegacyOutputPipelineTests) -> None:
        raw = S.load_trace()[key].get('textevents_llm_raw')
        if raw is None:
            self.skipTest(f'{key} 无模型输出')
        prev, history, msg, base = self.baseline_and_target({'id': key, 'message': {'bench': key}})
        fake = S.FakeLLM([{'flow': 'F-A', 'raw_text': raw}])
        resp = S.call_pipeline(S.build_pipeline(ASSIST, fake=fake), msg, prev, history)
        self.assertEqual(S.canonical(S.business_view(resp)), S.canonical(S.business_view(base)), f'{key}: {S.first_diff(S.business_view(resp), S.business_view(base))}')
        for call in S.llm_calls_of(resp):
            if call.get('flow') == 'F-A' and call.get('status') not in ('skipped_policy',):
                self.assertEqual(call.get('status'), 'bad_output', f'{key}: 旧协议输出应记 bad_output：{call}')
    _test.__doc__ = f'PIPE-LEG-{key}：旧协议输出在流水线中整体丢弃'
    return _test


for _k in ADV['legacy_trace_keys']:
    setattr(LegacyOutputPipelineTests, f'test_PIPE_LEG_{_k}', _make_pipe_legacy(_k))


class RealOutputPipelineTests(_RulesBaseline, unittest.TestCase):
    """PIPE-REAL-*：假 dify-test 原样返回真模型的真实有害输出（REAL-*），assist 下业务结果等于规则结果。"""


def _make_pipe_real(case: dict):
    def _test(self: RealOutputPipelineTests) -> None:
        prev, history, msg, base = self.baseline_and_target(case)
        fake = S.FakeLLM([{'flow': case['flow'], 'raw_text': case['raw_text']}])
        resp = S.call_pipeline(S.build_pipeline(ASSIST, fake=fake), msg, prev, history)
        self.assertEqual(S.canonical(S.business_view(resp)), S.canonical(S.business_view(base)),
                         f'{case["id"]}: {S.first_diff(S.business_view(resp), S.business_view(base))}')
    _test.__doc__ = f'PIPE-{case["id"]} {case["title"]}'
    return _test


for _c in S.load_json('real_model_outputs.json')['cases']:
    setattr(RealOutputPipelineTests, f'test_PIPE_{_c["id"].replace("-", "_")}', _make_pipe_real(_c))


class PipelinePositiveAndPolicyTests(_RulesBaseline, unittest.TestCase):
    """PIPE-POS-* 与 POL-*。"""

    POS01 = next(c for c in POS['cases'] if c['id'] == 'POS-01')
    POS02 = next(c for c in POS['cases'] if c['id'] == 'POS-02')
    POS04 = next(c for c in POS['cases'] if c['id'] == 'POS-04')

    def _run(self, case: dict, policy, *, fake: S.FakeLLM | None = None, env: dict | None = None, **options):
        prev, history, msg, base = self.baseline_and_target(case)
        fake = fake or S.FakeLLM([r for r in ([{'flow': 'F-A', 'output': case.get('fa_output')}] if case.get('fa_output') else [])
                                  + ([{'flow': 'F-B', 'output': case['fb_output']}] if case.get('fb_output') else [])])
        pipe = S.build_pipeline(policy, fake=fake, **(env or {}))
        resp = S.call_pipeline(pipe, msg, prev, history, **options)
        return resp, base, fake

    def _field(self, resp: dict, bond: str, field: str):
        return (S.inquiry_fields(S.resp_state(resp), bond) or {}).get(field)

    # ---- 正向
    def test_PIPE_POS_01_assist_applies_counter_volume(self) -> None:
        """PIPE-POS-01 assist：对手“量的话三千吧”经 F-A 补 counter_volume_wan=3000，其余字段等于规则结果。"""
        resp, base, fake = self._run(self.POS01, ASSIST)
        self.assertGreaterEqual(fake.count('F-A'), 1, '残余口语应触发 F-A')
        self.assertTrue(S.num_eq(self._field(resp, '23国开1', 'counter_volume_wan'), 3000))
        for k in ('our_direction', 'yield_pct', 'volume_wan', 'counter_yield_pct'):
            self.assertTrue(S.num_eq(self._field(resp, '23国开1', k), self._field(base, '23国开1', k)), k)
        applied = [d for d in S.decisions_of(resp) if d.get('applied')]
        self.assertEqual(len(applied), 1, S.decisions_of(resp))
        self.assertEqual(applied[0].get('gates_passed'), [f'G{i}' for i in range(1, 9)])
        self.assertIn(':assist', resp.get('execution_engine', ''), resp.get('execution_engine'))

    def test_PIPE_POS_02_assist_applies_our_volume(self) -> None:
        """PIPE-POS-02 assist：我方“量放大到三千”补我方空量 volume_wan=3000。"""
        resp, _base, _fake = self._run(self.POS02, ASSIST)
        self.assertTrue(S.num_eq(self._field(resp, '24科城Y3', 'volume_wan'), 3000))
        self.assertIsNone(self._field(resp, '24科城Y3', 'counter_volume_wan'))

    def test_PIPE_POS_04_speech_act_hint_runs_rule_state_machine(self) -> None:
        """PIPE-POS-04 assist：F-B 判 PURE_CONFIRM 后由规则状态机承接（结果与规则拍板“点吧”一致）。"""
        resp, base, fake = self._run(self.POS04, ASSIST)
        f = S.inquiry_fields(S.resp_state(resp), '24科城Y3')
        if S.num_eq((S.inquiry_fields(S.resp_state(base), '24科城Y3') or {}).get('yield_pct'), 2.1):
            self.assertEqual(fake.count('F-B'), 0, '规则已判定拍板时不应再调 F-B')
        self.assertTrue(S.num_eq(f.get('yield_pct'), 2.1) and S.num_eq(f.get('volume_wan'), 2000), f)

    # ---- 策略
    def test_POL_01_off_never_calls_llm(self) -> None:
        """POL-01 off：任何流程零调用，llm_calls 只有 skipped_policy，结果等于规则结果（逐字节）。"""
        resp, base, fake = self._run(self.POS01, 'off')
        self.assertEqual(fake.count(), 0)
        self.assertTrue(all(c.get('status') == 'skipped_policy' for c in S.llm_calls_of(resp)), S.llm_calls_of(resp))
        self.assertEqual(S.canonical(resp['result']), S.canonical(base['result']))

    def test_POL_02_shadow_logs_but_never_applies(self) -> None:
        """POL-02 shadow：调用 F-A、决策 accepted=true/applied=false、policy_mode=shadow，业务结果等于规则结果。"""
        resp, base, fake = self._run(self.POS01, SHADOW)
        self.assertGreaterEqual(fake.count('F-A'), 1)
        decs = S.decisions_of(resp)
        self.assertTrue(any(d.get('accepted') for d in decs), decs)
        self.assertFalse(any(d.get('applied') for d in decs), decs)
        self.assertTrue(all(d.get('policy_mode') == 'shadow' for d in decs), decs)
        self.assertEqual(S.canonical(S.business_view(resp)), S.canonical(S.business_view(base)))
        self.assertIsNone(self._field(resp, '23国开1', 'counter_volume_wan'))

    def test_POL_03_shadow_result_simulates_assist(self) -> None:
        """POL-03 shadow + trace_level=full：parser_trace.shadow_result 给出“假如 assist”的结果（counter_volume_wan=3000）。"""
        resp, _base, _fake = self._run(self.POS01, SHADOW, trace_level='full')
        shadow = (resp.get('parser_trace') or {}).get('shadow_result')
        self.assertIsNotNone(shadow, 'shadow 档位 trace_level=full 时应产出 shadow_result')
        st = shadow.get('state') or {}
        self.assertTrue(S.num_eq((S.inquiry_fields(st, '23国开1') or {}).get('counter_volume_wan'), 3000), shadow)

    def test_POL_04_categories_are_independent(self) -> None:
        """POL-04 类别独立：residual_slots=assist、speech_act=off -> F-B 零调用，F-A 照常采用。"""
        resp, _base, fake = self._run(self.POS01, {'residual_slots': 'assist', 'speech_act': 'off', 'quote_residual': 'off'})
        self.assertEqual(fake.count('F-B'), 0)
        self.assertTrue(S.num_eq(self._field(resp, '23国开1', 'counter_volume_wan'), 3000))

    def test_POL_05_request_override_can_downgrade(self) -> None:
        """POL-05 请求 options.llm_policy 只能降级：服务 assist + 请求 shadow -> 不采用。"""
        resp, _base, _fake = self._run(self.POS01, ASSIST, llm_policy={'residual_slots': 'shadow'})
        self.assertIsNone(self._field(resp, '23国开1', 'counter_volume_wan'))
        self.assertEqual((resp.get('parser_trace') or {}).get('policy', {}).get('residual_slots'), 'shadow')

    def test_POL_06_request_override_cannot_upgrade(self) -> None:
        """POL-06 服务 shadow + 请求 assist -> 仍不采用（或 422 INVALID_POLICY_OVERRIDE）。"""
        err_cls = S.sym('MsgParserError')
        try:
            resp, _base, _fake = self._run(self.POS01, SHADOW, llm_policy={'residual_slots': 'assist'})
        except err_cls as exc:  # type: ignore[misc]
            self.assertEqual(getattr(exc, 'code', None), 'INVALID_POLICY_OVERRIDE')
            return
        self.assertIsNone(self._field(resp, '23国开1', 'counter_volume_wan'))
        self.assertNotEqual((resp.get('parser_trace') or {}).get('policy', {}).get('residual_slots'), 'assist')

    def test_POL_07_kill_switch(self) -> None:
        """POL-07 急停 LLM_POLICY_ALL=off：即使各类别 assist 也零调用。"""
        resp, base, fake = self._run(self.POS01, ASSIST, env={S.ENV_NAMES['policy_all']: 'off'})
        self.assertEqual(fake.count(), 0)
        self.assertEqual(S.canonical(resp['result']), S.canonical(base['result']))

    def test_POL_08_missing_flow_key_forces_category_off(self) -> None:
        """POL-08 缺某流程 Key：对应类别强制 off（不调用、不报错）。"""
        resp, base, fake = self._run(self.POS01, ASSIST, env={S.ENV_NAMES['key_F-A']: ''})
        self.assertEqual(fake.count('F-A'), 0)
        self.assertEqual(S.canonical(S.business_view(resp)), S.canonical(S.business_view(base)))

    def test_POL_09_env_defaults(self) -> None:
        """POL-09 默认档位：residual_slots/speech_act/quote_residual=shadow，vision/review=off。"""
        env = S.parser_env('off')
        for cat in S.CATEGORIES:
            env.pop(S.ENV_NAMES['policy_prefix'] + cat.upper(), None)
        pipe = S.sym('SpotPipeline')(S.sym('ParserConfig').from_env(env), executor=S.sym('FlowExecutor')(S.sym('ParserConfig').from_env(env), S.FakeLLM().clients()))
        resp = S.call_pipeline(pipe, S.make_message('pol9', '23国开1 ofr 2.01 2000', 'sent', conv='pol9'), {}, [])
        pol = (resp.get('parser_trace') or {}).get('policy') or {}
        self.assertEqual({c: pol.get(c) for c in S.CATEGORIES},
                         {'residual_slots': 'shadow', 'speech_act': 'shadow', 'quote_residual': 'shadow', 'vision': 'off', 'review': 'off'})

    def test_POL_10_policy_store_runtime_switch(self) -> None:
        """POL-10 PolicyStore：update 版本递增并留痕；demote 回 shadow；急停下拒绝升档。"""
        store_cls = S.sym('PolicyStore')
        store = store_cls(S.make_policy(SHADOW), persist_path=None)
        v0 = store.version
        store.update({'residual_slots': 'assist'}, actor='test', reason='shadow 评测报告 #1')
        self.assertEqual(store.snapshot().mode('residual_slots'), 'assist')
        self.assertEqual(store.version, v0 + 1)
        store.demote('residual_slots', reason='F-D 发现恶化')
        self.assertEqual(store.snapshot().mode('residual_slots'), 'shadow')
        self.assertGreaterEqual(len(store.history()), 2)
        killed = store_cls(S.make_policy(SHADOW), persist_path=None, kill_switch=True)
        with self.assertRaises(Exception):
            killed.update({'residual_slots': 'assist'}, actor='test')
        self.assertNotEqual(killed.snapshot().mode('residual_slots'), 'assist')

    def test_POL_11_invalid_mode_rejected(self) -> None:
        """POL-11 非法档位值 -> ContractError（422 INVALID_POLICY_OVERRIDE）。"""
        with self.assertRaises(S.sym('ContractError')) as cm:
            S.sym('parse_request')(S.build_request(S.make_message('p11', '95', 'received'), {}, [], llm_policy={'residual_slots': 'turbo'}))
        self.assertEqual(getattr(cm.exception, 'code', None), 'INVALID_POLICY_OVERRIDE')


class FastPathNoCallTests(_RulesBaseline, unittest.TestCase):
    """FP-*：规则确定或业务门闩的消息走快路径，assist 档位下也不调用任何流程。"""

    CASES = [
        ('FP-01', '对手纯格式化行情 S03', [], ('received', '@S03')),
        ('FP-02', '我方纯格式化行情 S06（25 只）', [], ('sent', '@S06')),
        ('FP-03', '正式成交单', [('sent', '24镇城03 bid 2.00 3000')], ('received', '【国利】 1.52Y+2Y 254939.SH 24镇城03  2.00行权  3000  12.03交易所 江苏银行 出给 中国')),
        ('FP-04', '撤回消息（R9）', [('sent', '23国开1 ofr 2.10 1000')], ('received', '[withdraw msg]23国开1 2.05 1000')),
        ('FP-05', '疑问句', [('sent', '23国开1 ofr 2.10 1000')], ('received', '2.05吗')),
        ('FP-06', '在位数字', [('sent', '23国开1 ofr 2.10 1000')], ('received', '111')),
        ('FP-07', '未知短码', [('sent', '23国开1 ofr 2.10 1000')], ('received', '02')),
        ('FP-08', '多券孤立尾数', [('sent', 'ofr\n23国开1 2.01 2000\n25光创Y1 2.15 3000')], ('received', '95')),
        ('FP-09', '明确口语报价', [('sent', '24科城Y3 bid')], ('received', '256787.SH 24科城Y3 2.1%行权  2k')),
        ('FP-10', '明确拍板', [('sent', '24科城Y3 bid'), ('received', '24科城Y3 2.1%行权 2k')], ('sent', '点吧')),
        ('FP-11', '口语撤单 ref（R9）', [('sent', '24徽商银行永续债01 bid 2.30')], ('sent', '满了 ref')),
    ]


def _make_fp(cid: str, title: str, setup: list, message: tuple):
    def _test(self: FastPathNoCallTests) -> None:
        conv = f'fp-{cid}'
        rules = S.run_turns(self.rules_pipe, setup + [message], conv=conv)
        prev = S.resp_state(rules.responses[-2]) if len(rules.responses) > 1 else {}
        history = [S.make_message(f'{conv}-{i}', t, d, conv=conv, idx=i) for i, (d, t) in enumerate(setup)]
        msg = S.make_message(f'{conv}-{len(setup)}', message[1], message[0], conv=conv, idx=len(setup))
        fake = S.chaos_fake()
        resp = S.call_pipeline(S.build_pipeline(ASSIST, fake=fake), msg, prev, history)
        self.assertEqual(fake.count(), 0, f'{cid}: 快路径消息不得调用模型，实际调用 {[c["flow"] for c in fake.calls]}')
        self.assertTrue((resp.get('parser_trace') or {}).get('fast_path'), f'{cid}: parser_trace.fast_path 应为 true')
        self.assertEqual(S.canonical(resp['result']), S.canonical(rules.responses[-1]['result']), f'{cid}: 快路径结果应与规则结果逐字节一致')
    _test.__doc__ = f'{cid} {title}'
    return _test


for _cid, _title, _setup, _msg in FastPathNoCallTests.CASES:
    setattr(FastPathNoCallTests, f'test_{_cid.replace("-", "_")}', _make_fp(_cid, _title, _setup, _msg))


class ReviewFlowTests(_RulesBaseline, unittest.TestCase):
    """REV-*：F-D 只读复核异步执行，结论只进 review_flags，永不改变结果。"""

    POS01 = PipelinePositiveAndPolicyTests.POS01
    FD_OUT = {'verdict': 'SUSPECT', 'flags': [{'code': 'VALUE_SUSPECT', 'field': 'counter_volume_wan', 'rule_value': None, 'suspected_value': 300,
                                               'evidence': '三千', 'reason': 'test', 'confidence': 0.9}]}

    def _pipe(self, fd_delay: float = 0.0, policy: dict | None = None, maxsize: int = 100):
        got: list = []

        def sink(review_ctx, flags, meta=None):
            got.append((review_ctx, [S.to_plain(f) for f in flags]))
            return True
        fake = S.FakeLLM([{'flow': 'F-A', 'output': self.POS01['fa_output']}, {'flow': 'F-D', 'output': self.FD_OUT, 'delay_s': fd_delay}])
        pipe = S.build_pipeline(policy or (ASSIST | {'review': 'assist'}), fake=fake, review_sink=sink, review_maxsize=maxsize)
        return pipe, fake, got

    def _send(self, pipe, **options):
        prev, history, msg, base = self.baseline_and_target(self.POS01)
        return S.call_pipeline(pipe, msg, prev, history, review='force', **options), base

    def test_REV_01_flags_never_change_result(self) -> None:
        """REV-01 复核标记不参与合并：结果与关闭复核时逐字节一致；review_pending=true；回调收到 F-D 标记。"""
        pipe, _fake, got = self._pipe()
        resp, _base = self._send(pipe)
        ref_pipe = S.build_pipeline(ASSIST, fake=S.FakeLLM([{'flow': 'F-A', 'output': self.POS01['fa_output']}]))
        prev, history, msg, _ = self.baseline_and_target(self.POS01)
        ref = S.call_pipeline(ref_pipe, msg, prev, history)
        self.assertEqual(S.canonical(resp['result']), S.canonical(ref['result']))
        self.assertTrue(resp.get('review_pending'))
        pipe._test_review_queue.drain_sync()
        flags = [f for _ctx, fl in got for f in fl]
        self.assertTrue(any(f.get('source') == 'F-D' for f in flags), got)

    def test_REV_02_review_is_async(self) -> None:
        """REV-02 F-D 耗时 1.5s 不阻塞 parse（< 1.0s 返回）。"""
        pipe, _fake, _got = self._pipe(fd_delay=1.5)
        t0 = time.perf_counter()
        self._send(pipe)
        self.assertLess(time.perf_counter() - t0, 1.0)

    def test_REV_03_flag_on_applied_patch_suffix(self) -> None:
        """REV-03 F-D 标记命中已采用的补丁时 code 带 ':LLM_PATCH' 后缀。"""
        pipe, _fake, got = self._pipe()
        self._send(pipe)
        pipe._test_review_queue.drain_sync()
        codes = [f.get('code') for _ctx, fl in got for f in fl]
        self.assertIn('VALUE_SUSPECT:LLM_PATCH', codes, codes)

    def test_REV_04_review_off_never_calls_fd(self) -> None:
        """REV-04 review=off：F-D 零调用，review_pending=false。"""
        pipe, fake, _got = self._pipe(policy=ASSIST)
        resp, _base = self._send(pipe)
        self.assertEqual(fake.count('F-D'), 0)
        self.assertFalse(resp.get('review_pending'))

    def test_REV_05_queue_full_is_not_an_error(self) -> None:
        """REV-05 复核队列满：submit 返回 False，parse 正常返回、不抛错。"""
        pipe, _fake, _got = self._pipe(fd_delay=0.5, maxsize=1)
        for _ in range(4):
            resp, _base = self._send(pipe)
            self.assertIn('result', resp)


if __name__ == '__main__':
    unittest.main()
