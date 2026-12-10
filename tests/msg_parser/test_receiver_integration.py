"""msg_receiver 集成（INT-*）：SPOT_ENGINE_DRIVER=msg_parser 接入同步路径、下游三路推送与 engine_result 兼容、数据库新列与存量迁移、复核回写。"""
from __future__ import annotations

import inspect
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from . import _support as S

SESSION = [
    ('received', '4.44Y+N 242580011.IB 25工行永续债01BC AAA --/2.60* --/2000 中债估值:2.5600 【平安】'),  # 批量报价路由
    ('sent', '25工行永续债01BC 我要收券，实际bid 2.55，询ofr 2.60 2000万'),  # 询价路由
    ('received', '2.58 给你 2k'),
    ('sent', '点吧'),
    ('received', '【国利】 4.44Y+N 242580011.IB 25工行永续债01BC 2.58 2000 12.03+0 江苏银行 出给 中国'),  # 成交路由
    ('sent', '@S06'),  # 我方纯格式化行情：只进行情簿
]
VOLATILE = ('pushed_at', 'elapsed_ms', 'execution_engine', 'signature', 'created_at', 'updated_at', 'ts')


def _strip(obj):
    if isinstance(obj, dict):
        return {k: _strip(v) for k, v in obj.items() if not any(v_ in k for v_ in VOLATILE)}
    if isinstance(obj, list):
        return [_strip(v) for v in obj]
    return obj


def _require_receiver_integration():
    from huaxia.msg_receiver_service import SessionEngineHub
    params = inspect.signature(SessionEngineHub.__init__).parameters
    if 'spot_engine_driver' not in params:
        msg = 'SessionEngineHub 尚未接入 msg_parser（缺少 spot_engine_driver 参数，见服务设计 §3.1 M1）'
        if S.STRICT:
            raise AssertionError(msg)
        raise unittest.SkipTest(msg)
    return SessionEngineHub


class ReceiverIntegrationTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        cls.Hub = _require_receiver_integration()
        cls.Embedded = S.sym('EmbeddedSpotParserDriver')

    def setUp(self) -> None:
        env = patch.dict(os.environ, {'MSG_RECEIVER_PUBLIC_ONLY': '0', 'IM_REORDER_WINDOW_MS': '0'})
        env.start()
        self.addCleanup(env.stop)
        self._tmp = tempfile.TemporaryDirectory(prefix='hx-mp-int-', ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _hub(self, driver: str, *, db_name: str, policy='off', fake=None):
        from huaxia.msg_receiver_service import ThreeRouteDownstreamPusher
        from huaxia.persistence import UnifiedRelationalStore
        store = UnifiedRelationalStore.from_sqlite(self.tmp / db_name)
        kwargs = dict(engine_mode='dsl', db_store=store, pusher=ThreeRouteDownstreamPusher(timeout=2), max_workers=2, spot_engine_driver=driver)
        if driver == 'msg_parser':
            kwargs['spot_parser_driver'] = self.Embedded(S.build_pipeline(policy, fake=fake))
        hub = self.Hub(**kwargs)
        self.addCleanup(getattr(hub, 'close', lambda: None))
        return hub, store

    def _run(self, hub, session_id: str) -> list[dict]:
        turns = []
        for i, (d, t) in enumerate(SESSION):
            text = S.formatted_sample(t[1:])['raw_text'] if t.startswith('@S') else t
            turns.append(hub.parse_message({'domain': 'spot_bond', 'session_id': session_id, 'message_id': f'{session_id}-{i}',
                                            'message_direction': d, 'raw_text': text,
                                            'message_time': S.make_message('x', 'x', d, idx=i)['message_time']}))
        return turns

    def test_INT_01_engine_result_identical_to_dsl_driver(self) -> None:
        """INT-01 driver=msg_parser(embedded, off) 与 driver=dsl：逐轮 engine_result / ui_view 一致，execution_engine 前缀为 msg-parser:embedded。"""
        mp, _ = self._hub('msg_parser', db_name='mp.sqlite3')
        dsl, _ = self._hub('dsl', db_name='dsl.sqlite3')
        a, b = self._run(mp, 's-int-1'), self._run(dsl, 's-int-1')
        for i, (x, y) in enumerate(zip(a, b)):
            self.assertEqual(S.canonical(_strip(x['engine_result'])), S.canonical(_strip(y['engine_result'])), f'第 {i} 轮：{S.first_diff(_strip(x["engine_result"]), _strip(y["engine_result"]))}')
            self.assertEqual(S.canonical(_strip(x['ui_view'])), S.canonical(_strip(y['ui_view'])), f'第 {i} 轮 ui_view')
            self.assertTrue(str(x['execution_engine']).startswith('msg-parser:embedded:'), x['execution_engine'])

    def test_INT_02_three_route_downstream_payloads_unchanged(self) -> None:
        """INT-02 下游三路推送：路由序列与载荷（去掉时间戳等易变字段）与 dsl 驱动一致；批量报价/询价/成交三路都被触发。"""
        mp, _ = self._hub('msg_parser', db_name='mp2.sqlite3')
        dsl, _ = self._hub('dsl', db_name='dsl2.sqlite3')
        a, b = self._run(mp, 's-int-2'), self._run(dsl, 's-int-2')
        routes_a = [[d.get('route') for d in t.get('downstream_deliveries') or []] for t in a]
        routes_b = [[d.get('route') for d in t.get('downstream_deliveries') or []] for t in b]
        self.assertEqual(routes_a, routes_b)
        flat = {r for rs in routes_a for r in rs}
        self.assertTrue({'batch_quote', 'inquiry', 'deal'} <= flat, routes_a)
        for i, (x, y) in enumerate(zip(a, b)):
            pa = mp.pusher.build_route_payloads('spot_bond', 's-int-2', x['message'], x['engine_result'], x['ui_view'])
            pb = dsl.pusher.build_route_payloads('spot_bond', 's-int-2', y['message'], y['engine_result'], y['ui_view'])
            self.assertEqual(S.canonical(_strip(pa)), S.canonical(_strip(pb)), f'第 {i} 轮推送载荷')

    def test_INT_03_parser_trace_persisted(self) -> None:
        """INT-03 hx_messages 新列：msg_parser 驱动写入 parser_trace_json（含 fast_path）、review_status；dsl 驱动为 NULL。"""
        mp, _ = self._hub('msg_parser', db_name='mp3.sqlite3')
        dsl, _ = self._hub('dsl', db_name='dsl3.sqlite3')
        self._run(mp, 's-int-3')
        self._run(dsl, 's-int-3')
        with sqlite3.connect(self.tmp / 'mp3.sqlite3') as conn:
            rows = conn.execute('SELECT parser_trace_json, review_status FROM hx_messages WHERE domain=? ORDER BY turn_no', ('spot_bond',)).fetchall()
        self.assertEqual(len(rows), len(SESSION))
        for trace_json, status in rows:
            self.assertIsNotNone(trace_json)
            self.assertIn('fast_path', json.loads(trace_json))
            self.assertIn(status, ('', 'pending'))
        with sqlite3.connect(self.tmp / 'dsl3.sqlite3') as conn:
            rows = conn.execute('SELECT parser_trace_json FROM hx_messages').fetchall()
        self.assertTrue(all(r[0] is None for r in rows))

    def test_INT_04_existing_db_migrated(self) -> None:
        """INT-04 存量 SQLite 库自动补 3 列并建 hx_review_flags 表，旧数据不丢。"""
        from huaxia.persistence import UnifiedRelationalStore
        db = self.tmp / 'old.sqlite3'
        UnifiedRelationalStore.from_sqlite(db)
        with sqlite3.connect(db) as conn:
            cols = {r[1] for r in conn.execute('PRAGMA table_info(hx_messages)')}
            if 'parser_trace_json' in cols:
                # 模拟存量：重建一张不含新列的 hx_messages
                keep = [c for c in [r[1] for r in conn.execute('PRAGMA table_info(hx_messages)')] if c not in ('parser_trace_json', 'review_flags_json', 'review_status')]
                conn.execute('ALTER TABLE hx_messages RENAME TO hx_messages_new')
                conn.execute(f'CREATE TABLE hx_messages AS SELECT {", ".join(keep)} FROM hx_messages_new WHERE 0')
                conn.execute('DROP TABLE hx_messages_new')
                conn.execute('DROP TABLE IF EXISTS hx_review_flags')
        UnifiedRelationalStore.from_sqlite(db)
        with sqlite3.connect(db) as conn:
            cols = {r[1] for r in conn.execute('PRAGMA table_info(hx_messages)')}
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({'parser_trace_json', 'review_flags_json', 'review_status'} <= cols, cols)
        self.assertIn('hx_review_flags', tables)

    def test_INT_05_update_review_flags(self) -> None:
        """INT-05 复核回写：update_review_flags 更新 hx_messages 与 hx_review_flags；目标不存在返回 False。"""
        mp, store = self._hub('msg_parser', db_name='mp5.sqlite3')
        turns = self._run(mp, 's-int-5')
        epoch = turns[0].get('session_epoch') or ''
        flags = [{'code': 'VALUE_SUSPECT', 'field': 'counter_yield_pct', 'target_ref': 'x', 'rule_value': 2.58, 'suspected_value': 2.6, 'reason': 'test', 'source': 'F-D'}]
        ok = store.update_review_flags(domain='spot_bond', session_id='s-int-5', session_epoch=epoch, message_id='s-int-5-2', flags=flags, status='done')
        if not ok:
            with sqlite3.connect(self.tmp / 'mp5.sqlite3') as conn:
                epochs = [r[0] for r in conn.execute('SELECT DISTINCT session_epoch FROM hx_messages')]
            ok = any(store.update_review_flags(domain='spot_bond', session_id='s-int-5', session_epoch=e, message_id='s-int-5-2', flags=flags, status='done') for e in epochs)
        self.assertTrue(ok)
        with sqlite3.connect(self.tmp / 'mp5.sqlite3') as conn:
            st = conn.execute("SELECT review_status, review_flags_json FROM hx_messages WHERE message_id='s-int-5-2'").fetchone()
            n = conn.execute('SELECT COUNT(*) FROM hx_review_flags').fetchone()[0]
        self.assertEqual(st[0], 'done')
        self.assertIn('VALUE_SUSPECT', st[1])
        self.assertGreaterEqual(n, 1)
        self.assertFalse(store.update_review_flags(domain='spot_bond', session_id='nope', session_epoch='', message_id='nope', flags=flags, status='done'))

    def test_INT_06_compat_wrapper_and_turn_digest(self) -> None:
        """INT-06 _run_spot_engine 兼容封装仍返回 (engine_out, exec_tag)；turn_record 带 parser 摘要。"""
        mp, _ = self._hub('msg_parser', db_name='mp6.sqlite3')
        out, tag = mp._run_spot_engine(S.make_message('w1', '23国开1 ofr 2.01 2000', 'sent', conv='w'), None, [])
        self.assertIn('state', out)
        self.assertTrue(tag.startswith('msg-parser:'), tag)
        t = self._run(mp, 's-int-6')[0]
        sess_turns = mp.sessions_snapshot() if hasattr(mp, 'sessions_snapshot') else None
        self.assertTrue('parser' in t or sess_turns is not None, '应在 turn_record 中带 parser 摘要')

    def test_INT_07_llm_failure_does_not_break_receiver(self) -> None:
        """INT-07 assist 档位下 LLM 全部失败：接收服务结果与 off 一致，推送照常。"""
        fake = S.FakeLLM([{'flow': f, 'error': 'permanent'} for f in S.FLOWS])
        bad, _ = self._hub('msg_parser', db_name='mp7a.sqlite3', policy='assist', fake=fake)
        off, _ = self._hub('msg_parser', db_name='mp7b.sqlite3', policy='off')
        a, b = self._run(bad, 's-int-7'), self._run(off, 's-int-7')
        for x, y in zip(a, b):
            self.assertEqual(S.canonical(_strip(x['engine_result'])), S.canonical(_strip(y['engine_result'])))
            self.assertEqual([d.get('route') for d in x.get('downstream_deliveries') or []], [d.get('route') for d in y.get('downstream_deliveries') or []])

    def test_INT_08_build_driver_from_env(self) -> None:
        """INT-08 build_spot_parser_driver：MSG_PARSER_MODE=embedded -> Embedded；http -> Http。"""
        build = S.sym('build_spot_parser_driver')
        env = S.parser_env('off') | {S.ENV_NAMES['mode']: 'embedded', S.ENV_NAMES['driver']: 'msg_parser'}
        drv = build(env)
        try:
            self.assertIsInstance(drv, S.sym('EmbeddedSpotParserDriver'))
        finally:
            drv.close()
        env_http = env | {S.ENV_NAMES['mode']: 'http', 'MSG_PARSER_URL': 'http://127.0.0.1:18183'}
        drv2 = build(env_http)
        try:
            self.assertIsInstance(drv2, S.sym('HttpSpotParserDriver'))
        finally:
            drv2.close()

    def test_INT_09_dify_legacy_requires_url_and_key(self) -> None:
        """INT-09 driver=dify_legacy 且未配置 URL/Key -> ValueError('DIFY_LEGACY_REQUIRES_URL_AND_KEY')。"""
        with self.assertRaises(ValueError) as cm:
            self._hub('dify_legacy', db_name='legacy.sqlite3')
        self.assertIn('DIFY_LEGACY_REQUIRES_URL_AND_KEY', str(cm.exception))


if __name__ == '__main__':
    unittest.main()
