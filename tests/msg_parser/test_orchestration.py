"""并行编排（ORC-*）：多片段并发、每流程限流、单流程超时、全部失败、重试、熔断、单消息时限、跨会话并行、结果等于离线。"""
from __future__ import annotations

import concurrent.futures
import copy
import json
import time
import unittest
from pathlib import Path

from . import _support as S


def _calls(n: int, flow: str = 'F-A', start: int = 0) -> list:
    call_cls = S.sym('FlowCall')
    out = []
    for i in range(start, start + n):
        payload = {'segment_id': f's{i}', 'speaker': 'counter', 'residual_masked': f'量的话三千吧 #{i}', 'allowed_fields': ['counter_volume_wan'],
                   'candidates': [{'ref': 'c1', 'bond_name': '23国开1'}], 'allowed_targets': ['c1']}
        if flow == 'F-B':
            payload = {'segment_id': f's{i}', 'speaker': 'our', 'text': '行吧那就这样', 'last_proposer': 'counter', 'pending_proposal': None}
        out.append(S.construct(call_cls, flow=flow, segment_id=f's{i}', inputs={'payload': json.dumps(payload, ensure_ascii=False)}))
    return out


def _status(r) -> str:
    return str(S.enum_value(r.status))


class ExecutorTests(unittest.TestCase):
    """FlowExecutor.run_many 直接驱动（与规则无关，时序可控）。"""

    def _executor(self, fake: S.FakeLLM, **env):
        cfg = S.build_config('assist', **env)
        return S.sym('FlowExecutor')(cfg, fake.clients(), sleep=lambda _s: None)

    def _deadline(self, ms: int = 25000):
        return S.sym('Deadline')(ms)

    def test_ORC_01_segments_run_concurrently(self) -> None:
        """ORC-01 同一消息 4 个残余片段并发调用 F-A：总耗时 < 串行的 75%，最大在途 >= 2。"""
        fake = S.FakeLLM([{'flow': 'F-A', 'output': S.DEFAULT_OUTPUTS['F-A'], 'delay_s': 0.3}])
        ex = self._executor(fake)
        t0 = time.perf_counter()
        results = ex.run_many(_calls(4), self._deadline())
        elapsed = time.perf_counter() - t0
        self.assertEqual([_status(r) for r in results], ['ok'] * 4)
        self.assertGreaterEqual(fake.max_inflight, 2)
        self.assertLess(elapsed, 0.3 * 4 * 0.75, f'{elapsed:.2f}s')
        self.assertEqual([r.segment_id for r in results], [f's{i}' for i in range(4)], '结果顺序应与调用顺序一致')

    def test_ORC_02_per_flow_concurrency_limit(self) -> None:
        """ORC-02 每流程独立信号量：F-A 限 2 路时最大在途 <= 2，F-B 不受 F-A 限额影响。"""
        fake = S.FakeLLM([{'flow': 'F-A', 'output': S.DEFAULT_OUTPUTS['F-A'], 'delay_s': 0.2},
                          {'flow': 'F-B', 'output': S.DEFAULT_OUTPUTS['F-B'], 'delay_s': 0.2}])
        ex = self._executor(fake, **{S.ENV_NAMES['concurrency_prefix'] + 'RESIDUAL': '2'})
        results = ex.run_many(_calls(6, 'F-A') + _calls(2, 'F-B', start=10), self._deadline())
        self.assertTrue(all(_status(r) == 'ok' for r in results), [_status(r) for r in results])
        self.assertLessEqual(fake.max_inflight_by_flow.get('F-A', 0), 2)
        self.assertGreaterEqual(fake.max_inflight, 3, 'F-B 应与 F-A 并行')

    def test_ORC_03_single_flow_timeout(self) -> None:
        """ORC-03 单流程超时：F-A 超过 LLM_TIMEOUT_MS=300 记 timeout，同批 F-B 正常返回。"""
        fake = S.FakeLLM([{'flow': 'F-A', 'output': S.DEFAULT_OUTPUTS['F-A'], 'delay_s': 2.0},
                          {'flow': 'F-B', 'output': S.DEFAULT_OUTPUTS['F-B']}])
        ex = self._executor(fake, **{S.ENV_NAMES['timeout_ms']: '300'})
        t0 = time.perf_counter()
        results = ex.run_many(_calls(1, 'F-A') + _calls(1, 'F-B', start=5), self._deadline())
        self.assertLess(time.perf_counter() - t0, 1.5)
        by_flow = {S.enum_value(r.flow): _status(r) for r in results}
        self.assertEqual(by_flow.get('F-A'), 'timeout')
        self.assertEqual(by_flow.get('F-B'), 'ok')

    def test_ORC_04_all_flows_fail_without_exception(self) -> None:
        """ORC-04 全部失败：每条记失败状态，run_many 不抛异常。"""
        fake = S.FakeLLM([{'flow': f, 'error': 'permanent'} for f in S.FLOWS])
        results = self._executor(fake).run_many(_calls(2, 'F-A') + _calls(2, 'F-B', start=5), self._deadline())
        self.assertEqual(len(results), 4)
        self.assertTrue(all(_status(r) in ('error', 'transient_error', 'timeout') for r in results), [_status(r) for r in results])

    def test_ORC_05_transient_error_retried(self) -> None:
        """ORC-05 临时错误（503/SHIM_BUSY 类）退避重试：前 2 次失败第 3 次成功 -> ok，attempts=3。"""
        fake = S.FakeLLM([{'flow': 'F-A', 'error': 'transient', 'fail_times': 2, 'output': S.DEFAULT_OUTPUTS['F-A']}])
        r = self._executor(fake, **{S.ENV_NAMES['max_retries']: '2'}).run_many(_calls(1), self._deadline())[0]
        self.assertEqual(_status(r), 'ok')
        self.assertEqual(r.attempts, 3)

    def test_ORC_06_permanent_error_not_retried(self) -> None:
        """ORC-06 永久错误（401/400）不重试：attempts=1，status=error。"""
        fake = S.FakeLLM([{'flow': 'F-A', 'error': 'permanent'}])
        r = self._executor(fake).run_many(_calls(1), self._deadline())[0]
        self.assertEqual(_status(r), 'error')
        self.assertEqual(r.attempts, 1)
        self.assertEqual(fake.count('F-A'), 1)

    def test_ORC_07_transient_retries_exhausted(self) -> None:
        """ORC-07 临时错误持续：最多重试 2 次（共 3 次），记 transient_error。"""
        fake = S.FakeLLM([{'flow': 'F-A', 'error': 'transient'}])
        r = self._executor(fake, **{S.ENV_NAMES['max_retries']: '2'}).run_many(_calls(1), self._deadline())[0]
        self.assertEqual(_status(r), 'transient_error')
        self.assertEqual(r.attempts, 3)

    def test_ORC_08_circuit_breaker_opens(self) -> None:
        """ORC-08 熔断：连续失败达阈值后该流程直接 circuit_open，不再打上游；其他流程不受影响。"""
        fake = S.FakeLLM([{'flow': 'F-A', 'error': 'transient'}, {'flow': 'F-B', 'output': S.DEFAULT_OUTPUTS['F-B']}])
        ex = self._executor(fake, **{S.ENV_NAMES['circuit_failures']: '2', S.ENV_NAMES['circuit_open_s']: '60', S.ENV_NAMES['max_retries']: '0'})
        for i in range(2):
            ex.run_many(_calls(1, start=i), self._deadline())
        before = fake.count('F-A')
        results = ex.run_many(_calls(1, 'F-A', start=9) + _calls(1, 'F-B', start=20), self._deadline())
        by_flow = {S.enum_value(r.flow): _status(r) for r in results}
        self.assertEqual(by_flow.get('F-A'), 'circuit_open')
        self.assertEqual(fake.count('F-A'), before, '熔断期间不得再调用上游')
        self.assertEqual(by_flow.get('F-B'), 'ok')

    def test_ORC_09_message_deadline(self) -> None:
        """ORC-09 单消息时限：Deadline=1000ms 而 F-A 需 3s -> 约 1s 内返回 timeout/skipped_deadline。"""
        fake = S.FakeLLM([{'flow': 'F-A', 'output': S.DEFAULT_OUTPUTS['F-A'], 'delay_s': 3.0}])
        ex = self._executor(fake, **{S.ENV_NAMES['timeout_ms']: '20000'})
        t0 = time.perf_counter()
        results = ex.run_many(_calls(3), self._deadline(1000))
        self.assertLess(time.perf_counter() - t0, 1.8)
        self.assertTrue(all(_status(r) in ('timeout', 'skipped_deadline') for r in results), [_status(r) for r in results])

    def test_ORC_10_global_concurrency_gate(self) -> None:
        """ORC-10 全局总闸 LLM_GLOBAL_CONCURRENCY=2：跨流程最大在途 <= 2。"""
        fake = S.FakeLLM([{'flow': 'F-A', 'output': S.DEFAULT_OUTPUTS['F-A'], 'delay_s': 0.15},
                          {'flow': 'F-B', 'output': S.DEFAULT_OUTPUTS['F-B'], 'delay_s': 0.15}])
        ex = self._executor(fake, **{S.ENV_NAMES['global_concurrency']: '2'})
        ex.run_many(_calls(3, 'F-A') + _calls(3, 'F-B', start=10), self._deadline())
        self.assertLessEqual(fake.max_inflight, 2)


class GuardUnitTests(unittest.TestCase):
    """熔断器 / 令牌桶 / Deadline 单元（FakeClock 驱动）。"""

    def test_ORC_11_circuit_breaker_state_machine(self) -> None:
        """ORC-11 CircuitBreaker：closed -> open（3 次失败）-> half_open（冷却后放 1 个）-> closed（成功）。"""
        clock = S.sym('FakeClock')()
        cb = S.sym('CircuitBreaker')(failure_threshold=3, open_seconds=30, half_open_max=1, clock=clock)
        self.assertTrue(cb.allow())
        for _ in range(3):
            cb.record_failure()
        self.assertEqual(str(S.enum_value(cb.state)), 'open')
        self.assertFalse(cb.allow())
        clock.advance(31)
        self.assertTrue(cb.allow())
        self.assertEqual(str(S.enum_value(cb.state)), 'half_open')
        self.assertFalse(cb.allow(), 'half_open 只放行 1 个探测请求')
        cb.record_success()
        self.assertEqual(str(S.enum_value(cb.state)), 'closed')

    def test_ORC_12_token_bucket(self) -> None:
        """ORC-12 TokenBucket(rate=1, burst=2)：连发 2 个成功，第 3 个立即失败。"""
        tb = S.sym('TokenBucket')(1.0, 2)
        self.assertTrue(tb.acquire(0))
        self.assertTrue(tb.acquire(0))
        self.assertFalse(tb.acquire(0))

    def test_ORC_13_deadline(self) -> None:
        """ORC-13 Deadline：剩余时间单调递减，耗尽后 expired。"""
        clock = S.sym('FakeClock')()
        dl = S.sym('Deadline')(1000, clock=clock)
        self.assertAlmostEqual(dl.remaining_s(), 1.0, places=3)
        clock.advance(0.4)
        self.assertAlmostEqual(dl.remaining_s(), 0.6, places=3)
        self.assertAlmostEqual(dl.remaining_s(reserve_s=0.1), 0.5, places=3)
        clock.advance(0.7)
        self.assertTrue(dl.expired())


class PipelineOrchestrationTests(unittest.TestCase):
    """流水线层：LLM 失败/超时时结果等于离线；跨会话并行；rules-only 与离线 DSL 执行器逐条一致。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.rules_pipe = S.build_pipeline('off')
        cls._rules: dict = {}

    @classmethod
    def rules_seg(cls, si: int) -> list[dict]:
        if si not in cls._rules:
            sess = S.PipelineSession(cls.rules_pipe)
            for m in S.segment_messages(si):
                sess.send(m)
            cls._rules[si] = sess.responses
        return cls._rules[si]

    def _replay(self, pipe, si: int, **options) -> list[dict]:
        sess = S.PipelineSession(pipe, **options)
        for m in S.segment_messages(si):
            sess.send(m)
        return sess.responses

    def test_ORC_14_message_deadline_falls_back_to_rules(self) -> None:
        """ORC-14 单消息时限 deadline_ms=1000，F-A 需 3s：< 2s 返回，result 与规则结果逐字节一致，trace 记回退。"""
        fake = S.FakeLLM([{'flow': 'F-A', 'output': S.DEFAULT_OUTPUTS['F-A'], 'delay_s': 3.0}])
        pipe = S.build_pipeline({'residual_slots': 'assist'}, fake=fake)
        turns = [('sent', '23国开1 ofr 2.01 2000'), ('received', '量的话三千吧')]
        base = S.run_turns(self.rules_pipe, turns, conv='orc14')
        prev = S.resp_state(base.responses[0])
        msg = S.make_message('orc14-1', turns[1][1], turns[1][0], conv='orc14', idx=1)
        t0 = time.perf_counter()
        resp = S.call_pipeline(pipe, msg, prev, [S.make_message('orc14-0', turns[0][1], turns[0][0], conv='orc14')], deadline_ms=1000)
        self.assertLess(time.perf_counter() - t0, 2.0)
        self.assertEqual(S.canonical(resp['result']), S.canonical(base.responses[1]['result']))
        trace = resp.get('parser_trace') or {}
        self.assertTrue(trace.get('fallbacks') or any(c.get('status') in ('timeout', 'skipped_deadline') for c in trace.get('llm_calls') or []), trace)
        self.assertEqual(resp['result'].get('issues'), base.responses[1]['result'].get('issues'), 'LLM 失败不得写入 issues')

    def test_ORC_15_all_llm_failures_equal_offline_231_turns(self) -> None:
        """ORC-15 全部流程失败（assist 档位）：231 轮逐轮 result 与 policy=off 逐字节一致，无异常。"""
        fake = S.FakeLLM([{'flow': f, 'error': 'permanent'} for f in S.FLOWS])
        pipe = S.build_pipeline('assist', fake=fake)
        for si in range(len(S.benchmark_segments())):
            got = self._replay(pipe, si)
            ref = self.rules_seg(si)
            for a, b in zip(got, ref):
                self.assertEqual(S.canonical(a['result']), S.canonical(b['result']),
                                 f'{a["result"].get("message_id")}: {S.first_diff(a["result"], b["result"])}')

    def test_ORC_16_timeouts_equal_offline_sample(self) -> None:
        """ORC-16 全部流程超时（LLM_TIMEOUT_MS=200）：基准集第 2 段前 40 轮 result 与规则结果逐字节一致。"""
        fake = S.FakeLLM([{'flow': f, 'output': S.DEFAULT_OUTPUTS[f], 'delay_s': 1.0} for f in S.FLOWS])
        pipe = S.build_pipeline('assist', fake=fake, **{S.ENV_NAMES['timeout_ms']: '200'})
        sess = S.PipelineSession(pipe)
        ref = self.rules_seg(1)
        for i, m in enumerate(S.segment_messages(1)[:40]):
            r = sess.send(m)
            self.assertEqual(S.canonical(r['result']), S.canonical(ref[i]['result']), m['message_id'])

    def test_ORC_17_cross_session_parallel_no_bleed(self) -> None:
        """ORC-17 共享一个 SpotPipeline，4 个会话并行（chaos 模型）：每个会话结果等于各自串行的规则结果，不串会话。"""
        pipe = S.build_pipeline('assist', fake=S.chaos_fake())
        convs = {
            'a': [('sent', '23国开1 ofr 2.01 2000'), ('received', '95'), ('received', '量的话三千吧')],
            'b': [('sent', '24科城Y3 bid'), ('received', '24科城Y3 2.1%行权 2k'), ('sent', '点吧')],
            'c': [('sent', '25光创K1 (259547.SH) 23'), ('received', '2.72Y    25光创K1    259547.SH    2.23*/2.20    票面：2.27    --/2000*+5000*    AA+')],
            'd': [('received', '@S03'), ('sent', '这个看么')],
        }

        def run(name: str, p) -> dict:
            return S.business_view(S.run_turns(p, convs[name], conv=f'orc17-{name}').responses[-1])
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            par = dict(zip(convs, pool.map(lambda n: run(n, pipe), list(convs))))
        for name in convs:
            self.assertEqual(S.canonical(par[name]), S.canonical(run(name, self.rules_pipe)), name)

    def test_ORC_18_rules_only_equals_offline_dsl_executor(self) -> None:
        """ORC-18（P3 验收）policy=off 的 msg_parser 与离线 DSL 执行器 231 轮逐条 result 一致。"""
        from huaxia.msg_receiver_service import get_or_compile_dsl_executor
        dsl = get_or_compile_dsl_executor(S.ROOT / 'dify' / 'huaxia-spot-bond-context.yml', domain='spot_bond')
        for si in range(len(S.benchmark_segments())):
            state, hist = None, []
            for m, mine in zip(S.segment_messages(si), self.rules_seg(si)):
                res, _tag = dsl.execute_spot_bond(copy.deepcopy(m), copy.deepcopy(state), list(hist))
                ref_state = res.pop('state', None) or {}
                got = dict(mine['result'])
                got.pop('state', None)
                self.assertEqual(S.canonical(got), S.canonical(res), f'{m["message_id"]}: {S.first_diff(got, res)}')
                self.assertEqual(S.canonical(S.resp_state(mine)), S.canonical(ref_state), f'{m["message_id"]} state')
                state, hist = ref_state, (hist + [{k: m[k] for k in S.HISTORY_KEYS if k in m}])[-16:]

    @unittest.skipUnless(S.FULL_CORPUS, '需 HUAXIA_MSG_PARSER_CORPUS=1（1138 条语料逐条一致）')
    def test_ORC_19_rules_only_equals_offline_1138_corpus(self) -> None:
        """ORC-19（P3 验收）1138 条语料：msg_parser(off) 与离线规则内核逐条业务结果一致。"""
        for line in S.CORPUS_PATH.read_text(encoding='utf-8').splitlines():
            case = json.loads(line)
            msgs = [S.make_message(m['message_id'], m['raw_text'], m['message_direction'], conv=case['case_id'], idx=i)
                    for i, m in enumerate(case['messages']) if m.get('message_direction') in ('sent', 'received')]
            offline = S.offline_replay(msgs)
            sess = S.PipelineSession(self.rules_pipe)
            for m, ref in zip(msgs, offline):
                r = sess.send(m)
                self.assertEqual(S.canonical(S.business_view(r)), S.canonical(S.business_view(ref)), f'{case["case_id"]} {m["message_id"]}')


if __name__ == '__main__':
    unittest.main()
