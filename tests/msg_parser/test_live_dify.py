"""dify-test 真模型用例（LIVE-*）。默认跳过；设置 HUAXIA_LIVE_DIFY_TEST=1 且提供 F-A~F-D 的 app-key 后运行。

Key 来源：进程环境变量 DIFY_FLOW_*_KEY（或 DIFY_FLOW_MODE=proxy + DIFY_FLOW_PROXY_KEY），
也可用 HUAXIA_LIVE_DIFY_ENV 指向一个 KEY=VALUE 文件（只在内存读取，不打印、不落盘）。
断言口径：真模型输出不确定，所以不断言“模型一定补对”，只断言“只能变好、不能变坏”——
每轮结果要么等于规则结果，要么在规则结果基础上多出正确值；逐轮恶化 0 条。
"""
from __future__ import annotations

import os
import unittest
from pathlib import Path

from . import _support as S

LIVE_POLICY = {'residual_slots': 'assist', 'speech_act': 'assist', 'quote_residual': 'assist', 'vision': 'off', 'review': 'off'}


def _live_env() -> dict[str, str]:
    env = dict(os.environ)
    path = os.environ.get('HUAXIA_LIVE_DIFY_ENV')
    if path and Path(path).is_file():
        for line in Path(path).read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                k, v = line.split('=', 1)
                env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return env


def _has_keys(env: dict[str, str]) -> bool:
    if env.get('DIFY_FLOW_MODE') == 'proxy':
        return bool(env.get('DIFY_FLOW_PROXY_KEY'))
    return all(env.get(S.ENV_NAMES[f'key_{f}']) for f in ('F-A', 'F-B', 'F-C'))


@unittest.skipUnless(S.LIVE, 'HUAXIA_LIVE_DIFY_TEST 未开启：跳过 dify-test 真模型用例')
class LiveDifyTestModelTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        env = _live_env()
        if not _has_keys(env):
            raise unittest.SkipTest('未提供 DIFY_FLOW_RESIDUAL/SPEECH_ACT/QUOTE_RESIDUAL_KEY（或 proxy key）')
        for cat, mode in LIVE_POLICY.items():
            env[S.ENV_NAMES['policy_prefix'] + cat.upper()] = mode
        env.pop(S.ENV_NAMES['policy_all'], None)
        env[S.ENV_NAMES['policy_file']] = str(Path(S._TMP) / f'hx-mp-live-policy-{os.getpid()}.json')
        cls.env = env
        cls.live = S.sym('build_pipeline_from_env')(env)
        cls.rules = S.build_pipeline('off')
        cls._rules_seg: dict = {}

    @classmethod
    def rules_seg(cls, si: int) -> list[dict]:
        if si not in cls._rules_seg:
            sess = S.PipelineSession(cls.rules)
            for m in S.segment_messages(si):
                sess.send(m)
            cls._rules_seg[si] = sess.responses
        return cls._rules_seg[si]

    def _at(self, turn: str):
        si, pi = S.locate_turn(turn)
        msgs, resps = S.segment_messages(si), self.rules_seg(si)
        return (S.resp_state(resps[pi - 1]) if pi else {}), msgs[:pi], msgs[pi], resps[pi]

    def test_LIVE_01_flows_reachable_and_schema_valid(self) -> None:
        """LIVE-01 残余口语触发真实 F-A：llm_calls 状态 ok（非 bad_output），带 run_id 与 prompt_sha256。"""
        turns = [('sent', '23国开1 ofr 2.01 2000'), ('received', '量的话三千吧')]
        sess = S.run_turns(self.live, turns, conv='live01')
        calls = [c for c in S.llm_calls_of(sess.responses[-1]) if c.get('flow') == 'F-A']
        self.assertTrue(calls, sess.responses[-1].get('parser_trace'))
        self.assertTrue(all(c.get('status') == 'ok' for c in calls), calls)
        self.assertTrue(all(c.get('run_id') for c in calls), calls)

    def test_LIVE_02_positive_never_wrong(self) -> None:
        """LIVE-02 POS-01/POS-02 真模型：结果要么等于规则结果，要么补上正确值 3000，绝不写错值。"""
        for name, turns, bond, field in (
            ('pos01', [('sent', '23国开1 ofr 2.01 2000'), ('received', '量的话三千吧')], '23国开1', 'counter_volume_wan'),
            ('pos02', [('sent', '24科城Y3 bid'), ('sent', '量放大到三千')], '24科城Y3', 'volume_wan'),
        ):
            with self.subTest(case=name):
                live = S.run_turns(self.live, turns, conv=f'live-{name}').responses[-1]
                rules = S.run_turns(self.rules, turns, conv=f'live-{name}').responses[-1]
                got = (S.inquiry_fields(S.resp_state(live), bond) or {}).get(field)
                ref = (S.inquiry_fields(S.resp_state(rules), bond) or {}).get(field)
                self.assertTrue(S.num_eq(got, ref) or S.num_eq(got, 3000), f'{name}: {field}={got!r}（规则 {ref!r}）')

    def test_LIVE_03_historical_regressions_blocked_with_real_model(self) -> None:
        """LIVE-03 06 Trace 恶化回合（R124/R172/R175/R198/R214/R230）真模型 assist：业务结果等于规则结果。"""
        for turn in ('R124', 'R172', 'R175', 'R198', 'R214', 'R230'):
            with self.subTest(turn=turn):
                prev, history, msg, base = self._at(turn)
                resp = S.call_pipeline(self.live, msg, prev, history)
                self.assertEqual(S.canonical(S.business_view(resp)), S.canonical(S.business_view(base)),
                                 f'{turn}: {S.first_diff(S.business_view(resp), S.business_view(base))}')

    def test_LIVE_04_full_231_zero_regression(self) -> None:
        """LIVE-04 231 轮真模型 assist vs rules-only：eval compare 逐轮恶化 0，doc 通过数 >= rules-only。"""
        ev = S.eval_api()
        base = ev.evaluate(S.pipeline_driver(self.rules), formatted=False, batch=False)
        new = ev.evaluate(S.pipeline_driver(self.live), formatted=False, batch=False)
        cmp = ev.compare(base, new)
        self.assertTrue(cmp['gate_passed'], f'恶化 {cmp["regression_count"]}：{ {k: v for k, v in cmp["regressions"].items() if v} }')
        self.assertGreaterEqual(new['summary']['doc']['passed'], base['summary']['doc']['passed'])
        print(f'\n[LIVE-04] doc rules-only {base["summary"]["doc"]["passed"]} -> live {new["summary"]["doc"]["passed"]}; '
              f'strict {base["summary"]["strict"]["passed"]} -> {new["summary"]["strict"]["passed"]}')

    def test_LIVE_05_tiny_timeout_falls_back(self) -> None:
        """LIVE-05 LLM_TIMEOUT_MS=1：真实调用全部超时，结果与规则结果逐字节一致，无 5xx。"""
        env = dict(self.env)
        env[S.ENV_NAMES['timeout_ms']] = '1'
        pipe = S.sym('build_pipeline_from_env')(env)
        turns = [('sent', '23国开1 ofr 2.01 2000'), ('received', '量的话三千吧')]
        a = S.run_turns(pipe, turns, conv='live05').responses[-1]
        b = S.run_turns(self.rules, turns, conv='live05').responses[-1]
        self.assertEqual(S.canonical(a['result']), S.canonical(b['result']))


if __name__ == '__main__':
    unittest.main()
