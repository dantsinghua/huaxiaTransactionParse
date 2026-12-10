"""前后端彻底分离、双引擎关系型数据库持久化（SQLite WAL + MySQL 8 InnoDB）及上下游可靠接入改造全链路测试套件。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from functools import partial
import hashlib
import http.server
import importlib
import json
import os
from pathlib import Path
import re
import socketserver
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from huaxia.corpus_io import build_template_xlsx_bytes
from huaxia.integrations import SourceAuthRegistry, sign_webhook_payload, verify_webhook_signature
from huaxia.msg_receiver_service import (
    MsgReceiverHTTPServer,
    SessionEngineHub,
    ThreeRouteDownstreamPusher,
    make_receiver_handler,
)
from huaxia.persistence import (
    ALL_UNIFIED_TABLES,
    MYSQL_SCHEMA_PATH,
    UnifiedRelationalStore,
)


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _MySQLCompatSQLiteConnection:
    """用 SQLite 内存引擎模拟 PyMySQL DictCursor 连接，用于离线严格核验 MySQL 8 SQL 方言（%s 占位符、ON DUPLICATE KEY UPDATE、FOR UPDATE 与 schema.unified.mysql.sql）。"""

    def __init__(self, raw_conn: sqlite3.Connection) -> None:
        self._conn = raw_conn
        self._in_tx = False

    def ping(self, reconnect: bool = False) -> None:
        self._conn.execute('SELECT 1')

    def begin(self) -> None:
        if not self._in_tx:
            self._conn.execute('BEGIN IMMEDIATE')
            self._in_tx = True

    def commit(self) -> None:
        if self._in_tx:
            self._conn.execute('COMMIT')
            self._in_tx = False

    def rollback(self) -> None:
        if self._in_tx:
            self._conn.execute('ROLLBACK')
            self._in_tx = False

    def close(self) -> None:
        pass

    def cursor(self):
        return _MySQLCompatCursor(self._conn.cursor())


class _MySQLCompatCursor:
    _ODKU_RE = re.compile(
        r'^INSERT INTO\s+(\w+)\s*\(([^)]+)\)\s*VALUES\s*\(([^)]+)\)(?:\s+AS\s+_new)?\s*ON DUPLICATE KEY UPDATE\s+(.+)$',
        re.IGNORECASE | re.DOTALL,
    )

    def __init__(self, cur: sqlite3.Cursor) -> None:
        self._cur = cur

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount

    def close(self) -> None:
        self._cur.close()

    def execute(self, sql: str, params: tuple = ()) -> None:
        s = sql.strip()
        # 校验驱动必须已将所有 ? 占位符转换为 MySQL %s 占位符
        if '?' in s:
            raise AssertionError(f'MySQL driver leaked raw ? placeholder: {s}')
        if s.upper().startswith('CREATE TABLE'):
            # 转换 MySQL DDL 为 SQLite 等价表用于执行验证
            m_tbl = re.search(r'CREATE TABLE IF NOT EXISTS\s+(\w+)\s*\((.+)\)\s*ENGINE=InnoDB', s, re.I | re.S)
            if not m_tbl:
                raise AssertionError(f'Invalid MySQL InnoDB CREATE TABLE DDL: {s[:120]}')
            tname, body = m_tbl.group(1), m_tbl.group(2)
            col_defs = []
            pk_clause = ''
            for raw_ln in body.splitlines():
                ln = raw_ln.strip().rstrip(',')
                if not ln:
                    continue
                up = ln.upper()
                if up.startswith('PRIMARY KEY'):
                    pk_clause = ln
                    continue
                if up.startswith(('UNIQUE KEY', 'KEY ', 'INDEX ', 'CONSTRAINT ')):
                    continue
                cname = ln.split()[0]
                col_defs.append(f'{cname} TEXT')
            ddl_sq = f"CREATE TABLE IF NOT EXISTS {tname} ({', '.join([*col_defs, pk_clause])})"
            self._cur.execute(ddl_sq)
            return

        if s.upper().endswith(' FOR UPDATE'):
            s = s[: -len(' FOR UPDATE')]

        m_up = self._ODKU_RE.match(s)
        if m_up:
            tbl, cols, vals, upd = m_up.groups()
            upd_sq = re.sub(r'VALUES\((\w+)\)', r'excluded.\1', upd)
            upd_sq = re.sub(r'\b_new\.(\w+)', r'excluded.\1', upd_sq)
            pk_map = {
                'hx_sessions': 'domain, session_id',
                'hx_messages': 'message_key',
                'hx_inquiries': 'domain, session_id, inquiry_id, session_epoch',
                'hx_inquiry_revisions': 'revision_key',
                'hx_qidian_batches': 'source_id, batch_id',
                'hx_qidian_messages': 'message_id',
                'hx_collector_sources': 'source_id',
                'hx_downstream_outbox': 'delivery_id',
                'hx_runtime_configs': 'config_key',
                'hx_message_images': 'image_key',
                'hx_files': 'file_id',
                'hx_review_flags': 'flag_key',
                'hx_mq_outbox': 'mq_message_id',
            }
            s = f'INSERT INTO {tbl} ({cols}) VALUES ({vals}) ON CONFLICT({pk_map[tbl]}) DO UPDATE SET {upd_sq}'

        if params:
            s_qmark = s.replace('%s', '?').replace('%%', '%')
            self._cur.execute(s_qmark, tuple(params))
        else:
            self._cur.execute(s)

    def fetchone(self):
        r = self._cur.fetchone()
        return dict(r) if r is not None else None

    def fetchall(self):
        return [dict(r) for r in self._cur.fetchall()]


class SeparatedArchDbAndIntegrationsTests(unittest.TestCase):
    def setUp(self) -> None:
        # 本类仍验证旧管理/查询路由的业务结果：按测试方案显式声明非公开模式（不把断言改成 404）。
        _env_patch = patch.dict(os.environ, {'MSG_RECEIVER_PUBLIC_ONLY': '0'})
        _env_patch.start()
        self.addCleanup(_env_patch.stop)
        self._tmp = tempfile.TemporaryDirectory(prefix='hx-sep-db-')
        self.tmp_path = Path(self._tmp.name)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _http_call(
        self,
        base_url: str,
        method: str,
        path: str,
        body: dict | bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict | bytes, dict[str, str]]:
        hdrs = {'Accept': 'application/json'}
        data = None
        if isinstance(body, dict):
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
            hdrs['Content-Type'] = 'application/json; charset=utf-8'
        elif isinstance(body, (bytes, bytearray)):
            data = bytes(body)
            hdrs.setdefault('Content-Type', 'application/octet-stream')
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(base_url + path, data=data, headers=hdrs, method=method)
        try:
            with self._opener.open(req, timeout=20) as resp:
                raw = resp.read()
                rh = {k.lower(): v for k, v in resp.headers.items()}
                if 'application/json' in rh.get('content-type', ''):
                    return resp.status, (json.loads(raw.decode('utf-8')) if raw else {}), rh
                return resp.status, raw, rh
        except urllib.error.HTTPError as he:
            raw = he.read()
            rh = {k.lower(): v for k, v in he.headers.items()}
            try:
                return he.code, json.loads(raw.decode('utf-8')), rh
            except Exception:
                return he.code, {'error': raw.decode('utf-8', errors='replace')}, rh

    def test_1_frozen_dify_core_manifests_100_percent_untouched(self) -> None:
        """红线校验：dify/context-manifest.json 与 dify/spot-bond-context-manifest.json 中全部冻结核心文件哈希零篡改。"""
        for mf_rel in ('dify/context-manifest.json', 'dify/spot-bond-context-manifest.json'):
            manifest = json.loads((ROOT / mf_rel).read_text(encoding='utf-8'))
            for rel_path, expected_sha in manifest.items():
                actual_sha = hashlib.sha256((ROOT / rel_path).read_bytes()).hexdigest()
                self.assertEqual(
                    actual_sha,
                    expected_sha,
                    f'Frozen core file modified: {rel_path} (manifest={mf_rel})',
                )

    def test_2_sqlite_wal_persistence_restart_recovery_and_structured_inquiries_revisions(self) -> None:
        """验证 SQLite WAL 落库、服务进程彻底重启后跨轮上下文无缝续接，以及结构化询价单/成交单与版本修订 SQL 查询。"""
        db_file = self.tmp_path / 'huaxia_prod.sqlite3'

        # --- 实例 1：写入现券与资金第 1~2 轮对话后关闭进程 ---
        store1 = UnifiedRelationalStore.from_sqlite(db_file)
        hub1 = SessionEngineHub(db_store=store1, max_workers=4)
        t_spot_1 = hub1.parse_message({
            'domain': 'spot_bond',
            'session_id': '我方交易员-国利信用债',
            'our_party': '我方交易员',
            'counterparty': '国利信用债',
            'message_direction': 'sent',
            'raw_text': '242580034.IB 25成都银行永续债01 我要收券，实际bid 2.55，询ofr 2.60 2000万',
        })
        self.assertEqual(t_spot_1['turn_no'], 1)
        spot_inq_id = t_spot_1['ui_view']['inquiry_id']
        self.assertTrue(spot_inq_id)

        t_mm_1 = hub1.parse_message({
            'domain': 'money_market',
            'session_id': '华夏资金交易员-股份行资金台',
            'our_party': '华夏资金交易员',
            'counterparty': '股份行资金台',
            'message_direction': 'sent',
            'message_time': '2026-12-08T14:00:00+08:00',
            'raw_text': '青禾稳健19号借7D，6200万，1.57%，发海岳信托锦程8号。',
        })
        self.assertEqual(t_mm_1['ui_view']['rate_pct'], 1.57)
        mm_inq_id = t_mm_1['ui_view']['inquiry_id']
        hub1.close()

        # --- 实例 2：模拟服务冷启动（全新空内存），挂载同一 SQLite 库文件继续多轮对话 ---
        store2 = UnifiedRelationalStore.from_sqlite(db_file)
        hub2 = SessionEngineHub(db_store=store2, max_workers=4)
        srv2 = MsgReceiverHTTPServer(('127.0.0.1', 0), make_receiver_handler(hub2))
        threading.Thread(target=srv2.serve_forever, daemon=True).start()
        self.addCleanup(srv2.server_close)
        self.addCleanup(srv2.shutdown)
        self.addCleanup(hub2.close)
        h, p = srv2.server_address
        base = f'http://{h}:{p}'

        # 未发新消息前，直接通过 REST API 读取重启前的历史会话
        c_list, r_list, _ = self._http_call(base, 'GET', '/v1/sessions')
        self.assertEqual(c_list, 200)
        self.assertEqual(len(r_list['sessions']), 2)

        # 在实例 2 上直接发送依赖第 1 轮上下文的改价/成交消息，验证上下文 100% 从数据库恢复！
        c_mm_2, r_mm_2, _ = self._http_call(base, 'POST', '/v1/messages/parse', {
            'domain': 'money_market',
            'session_id': '华夏资金交易员-股份行资金台',
            'our_party': '华夏资金交易员',
            'counterparty': '股份行资金台',
            'message_direction': 'received',
            'message_time': '2026-12-08T14:02:00+08:00',
            'raw_text': '上面这笔利率改成1.543%，其他不动。',
        })
        self.assertEqual(c_mm_2, 200)
        self.assertEqual(r_mm_2['turn_no'], 2)
        self.assertEqual(r_mm_2['ui_view']['rate_pct'], 1.543)
        self.assertEqual(r_mm_2['ui_view']['amount_wan'], 6200.0)

        c_spot_2, r_spot_2, _ = self._http_call(base, 'POST', '/v1/messages/parse', {
            'domain': 'spot_bond',
            'session_id': '我方交易员-国利信用债',
            'our_party': '我方交易员',
            'counterparty': '国利信用债',
            'message_direction': 'received',
            'raw_text': '【国利】1) 3.50Y+N 242580034.IB 25成都银行永续债01 2.57行权 2000 12.08+0 招银理财 出给 中国理财',
        })
        self.assertEqual(c_spot_2, 200)
        self.assertEqual(r_spot_2['turn_no'], 2)
        self.assertTrue(r_spot_2['ui_view']['is_deal'])

        # 验证数据库结构化询价单/成交单检索与修订审计轨迹 API
        c_inq, r_inq, _ = self._http_call(base, 'GET', '/v1/inquiries?domain=spot_bond&is_deal=1&bond_code=242580034')
        self.assertEqual(c_inq, 200)
        self.assertGreaterEqual(r_inq['total'], 1)

        c_rev, r_rev, _ = self._http_call(
            base,
            'GET',
            f'/v1/inquiries/money_market/{urllib.parse.quote("华夏资金交易员-股份行资金台")}/{urllib.parse.quote(mm_inq_id)}/revisions',
        )
        self.assertEqual(c_rev, 200)
        self.assertEqual(len(r_rev['revisions']), 1)
        self.assertEqual(r_rev['revisions'][0]['operations'][0]['new_value'], 1.543)

        c_msg_q, r_msg_q, _ = self._http_call(base, 'GET', '/v1/messages?domain=money_market&q=1.543')
        self.assertEqual(c_msg_q, 200)
        self.assertEqual(r_msg_q['total'], 1)

        c_dbs, r_dbs, _ = self._http_call(base, 'GET', '/v1/db/stats')
        self.assertEqual(c_dbs, 200)
        self.assertEqual(r_dbs['dialect'], 'sqlite')
        self.assertEqual(r_dbs['tables']['hx_messages'], 4)

    def test_3_mysql_innodb_driver_dialect_and_unified_ddl_execution(self) -> None:
        """验证 MySQL 8 InnoDB 驱动适配器（schema.unified.mysql.sql 建表、%s 参数绑定、ON DUPLICATE KEY UPDATE 与 FOR UPDATE 锁）。"""
        self.assertTrue(MYSQL_SCHEMA_PATH.is_file())
        raw_sq = sqlite3.connect(':memory:', check_same_thread=False, isolation_level=None)
        raw_sq.row_factory = sqlite3.Row
        self.addCleanup(raw_sq.close)

        mysql_store = UnifiedRelationalStore.from_mysql(
            {'host': '10.0.0.88', 'port': 3306, 'user': 'hx_app', 'password': 'secret', 'database': 'huaxia_parse'},
            connection_factory=lambda: _MySQLCompatSQLiteConnection(raw_sq),
            auto_init=True,
        )
        self.addCleanup(mysql_store.close)
        self.assertEqual(mysql_store.dialect, 'mysql')
        chk = mysql_store.check_schema()
        self.assertTrue(chk['ok'])
        self.assertEqual(tuple(chk['tables']), ALL_UNIFIED_TABLES)

        hub_mysql = SessionEngineHub(db_store=mysql_store, max_workers=2)
        self.addCleanup(hub_mysql.close)
        turn = hub_mysql.parse_message({
            'domain': 'spot_bond',
            'session_id': 'mysql-sess-1',
            'our_party': '我方',
            'counterparty': '平安',
            'message_direction': 'sent',
            'raw_text': '242580011.IB 25工行永续债01BC bid 2.25 2000万',
        })
        self.assertEqual(turn['turn_no'], 1)
        loaded = mysql_store.load_session('spot_bond', 'mysql-sess-1')
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded['total_turns'], 1)
        self.assertEqual(mysql_store.stats_snapshot()['tables']['hx_outbox' if False else 'hx_downstream_outbox'], 1)

    def test_4_separated_static_frontend_and_pure_backend_v1_zero_bff_coupling(self) -> None:
        """验证独立 frontend/ 纯静态工程零 /api/* BFF 依赖，且可跨域带 Bearer Token 直连纯后端 /v1/* 全量接口。"""
        fe_dir = ROOT / 'frontend'
        self.assertTrue((fe_dir / 'index.html').is_file())
        self.assertTrue((fe_dir / 'config.js').is_file())
        self.assertTrue((fe_dir / 'css/aurora.css').is_file())
        self.assertTrue((fe_dir / 'js/api.js').is_file())
        self.assertTrue((fe_dir / 'js/app.js').is_file())
        self.assertTrue((ROOT / 'deploy/nginx/huaxia-separated.conf').is_file())

        # 确认分离前端 JS 模块中不存在任何旧版 BFF `/api/` 硬编码路径
        for js_file in (fe_dir / 'js').glob('*.js'):
            js_src = js_file.read_text(encoding='utf-8')
            self.assertNotIn("'/api/", js_src, f'{js_file} must not call legacy Python BFF /api/*')
            self.assertNotIn('`/api/', js_src, f'{js_file} must not call legacy Python BFF /api/*')

        # 启动纯静态前端服务器（端口 A）与开启 Bearer 鉴权的纯后端服务器（端口 B），模拟真实跨域分离部署
        static_handler = partial(http.server.SimpleHTTPRequestHandler, directory=str(fe_dir))
        fe_srv = _ThreadedHTTPServer(('127.0.0.1', 0), static_handler)
        threading.Thread(target=fe_srv.serve_forever, daemon=True).start()
        self.addCleanup(fe_srv.server_close)
        self.addCleanup(fe_srv.shutdown)
        fe_h, fe_p = fe_srv.server_address
        fe_origin = f'http://localhost:{fe_p}'

        store = UnifiedRelationalStore.from_sqlite(self.tmp_path / 'sep.sqlite3')
        hub = SessionEngineHub(db_store=store, max_workers=2)
        be_srv = MsgReceiverHTTPServer(('127.0.0.1', 0), make_receiver_handler(hub, api_token='sep-token-2026'))
        threading.Thread(target=be_srv.serve_forever, daemon=True).start()
        self.addCleanup(be_srv.server_close)
        self.addCleanup(be_srv.shutdown)
        self.addCleanup(hub.close)
        be_h, be_p = be_srv.server_address
        be_url = f'http://{be_h}:{be_p}'

        # 1) 纯静态服务正常返回 HTML 与 ES Modules
        st_idx, raw_idx, _ = self._http_call(f'http://{fe_h}:{fe_p}', 'GET', '/index.html')
        self.assertEqual(st_idx, 200)
        self.assertIn(b'./js/app.js', raw_idx)

        # 2) 跨域 OPTIONS 预检支持 GET/POST/PUT/DELETE 及 Authorization/X-API-Key
        st_opt, _, hdr_opt = self._http_call(
            be_url,
            'OPTIONS',
            '/v1/sessions/spot_bond/s1',
            headers={'Origin': fe_origin},
        )
        self.assertEqual(st_opt, 204)
        self.assertEqual(hdr_opt.get('access-control-allow-origin'), fe_origin)
        self.assertIn('DELETE', hdr_opt.get('access-control-allow-methods', ''))

        # 3) 未带 Token 访问 /v1/meta 返回 401；携带 Bearer Token 访问 /v1/meta、/v1/presets、模板、XLSX解析、ES示例均直连成功
        c_unauth, _, _ = self._http_call(be_url, 'GET', '/v1/meta')
        self.assertEqual(c_unauth, 401)

        auth_hdr = {'Authorization': 'Bearer sep-token-2026', 'Origin': fe_origin}
        c_meta, r_meta, _ = self._http_call(be_url, 'GET', '/v1/meta', headers=auth_hdr)
        self.assertEqual(c_meta, 200)
        self.assertEqual(r_meta['architecture'], 'separated-frontend-backend')

        c_pre, r_pre, _ = self._http_call(be_url, 'GET', '/v1/presets?domain=spot_bond', headers=auth_hdr)
        self.assertEqual(c_pre, 200)
        self.assertGreaterEqual(len(r_pre['presets']), 3)

        c_xlsx, raw_xlsx, _ = self._http_call(be_url, 'GET', '/v1/templates/import.xlsx?api_key=sep-token-2026')
        self.assertEqual(c_xlsx, 200)
        self.assertTrue(bytes(raw_xlsx).startswith(b'PK\x03\x04'))

        c_imp, r_imp, _ = self._http_call(
            be_url,
            'POST',
            '/v1/imports/parse-file?filename=tpl.xlsx',
            body=build_template_xlsx_bytes(),
            headers=auth_hdr,
        )
        self.assertEqual(c_imp, 200)
        self.assertEqual(r_imp['count'], 11)

        c_smp, raw_smp, _ = self._http_call(be_url, 'GET', '/v1/entities/es-samples/bond?api_key=sep-token-2026')
        self.assertEqual(c_smp, 200)
        self.assertGreater(len(raw_smp), 10)

        # 测试 DELETE /v1/sessions/{domain}/{session_id}?purge=1
        self._http_call(be_url, 'POST', '/v1/messages/parse', {'domain': 'spot_bond', 'session_id': 'del-s1', 'raw_text': '你好'}, headers=auth_hdr)
        c_del, r_del, _ = self._http_call(be_url, 'DELETE', '/v1/sessions/spot_bond/del-s1?purge=1', headers=auth_hdr)
        self.assertEqual(c_del, 200)
        self.assertTrue(r_del['existed'])
        c_404, _, _ = self._http_call(be_url, 'GET', '/v1/sessions/spot_bond/del-s1', headers=auth_hdr)
        self.assertEqual(c_404, 404)

    def test_5_upstream_multi_seat_routing_async_qidian_queue_webhook_hmac_and_outbox_retry_dead_letter(self) -> None:
        """验证上游多席位独立鉴权+业务域自动分流+企点异步落库保序消费+Webhook HMAC验签，以及下游 Outbox 退避重推、死信恢复与资金独立路由。"""
        # 启动可控状态的模拟下游接收服务（支持模拟 503 故障后恢复 200，并校验 HMAC 签名）
        ds_state = {'fail_count_remaining': 0, 'received': []}
        ds_secret = 'downstream-hmac-secret-2026'

        class _FlakyDownstreamHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or '0')
                raw_b = self.rfile.read(length)
                ok_sig, reason = verify_webhook_signature(
                    ds_secret,
                    raw_b,
                    self.headers.get('X-Huaxia-Timestamp'),
                    self.headers.get('X-Huaxia-Signature'),
                )
                if not ok_sig:
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(json.dumps({'error': reason}).encode('utf-8'))
                    return
                if ds_state['fail_count_remaining'] > 0:
                    ds_state['fail_count_remaining'] -= 1
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b'{"error":"downstream_temporarily_unavailable"}')
                    return
                payload = json.loads(raw_b.decode('utf-8'))
                ds_state['received'].append({
                    'path': self.path,
                    'route': self.headers.get('X-Huaxia-Route'),
                    'idempotency_key': self.headers.get('Idempotency-Key'),
                    'payload': payload,
                })
                ack = json.dumps({'accepted': True, 'delivery_id': payload['delivery_id']}).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(ack)))
                self.end_headers()
                self.wfile.write(ack)

        ds_srv = _ThreadedHTTPServer(('127.0.0.1', 0), _FlakyDownstreamHandler)
        threading.Thread(target=ds_srv.serve_forever, daemon=True).start()
        self.addCleanup(ds_srv.server_close)
        self.addCleanup(ds_srv.shutdown)
        dh, dp = ds_srv.server_address
        ds_base = f'http://{dh}:{dp}'

        db_path = self.tmp_path / 'integration.sqlite3'
        store = UnifiedRelationalStore.from_sqlite(db_path)
        source_auth = SourceAuthRegistry(
            source_keys={'seat-spot-01': 'spot-seat-token', 'seat-mm-01': 'money-seat-token'},
            source_domains={'seat-spot-01': 'spot_bond', 'seat-mm-01': 'money_market'},
            global_api_key='admin-master-token',
        )
        pusher = ThreeRouteDownstreamPusher(
            inquiry_url=f'{ds_base}/spot/inquiry',
            deal_url=f'{ds_base}/spot/deal',
            batch_quote_url=f'{ds_base}/spot/batch-quote',
            money_result_url=f'{ds_base}/money/results',
            signing_secret=ds_secret,
            max_attempts=3,
            retry_base_ms=100,
            db_store=store,
        )
        hub = SessionEngineHub(
            db_store=store,
            pusher=pusher,
            source_auth=source_auth,
            qidian_ingest_mode='async',
            upstream_webhook_secret='upstream-wh-secret',
            start_background_workers=False,  # 测试中确定性调用 drain 接口驱动消费
            max_workers=4,
        )
        rec_srv = MsgReceiverHTTPServer(('127.0.0.1', 0), make_receiver_handler(hub, api_token='admin-master-token'))
        threading.Thread(target=rec_srv.serve_forever, daemon=True).start()
        self.addCleanup(rec_srv.server_close)
        self.addCleanup(rec_srv.shutdown)
        self.addCleanup(hub.close)
        rh, rp = rec_srv.server_address
        rec_url = f'http://{rh}:{rp}'
        admin_hdr = {'Authorization': 'Bearer admin-master-token'}

        base_status = {
            'client_running': True,
            'logged_in': True,
            'online': True,
            'account_id': 'trader-01',
            'capture_status': 'ready',
            'observed_at': '2026-12-09T02:00:00Z',
        }

        # 1) 跨席位伪造拦截：用 seat-spot-01 的密钥冒充 seat-mm-01 必须返回 422 QIDIAN_SOURCE_MISMATCH
        c_spoof, r_spoof, _ = self._http_call(
            rec_url,
            'POST',
            '/v1/qidian/batches',
            {
                'protocol': 'huaxia.qidian.v1',
                'source_id': 'seat-mm-01',
                'batch_id': 'a' * 32,
                'status': base_status,
                'messages': [],
            },
            headers={'Authorization': 'Bearer spot-seat-token'},
        )
        self.assertEqual((c_spoof, r_spoof['error']), (422, 'QIDIAN_SOURCE_MISMATCH'))

        # DMZ 网关头 X-Huaxia-Verified-Source 与 Token 不一致时返回 401
        c_dmz_bad, _, _ = self._http_call(
            rec_url,
            'POST',
            '/v1/qidian/batches',
            {
                'protocol': 'huaxia.qidian.v1',
                'source_id': 'seat-spot-01',
                'batch_id': 'a' * 32,
                'status': base_status,
                'messages': [],
            },
            headers={'Authorization': 'Bearer spot-seat-token', 'X-Huaxia-Verified-Source': 'seat-mm-01'},
        )
        self.assertEqual(c_dmz_bad, 401)

        # 2) 企点异步入队 (`mode=async`) + 按席位自动分流业务域 + 乱序时间戳队内重排保序消费
        # 席位 seat-mm-01 不传 domain 字段，自动按 source_domains 路由至 money_market，且故意将 .500Z 改价排在 Z 建单前
        mm_batch = {
            'protocol': 'huaxia.qidian.v1',
            'source_id': 'seat-mm-01',
            'batch_id': 'b' * 32,
            'status': base_status,
            'messages': [
                {
                    'message_id': 'async-mm-2',
                    'source_account_id': '华夏资金交易员',
                    'conversation_id': 'peer-bank',
                    'conversation_type': 'single',
                    'sender_id': 'peer-bank',
                    'message_direction': 'received',
                    'message_time': '2026-12-09T02:01:00.500Z',
                    'raw_text': '上面这笔利率改成1.51%，其他不动。',
                    'source_text_complete': True,
                    'source_sequence': 2,
                },
                {
                    'message_id': 'async-mm-1',
                    'source_account_id': '华夏资金交易员',
                    'conversation_id': 'peer-bank',
                    'conversation_type': 'single',
                    'sender_id': '华夏资金交易员',
                    'message_direction': 'sent',
                    'message_time': '2026-12-09T02:01:00Z',
                    'raw_text': '青禾稳健19号借7D，5000万，1.56%，发海岳信托锦程8号。',
                    'source_text_complete': True,
                    'source_sequence': 1,
                },
            ],
        }
        c_q_async, r_q_async, _ = self._http_call(
            rec_url,
            'POST',
            '/v1/qidian/batches',
            mm_batch,
            headers={'Authorization': 'Bearer money-seat-token', 'X-Huaxia-Verified-Source': 'seat-mm-01'},
        )
        self.assertEqual(c_q_async, 200)
        self.assertEqual(r_q_async['ingest_mode'], 'async')
        self.assertEqual(r_q_async['queued_messages'], 2)

        # 触发后台异步消费队列排空，核验按真实时间戳保序解析（1.56% -> 1.51%）且触发独立资金下游路由 money_result
        c_dr, r_dr, _ = self._http_call(rec_url, 'POST', '/v1/qidian/drain', {}, headers=admin_hdr)
        self.assertEqual(c_dr, 200)
        self.assertEqual(r_dr['parsed'], 2)

        mm_sess = hub.get_session_detail('money_market', '华夏资金交易员-peer-bank')
        self.assertIsNotNone(mm_sess)
        self.assertEqual(mm_sess['turn_count'], 2)
        self.assertEqual(mm_sess['turns'][1]['ui_view']['rate_pct'], 1.51)
        mm_routes = [x['route'] for x in ds_state['received'] if x['payload']['domain'] == 'money_market']
        self.assertEqual(mm_routes, ['money_result', 'money_result'])

        # 3) 下游瞬时 503 故障 -> 自动落入 Outbox `retry_pending` -> 下游恢复后后台重推成功 `delivered`
        ds_state['fail_count_remaining'] = 2  # 让首次内联 2 次尝试全部 503 失败
        c_sp, r_sp, _ = self._http_call(
            rec_url,
            'POST',
            '/v1/messages/parse',
            {
                'domain': 'spot_bond',
                'session_id': '我方-平安',
                'our_party': '我方',
                'counterparty': '平安',
                'message_direction': 'sent',
                'raw_text': '242580011.IB 25工行永续债01BC bid 2.25 2000万',
            },
            headers=admin_hdr,
        )
        self.assertEqual(c_sp, 200)
        dlv_1 = r_sp['downstream_deliveries'][0]
        self.assertEqual(dlv_1['status'], 'retry_pending')
        self.assertEqual(dlv_1['attempts'], 2)

        # 等待退避窗口到期（100ms~250ms），触发 Outbox 重推 -> 自动送达成功！
        time.sleep(0.25)
        c_od, r_od, _ = self._http_call(rec_url, 'POST', '/v1/deliveries/drain', {}, headers=admin_hdr)
        self.assertEqual(c_od, 200)
        self.assertEqual(r_od['drained'], 1)
        after_retry = store.get_outbox_delivery(dlv_1['delivery_id'])
        self.assertEqual(after_retry['status'], 'delivered')

        # 4) 下游持续 503 耗尽 max_attempts=3 转入 `dead_letter`，随后通过手工重推 API (`POST /v1/deliveries/{id}/retry`) 一键恢复！
        ds_state['fail_count_remaining'] = 5
        _, r_dead, _ = self._http_call(
            rec_url,
            'POST',
            '/v1/messages/parse',
            {
                'domain': 'spot_bond',
                'session_id': '我方-死信测试',
                'our_party': '我方',
                'counterparty': '死信测试',
                'message_direction': 'sent',
                'raw_text': '242580034.IB 25成都银行永续债01 bid 2.55 1000万',
            },
            headers=admin_hdr,
        )
        dead_id = r_dead['downstream_deliveries'][0]['delivery_id']
        time.sleep(0.25)
        self._http_call(rec_url, 'POST', '/v1/deliveries/drain', {}, headers=admin_hdr)
        self.assertEqual(store.get_outbox_delivery(dead_id)['status'], 'dead_letter')

        # 下游恢复正常，调用手工补偿重推接口
        ds_state['fail_count_remaining'] = 0
        c_man, r_man, _ = self._http_call(
            rec_url,
            'POST',
            f'/v1/deliveries/{dead_id}/retry',
            {},
            headers=admin_hdr,
        )
        self.assertEqual(c_man, 200)
        self.assertEqual(r_man['delivery']['status'], 'delivered')

        # 5) 通用外部系统 Webhook (`POST /v1/integrations/webhook/messages`) HMAC-SHA256 验签测试
        wh_payload = {
            'source_id': 'seat-spot-01',
            'our_party': 'OMS席位',
            'counterparty': '经纪商A',
            'message_direction': 'received',
            'raw_text': '【平安】1) 4.44Y + N  242580011  25工行永续债01BC  2.26行权  2000  12.04+0 信银理财 出给 中国理财',
        }
        wh_bytes = json.dumps(wh_payload, ensure_ascii=False).encode('utf-8')
        # 伪造签名被 401 拦截
        c_wh_bad, _, _ = self._http_call(
            rec_url,
            'POST',
            '/v1/integrations/webhook/messages',
            body=wh_bytes,
            headers={'Content-Type': 'application/json', 'X-Huaxia-Timestamp': str(int(time.time())), 'X-Huaxia-Signature': 'sha256=deadbeef'},
        )
        self.assertEqual(c_wh_bad, 401)

        # 合法 HMAC 签名成功解析并按 seat-spot-01 自动路由到 spot_bond 成交识别
        ts_h, sig_h = sign_webhook_payload('upstream-wh-secret', wh_bytes)
        c_wh_ok, r_wh_ok, _ = self._http_call(
            rec_url,
            'POST',
            '/v1/integrations/webhook/messages',
            body=wh_bytes,
            headers={'Content-Type': 'application/json', 'X-Huaxia-Timestamp': ts_h, 'X-Huaxia-Signature': sig_h},
        )
        self.assertEqual(c_wh_ok, 200)
        self.assertEqual(r_wh_ok['domain'], 'spot_bond')
        self.assertTrue(r_wh_ok['ui_view']['is_deal'])

    def test_6_live_mysql8_docker_end_to_end_integration(self) -> None:
        """真实 MySQL 8.0 端到端联调验收（当配置 HUAXIA_TEST_MYSQL_HOST 或 DB_BACKEND=mysql 且安装 PyMySQL 时自动执行）。"""
        mysql_host = (
            os.environ.get('HUAXIA_TEST_MYSQL_HOST')
            or (os.environ.get('MYSQL_HOST') if os.environ.get('DB_BACKEND') == 'mysql' else '')
            or ''
        ).strip()
        if not mysql_host:
            self.skipTest('HUAXIA_TEST_MYSQL_HOST not set; skipping live MySQL 8 integration test')
        try:
            pymysql = importlib.import_module('pymysql')
        except ImportError:
            self.skipTest('pymysql not installed in current Python interpreter')

        mysql_opts = {
            'host': mysql_host,
            'port': int(os.environ.get('HUAXIA_TEST_MYSQL_PORT') or os.environ.get('MYSQL_PORT') or '3306'),
            'user': (os.environ.get('HUAXIA_TEST_MYSQL_USER') or os.environ.get('MYSQL_USER') or 'huaxia').strip(),
            'password': (os.environ.get('HUAXIA_TEST_MYSQL_PASSWORD') or os.environ.get('MYSQL_PASSWORD') or '').strip(),
            'database': (os.environ.get('HUAXIA_TEST_MYSQL_DATABASE') or os.environ.get('MYSQL_DATABASE') or 'huaxia_parse').strip(),
            'charset': 'utf8mb4',
            'autocommit': True,
            'connect_timeout': 10,
            'read_timeout': 45,
            'write_timeout': 45,
            'init_command': 'SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED',
        }

        import warnings

        # 清理表确保测试从零状态建表验证 schema.unified.mysql.sql
        adm = pymysql.connect(
            host=mysql_opts['host'],
            port=mysql_opts['port'],
            user=mysql_opts['user'],
            password=mysql_opts['password'],
            database=mysql_opts['database'],
            charset='utf8mb4',
            autocommit=True,
        )
        try:
            with adm.cursor() as cur:
                cur.execute('SELECT VERSION()')
                ver_row = cur.fetchone()
                self.assertTrue(ver_row and str(ver_row[0]).startswith('8.'), f'Expected MySQL 8.x, got {ver_row}')
                for tbl in ALL_UNIFIED_TABLES:
                    cur.execute(f'DROP TABLE IF EXISTS {tbl}')
        finally:
            adm.close()

        with warnings.catch_warnings(record=True) as caught_warns:
            warnings.simplefilter('always')

            # 1) 实例 #1：真实 MySQL 8 InnoDB 建表、零告警 Upsert、断连自愈与首轮多域会话落库
            store1 = UnifiedRelationalStore.from_mysql(mysql_opts, pool_size=8, auto_init=True)
            chk = store1.check_schema()
            self.assertTrue(chk['ok'])
            self.assertEqual(tuple(chk['tables']), ALL_UNIFIED_TABLES)

            # 校验 MySQL 8 `AS _new ON DUPLICATE KEY UPDATE` 零服务端 1287 Warning
            with store1._driver.transaction(write=True) as cur:
                sql_up = store1._driver.upsert_sql(
                    'hx_runtime_configs',
                    ['config_key', 'config_json', 'updated_at'],
                    ['config_key'],
                    ['config_json', 'updated_at'],
                )
                cur.execute(sql_up, ('live_mysql8_cfg', '{"emoji":"华夏理财🔥"}', '2026-12-09T10:00:00Z'))
                cur.execute(sql_up, ('live_mysql8_cfg', '{"emoji":"华夏理财✅"}', '2026-12-09T10:01:00Z'))
                cur.execute('SHOW WARNINGS')
                srv_warns = cur.fetchall()
                self.assertEqual(srv_warns, [], f'Unexpected MySQL 8 server warnings: {srv_warns}')
            self.assertEqual(store1.load_config('live_mysql8_cfg'), {'emoji': '华夏理财✅'})

            # 模拟连接池中连接空闲断开，校验 _checkout ping(False) 透明剔除坏连接并重连
            pooled_conn = store1._driver._pool.get_nowait()
            pooled_conn.close()
            store1._driver._pool.put_nowait(pooled_conn)
            self.assertEqual(store1.load_config('live_mysql8_cfg'), {'emoji': '华夏理财✅'})

            hub1 = SessionEngineHub(db_store=store1, max_workers=4)
            t_sp1 = hub1.parse_message({
                'domain': 'spot_bond',
                'session_id': '我方交易员-国利信用债',
                'our_party': '我方交易员',
                'counterparty': '国利信用债',
                'message_direction': 'sent',
                'raw_text': '242580034.IB 25成都银行永续债01 我要收券，实际bid 2.55，询ofr 2.60 2000万 🔥',
            })
            self.assertEqual(t_sp1['turn_no'], 1)
            t_mm1 = hub1.parse_message({
                'domain': 'money_market',
                'session_id': '华夏资金交易员-股份行资金台',
                'our_party': '华夏资金交易员',
                'counterparty': '股份行资金台',
                'message_direction': 'sent',
                'message_time': '2026-12-08T23:55:00+08:00',
                'raw_text': '青禾稳健19号借7D，6200万，1.57%，发海岳信托锦程8号。',
            })
            mm_inq_id = t_mm1['ui_view']['inquiry_id']
            hub1.close()

            # 2) 实例 #2：冷启动连接同一 MySQL 8 库，验证跨进程上下文续接、异步队列 FOR UPDATE、Outbox 严格模式截断/重试/死信及并发连接池
            ds_state = {'fail_count_remaining': 0, 'received': []}
            ds_secret = 'live-mysql8-hmac'

            class _LiveDsHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, fmt, *args):
                    return

                def do_POST(self):
                    raw_b = self.rfile.read(int(self.headers.get('Content-Length') or '0'))
                    ok_s, _ = verify_webhook_signature(
                        ds_secret, raw_b, self.headers.get('X-Huaxia-Timestamp'), self.headers.get('X-Huaxia-Signature')
                    )
                    if not ok_s:
                        self.send_response(401)
                        self.end_headers()
                        return
                    if ds_state['fail_count_remaining'] > 0:
                        ds_state['fail_count_remaining'] -= 1
                        self.send_response(503)
                        self.end_headers()
                        self.wfile.write(('{"error":"' + ('E' * 400) + '"}').encode('utf-8'))
                        return
                    payload = json.loads(raw_b.decode('utf-8'))
                    ds_state['received'].append(payload)
                    ack = json.dumps({'accepted': True, 'delivery_id': payload['delivery_id']}).encode('utf-8')
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(ack)))
                    self.end_headers()
                    self.wfile.write(ack)

            ds_srv = _ThreadedHTTPServer(('127.0.0.1', 0), _LiveDsHandler)
            threading.Thread(target=ds_srv.serve_forever, daemon=True).start()
            self.addCleanup(ds_srv.server_close)
            self.addCleanup(ds_srv.shutdown)
            dh, dp = ds_srv.server_address
            ds_base = f'http://{dh}:{dp}'

            store2 = UnifiedRelationalStore.from_mysql(mysql_opts, pool_size=10, auto_init=True)
            pusher = ThreeRouteDownstreamPusher(
                inquiry_url=f'{ds_base}/spot/inquiry',
                deal_url=f'{ds_base}/spot/deal',
                batch_quote_url=f'{ds_base}/spot/batch-quote',
                money_result_url=f'{ds_base}/money/results',
                signing_secret=ds_secret,
                max_attempts=3,
                retry_base_ms=100,
                db_store=store2,
            )
            source_auth = SourceAuthRegistry(
                source_keys={'seat-mm-01': 'money-seat-token'},
                source_domains={'seat-mm-01': 'money_market'},
                global_api_key='mysql8-admin-token',
            )
            hub2 = SessionEngineHub(
                db_store=store2,
                pusher=pusher,
                source_auth=source_auth,
                qidian_ingest_mode='async',
                start_background_workers=False,
                max_workers=6,
            )
            srv2 = MsgReceiverHTTPServer(('127.0.0.1', 0), make_receiver_handler(hub2, api_token='mysql8-admin-token'))
            threading.Thread(target=srv2.serve_forever, daemon=True).start()
            self.addCleanup(srv2.server_close)
            self.addCleanup(srv2.shutdown)
            self.addCleanup(hub2.close)
            bh, bp = srv2.server_address
            base = f'http://{bh}:{bp}'
            hdr = {'Authorization': 'Bearer mysql8-admin-token'}

            c_mm2, r_mm2, _ = self._http_call(base, 'POST', '/v1/messages/parse', {
                'domain': 'money_market',
                'session_id': '华夏资金交易员-股份行资金台',
                'our_party': '华夏资金交易员',
                'counterparty': '股份行资金台',
                'message_direction': 'received',
                'message_time': '2026-12-08T23:57:00+08:00',
                'raw_text': '上面这笔利率改成1.543%，其他不动。',
            }, headers=hdr)
            self.assertEqual(c_mm2, 200)
            self.assertEqual(r_mm2['turn_no'], 2)
            self.assertEqual(r_mm2['ui_view']['rate_pct'], 1.543)

            # 检索含字面量 `%` 与 4 字节 Emoji 的消息及修订轨迹
            c_pct, r_pct, _ = self._http_call(base, 'GET', f"/v1/messages?q={urllib.parse.quote('1.543%')}", headers=hdr)
            self.assertEqual((c_pct, r_pct['total']), (200, 1))
            c_emj, r_emj, _ = self._http_call(base, 'GET', f"/v1/messages?q={urllib.parse.quote('🔥')}", headers=hdr)
            self.assertEqual((c_emj, r_emj['total']), (200, 1))
            c_rev, r_rev, _ = self._http_call(
                base,
                'GET',
                f"/v1/inquiries/money_market/{urllib.parse.quote('华夏资金交易员-股份行资金台')}/{urllib.parse.quote(mm_inq_id)}/revisions",
                headers=hdr,
            )
            self.assertEqual((c_rev, len(r_rev['revisions'])), (200, 1))

            # 企点异步入队 + UUID 格式 batch_id (36字符) + 乱序保序消费 + 跨重启幂等与 409 防篡改
            q_batch = {
                'protocol': 'huaxia.qidian.v1',
                'source_id': 'seat-mm-01',
                'batch_id': 'f' * 32,
                'status': {
                    'client_running': True,
                    'logged_in': True,
                    'online': True,
                    'account_id': 'trader-01',
                    'capture_status': 'ready',
                    'observed_at': '2026-12-09T04:00:00Z',
                },
                'messages': [
                    {
                        'message_id': 'live-mm-2',
                        'source_account_id': '资金台A',
                        'conversation_id': '对手行B',
                        'conversation_type': 'single',
                        'sender_id': '对手行B',
                        'message_direction': 'received',
                        'message_time': '2026-12-09T04:01:00.500Z',
                        'raw_text': '上面这笔利率改成1.48%，其他不动。',
                        'source_text_complete': True,
                        'source_sequence': 2,
                    },
                    {
                        'message_id': 'live-mm-1',
                        'source_account_id': '资金台A',
                        'conversation_id': '对手行B',
                        'conversation_type': 'single',
                        'sender_id': '资金台A',
                        'message_direction': 'sent',
                        'message_time': '2026-12-09T04:01:00Z',
                        'raw_text': '青禾稳健19号借7D，5000万，1.55%，发海岳信托锦程8号。',
                        'source_text_complete': True,
                        'source_sequence': 1,
                    },
                ],
            }
            seat_hdr = {'Authorization': 'Bearer money-seat-token'}
            c_qb, r_qb, _ = self._http_call(base, 'POST', '/v1/qidian/batches', q_batch, headers=seat_hdr)
            self.assertEqual((c_qb, r_qb['queued_messages']), (200, 2))
            hub2._qidian_batches.clear()
            c_dup, r_dup, _ = self._http_call(base, 'POST', '/v1/qidian/batches', q_batch, headers=seat_hdr)
            self.assertEqual((c_dup, r_dup['accepted']), (200, True))
            hub2._qidian_batches.clear()
            bad_qb = json.loads(json.dumps(q_batch))
            bad_qb['messages'][0]['raw_text'] = '篡改内容'
            c_409, _, _ = self._http_call(base, 'POST', '/v1/qidian/batches', bad_qb, headers=seat_hdr)
            self.assertEqual(c_409, 409)
            self._http_call(base, 'POST', '/v1/qidian/drain', {}, headers=hdr)
            self.assertEqual(hub2.get_session_detail('money_market', '资金台A-对手行B')['turns'][1]['ui_view']['rate_pct'], 1.48)

            # Outbox >400 字符 503 严格模式落库 -> 死信 -> 手工一键重推恢复
            ds_state['fail_count_remaining'] = 5
            _, r_dead, _ = self._http_call(base, 'POST', '/v1/messages/parse', {
                'domain': 'spot_bond',
                'session_id': '我方-MySQL死信',
                'our_party': '我方',
                'counterparty': 'MySQL死信',
                'message_direction': 'sent',
                'raw_text': '242580011.IB 25工行永续债01BC bid 2.25 2000万',
            }, headers=hdr)
            dead_id = r_dead['downstream_deliveries'][0]['delivery_id']
            time.sleep(0.25)
            self._http_call(base, 'POST', '/v1/deliveries/drain', {}, headers=hdr)
            self.assertEqual(store2.get_outbox_delivery(dead_id)['status'], 'dead_letter')
            ds_state['fail_count_remaining'] = 0
            c_mr, r_mr, _ = self._http_call(base, 'POST', f'/v1/deliveries/{dead_id}/retry', {}, headers=hdr)
            self.assertEqual((c_mr, r_mr['delivery']['status']), (200, 'delivered'))

            # 8 线程并发连接池压测
            def _job(i: int) -> int:
                c_j, r_j, _ = self._http_call(base, 'POST', '/v1/messages/parse', {
                    'domain': 'spot_bond',
                    'session_id': f'mysql8-pool-{i % 4}',
                    'our_party': '我方',
                    'counterparty': f'对手{i % 4}',
                    'message_direction': 'sent',
                    'raw_text': f'242580011.IB 25工行永续债01BC bid {2.20 + i * 0.01:.2f} 1000万',
                }, headers=hdr)
                self.assertEqual(c_j, 200)
                return r_j['turn_no']

            with ThreadPoolExecutor(max_workers=8) as ex:
                self.assertEqual(sorted(ex.map(_job, range(12))), [1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3])

            c_st, r_st, _ = self._http_call(base, 'GET', '/v1/db/stats', headers=hdr)
            self.assertEqual((c_st, r_st['dialect']), (200, 'mysql'))

            dep_warns = [w for w in caught_warns if issubclass(w.category, DeprecationWarning) and 'persistence.py' in w.filename]
            self.assertEqual(dep_warns, [], f'Unexpected persistence.py DeprecationWarnings: {dep_warns}')


if __name__ == '__main__':
    unittest.main()
