"""接口契约（API-*）：/v1/parse/spot 字段与错误码、鉴权、策略管理路由、embedded 与 http 一致、无状态、HTTP 驱动回退。"""
from __future__ import annotations

import concurrent.futures
import json
import re
import threading
import unittest
import urllib.error
import urllib.request

from . import _support as S

API = S.load_json('api_contract_cases.json')
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

SEQUENCE = [
    ('sent', '23国开1 ofr 2.01 2000'),
    ('received', '95'),
    ('received', '量的话三千吧'),
    ('received', '@S03'),
    ('sent', '24科城Y3 bid'),
    ('received', '24科城Y3 2.1%行权 2k'),
    ('sent', '点吧'),
    ('received', '【国利】 1.52Y+2Y 256787.SH 24科城Y3  2.10行权  2000  12.03交易所 江苏银行 出给 中国'),
]


class _Server:
    def __init__(self, pipeline):
        handler = S.sym('make_parser_handler')(pipeline, api_key=S.TEST_API_KEY, admin_key=S.TEST_ADMIN_KEY)
        self.srv = S.sym('MsgParserHTTPServer')(('127.0.0.1', 0), handler)
        host, port = self.srv.server_address[:2]
        self.url = f'http://{host}:{port}'
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()

    def request(self, method: str, path: str, *, body: bytes | None = None, headers: dict | None = None) -> tuple[int, dict, dict]:
        req = urllib.request.Request(self.url + path, data=body, method=method, headers=headers or {})
        try:
            with _OPENER.open(req, timeout=30) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw.decode('utf-8')) if raw.strip().startswith(b'{') else {'_text': raw.decode('utf-8', 'replace')}), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                return exc.code, json.loads(raw.decode('utf-8')), dict(exc.headers)
            except ValueError:
                return exc.code, {'_text': raw.decode('utf-8', 'replace')}, dict(exc.headers)

    def post_json(self, path: str, payload: dict, *, key: str | None = S.TEST_API_KEY) -> tuple[int, dict, dict]:
        headers = {'Content-Type': 'application/json; charset=utf-8'}
        if key:
            headers['Authorization'] = f'Bearer {key}'
        return self.request('POST', path, body=json.dumps(payload, ensure_ascii=False).encode('utf-8'), headers=headers)


class ApiContractTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        cls.pipe = S.build_pipeline('off')
        cls.server = _Server(cls.pipe)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.close()

    def _valid_payload(self, **extra) -> dict:
        return {'message': dict(API['valid_message']), 'state': {}, 'history': [], **extra}

    def test_API_01_success_response_shape(self) -> None:
        """API-01 200：响应键、schema_version、result 与现有 engine_result 同构、parser_trace 字段齐全。"""
        code, body, _h = self.server.post_json('/v1/parse/spot', self._valid_payload(request_id='req-api-01'))
        self.assertEqual(code, 200, body)
        self.assertEqual([k for k in API['response_required_keys'] if k not in body], [])
        self.assertEqual(body['request_id'], 'req-api-01')
        self.assertEqual(body['schema_version'], S.sym('SCHEMA_VERSION'))
        self.assertEqual(body['result'].get('schema_version'), 'spot-bond-context-1.0')
        for k in ('message_analysis', 'current_results', 'quote_results', 'deal_results', 'issues', 'processing_status'):
            self.assertIn(k, body['result'])
        trace = body['parser_trace']
        self.assertEqual([k for k in API['parser_trace_required_keys'] if k not in trace], [])
        self.assertRegex(body['execution_engine'], API['execution_engine_pattern'])
        self.assertIn(':http:', body['execution_engine'])

    def test_API_02_error_codes(self) -> None:
        """API-02 错误码表：401/400/415/422/501，错误体 {error:{code,message,...}}。"""
        for case in API['error_cases']:
            with self.subTest(case=case['id'], title=case['title']):
                headers = {k: v.replace('$API_KEY', S.TEST_API_KEY) for k, v in case['headers'].items()}
                headers.setdefault('Content-Type', 'application/json; charset=utf-8')
                if 'body_raw' in case:
                    body = case['body_raw'].encode('utf-8')
                else:
                    payload = json.loads(json.dumps(case['body_json']).replace('"$VALID"', json.dumps(API['valid_message'])))
                    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
                code, resp, _h = self.server.request('POST', case.get('path', '/v1/parse/spot'), body=body, headers=headers)
                self.assertEqual(code, case['status'], resp)
                err = resp.get('error') or {}
                self.assertEqual([k for k in API['error_body_keys'] if k not in err], [], resp)
                self.assertEqual(err.get('code'), case['code'], resp)

    def test_API_03_health_and_ready(self) -> None:
        """API-03 /healthz 与 /readyz 返回 200。"""
        for path in ('/healthz', '/readyz'):
            code, _body, _h = self.server.request('GET', path)
            self.assertEqual(code, 200, path)

    def test_API_04_policy_admin_routes(self) -> None:
        """API-04 GET/PUT /v1/policy 需管理密钥；业务密钥 401；PUT 后版本递增。"""
        code, _b, _h = self.server.request('GET', '/v1/policy', headers={'Authorization': f'Bearer {S.TEST_API_KEY}'})
        self.assertEqual(code, 401)
        code, body, _h = self.server.request('GET', '/v1/policy', headers={'Authorization': f'Bearer {S.TEST_ADMIN_KEY}'})
        self.assertEqual(code, 200, body)
        v0 = body.get('version')
        put = json.dumps({'llm_policy': {'residual_slots': 'shadow'}, 'actor': 'test', 'reason': 'API-04'}).encode('utf-8')
        code, body2, _h = self.server.request('PUT', '/v1/policy', body=put, headers={'Authorization': f'Bearer {S.TEST_ADMIN_KEY}', 'Content-Type': 'application/json'})
        self.assertEqual(code, 200, body2)
        if v0 is not None:
            self.assertGreater(body2.get('version'), v0)
        reset = json.dumps({'llm_policy': {'residual_slots': 'off'}, 'actor': 'test', 'reason': 'reset'}).encode('utf-8')
        self.server.request('PUT', '/v1/policy', body=reset, headers={'Authorization': f'Bearer {S.TEST_ADMIN_KEY}', 'Content-Type': 'application/json'})

    def test_API_05_stateless_idempotent(self) -> None:
        """API-05 无状态：同一请求发两次结果完全一致；服务端不持有会话状态。"""
        p = self._valid_payload()
        _c1, b1, _ = self.server.post_json('/v1/parse/spot', p)
        _c2, b2, _ = self.server.post_json('/v1/parse/spot', p)
        self.assertEqual(S.canonical(b1['result']), S.canonical(b2['result']))
        self.assertEqual(S.canonical(b1['state']), S.canonical(b2['state']))
        p2 = {'message': S.make_message('api-5b', '95', 'received', conv='api-conv'), 'state': {}, 'history': []}
        _c3, b3, _ = self.server.post_json('/v1/parse/spot', p2)
        self.assertEqual(b3['state'].get('inquiries') or [], [], '不带 state 时不得读到上一请求的会话')

    def test_API_06_payload_too_large(self) -> None:
        """API-06 请求体超过 MSG_PARSER_MAX_BODY_BYTES -> 413 PAYLOAD_TOO_LARGE。"""
        pipe = S.build_pipeline('off', **{S.ENV_NAMES['max_body_bytes']: '2048'})
        srv = _Server(pipe)
        try:
            p = self._valid_payload()
            p['message']['raw_text'] = '23国开1 ofr 2.01 2000 ' * 400
            code, body, _h = srv.post_json('/v1/parse/spot', p)
            self.assertEqual(code, 413, body)
            self.assertEqual((body.get('error') or {}).get('code'), 'PAYLOAD_TOO_LARGE')
        finally:
            srv.close()

    def test_API_07_llm_failure_never_5xx(self) -> None:
        """API-07 LLM 全部失败（assist）：仍 200，result 与 off 一致，fallbacks 有记录。"""
        fake = S.FakeLLM([{'flow': f, 'error': 'permanent'} for f in S.FLOWS])
        srv = _Server(S.build_pipeline('assist', fake=fake))
        try:
            st = S.call_pipeline(self.pipe, S.make_message('api-7a', '23国开1 ofr 2.01 2000', 'sent', conv='api7'), {}, [])['state']
            msg = S.make_message('api-7b', '量的话三千吧', 'received', conv='api7', idx=1)
            code, body, _h = srv.post_json('/v1/parse/spot', {'message': msg, 'state': st, 'history': []})
            self.assertEqual(code, 200, body)
            ref = S.call_pipeline(self.pipe, msg, st, [])
            self.assertEqual(S.canonical(body['result']), S.canonical(ref['result']))
        finally:
            srv.close()

    def test_API_08_busy_returns_429(self) -> None:
        """API-08 在途请求超过 MSG_PARSER_MAX_INFLIGHT -> 429 PARSER_BUSY + Retry-After。"""
        fake = S.FakeLLM([{'flow': 'F-A', 'output': S.DEFAULT_OUTPUTS['F-A'], 'delay_s': 1.5}])
        pipe = S.build_pipeline({'residual_slots': 'assist'}, fake=fake, **{S.ENV_NAMES['max_inflight']: '1'})
        srv = _Server(pipe)
        try:
            st = S.call_pipeline(self.pipe, S.make_message('api-8a', '23国开1 ofr 2.01 2000', 'sent', conv='api8'), {}, [])['state']
            payload = {'message': S.make_message('api-8b', '量的话三千吧', 'received', conv='api8', idx=1), 'state': st, 'history': []}
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                outs = list(pool.map(lambda _i: srv.post_json('/v1/parse/spot', payload), range(3)))
            codes = sorted(o[0] for o in outs)
            self.assertIn(200, codes)
            self.assertIn(429, codes, codes)
            busy = next(o for o in outs if o[0] == 429)
            self.assertEqual((busy[1].get('error') or {}).get('code'), 'PARSER_BUSY')
            self.assertTrue(any(k.lower() == 'retry-after' for k in busy[2]), busy[2])
        finally:
            srv.close()


class EmbeddedHttpEquivalenceTests(unittest.TestCase):
    """API-09 … API-11：两种模式行为完全一致；HTTP 不可用时按配置回退。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.pipe = S.build_pipeline('assist', fake=S.chaos_fake())
        cls.server = _Server(cls.pipe)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.close()

    def _drive(self, driver) -> list:
        runs, state, hist = [], {}, []
        for i, (d, t) in enumerate(SEQUENCE):
            m = S.make_message(f'eq-{i}', t, d, conv='eq-conv', idx=i)
            run = driver.parse(m, state, S.to_history(hist))
            runs.append(run)
            state = (run.engine_out or {}).get('state') or {}
            hist.append(m)
        return runs

    def test_API_09_embedded_equals_http(self) -> None:
        """API-09 同一消息序列：EmbeddedSpotParserDriver 与 HttpSpotParserDriver 的 engine_out 逐条一致，exec_tag 仅模式段不同。"""
        emb = S.sym('EmbeddedSpotParserDriver')(self.pipe)
        http = S.sym('HttpSpotParserDriver')(self.server.url, S.TEST_API_KEY, deadline_ms=25000)
        try:
            a, b = self._drive(emb), self._drive(http)
        finally:
            http.close()
        for i, (x, y) in enumerate(zip(a, b)):
            self.assertEqual(S.canonical(x.engine_out), S.canonical(y.engine_out), f'第 {i} 条：{S.first_diff(x.engine_out, y.engine_out)}')
            self.assertEqual(re.sub(r':(embedded|http):', ':X:', x.exec_tag), re.sub(r':(embedded|http):', ':X:', y.exec_tag))
            self.assertIn(':embedded:', x.exec_tag)
            self.assertIn(':http:', y.exec_tag)

    def test_API_10_http_down_falls_back_to_rules(self) -> None:
        """API-10 msg_parser 服务不可达，fallback=rules：接收服务进程内只跑规则，exec_tag=embedded-fallback，结果等于规则结果。"""
        local = S.build_pipeline('off')
        drv = S.sym('HttpSpotParserDriver')('http://127.0.0.1:9', S.TEST_API_KEY, deadline_ms=2000, grace_ms=500, fallback='rules', local_pipeline=local)
        try:
            run = drv.parse(S.make_message('fb-1', '23国开1 ofr 2.01 2000', 'sent', conv='fb'), {}, [])
        finally:
            drv.close()
        self.assertIn('embedded-fallback', run.exec_tag)
        ref = S.call_pipeline(local, S.make_message('fb-1', '23国开1 ofr 2.01 2000', 'sent', conv='fb'), {}, [])
        out = dict(run.engine_out)
        out.pop('state', None)
        ref_res = dict(ref['result'])
        ref_res.pop('state', None)
        self.assertEqual(S.canonical(out), S.canonical(ref_res))

    def test_API_11_http_down_error_mode_raises(self) -> None:
        """API-11 fallback=error：抛 MsgParserUnavailable（接收服务按原有重试策略处理）。"""
        unavailable = S.module_or_skip('huaxia.msg_parser.errors').__dict__.get('MsgParserUnavailable')
        if unavailable is None:
            self.skipTest('MsgParserUnavailable 未实现')
        drv = S.sym('HttpSpotParserDriver')('http://127.0.0.1:9', S.TEST_API_KEY, deadline_ms=2000, grace_ms=500, fallback='error')
        try:
            with self.assertRaises(unavailable):
                drv.parse(S.make_message('fb-2', '95', 'received', conv='fb2'), {}, [])
        finally:
            drv.close()


if __name__ == '__main__':
    unittest.main()
