"""对外两个接口的专项测试：外部 IM 采集端单条消息事件（POST /v1/messages）与对话附件转存（POST /v1/files）。

协议参考 go-cqhttp / OneBot v11 消息事件：一次请求一条消息；会话 = 本账号 + 对方（私聊）或本账号 + 群（群聊）；
消息带 time + message_seq，接收服务按会话串行、按发送时间消费，多会话并行；没有批量、没有批次、没有心跳接口。
mock 数据：datasets/im_events/mock_events.json（scripts/build_im_mock_events.py 生成）；
引用会话数据集：datasets/spot_bond/reference_sessions.json（交付包 04），在这里转换成 IM 事件逐条推送。
本文件只用离线本地 DSL 引擎；真实 Dify + 大模型的同类用例见 tests/test_live_dify_spot_reference_sessions.py。
"""
from __future__ import annotations

import base64
import copy
from datetime import datetime
import hashlib
import hmac
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from huaxia.im_protocol import ImEventError, normalize_event, parse_cq_string  # noqa: E402
from huaxia.integrations import SourceAuthRegistry  # noqa: E402
from huaxia.msg_receiver_service import (  # noqa: E402
    MsgReceiverHTTPServer,
    SessionEngineHub,
    ThreeRouteDownstreamPusher,
    make_receiver_handler,
)
from huaxia.persistence import UnifiedRelationalStore  # noqa: E402

DATASET = json.loads((ROOT / 'datasets/spot_bond/reference_sessions.json').read_text(encoding='utf-8'))
SESSIONS = {s['session_id']: s for s in DATASET['sessions']}
MOCK = json.loads((ROOT / 'datasets/im_events/mock_events.json').read_text(encoding='utf-8'))
MOCK_FILES = ROOT / 'datasets' / 'im_events'
SELF_ID = 'self-01'
PNG_1X1 = (MOCK_FILES / 'files' / 'quote.png').read_bytes()


def _r(v):
    return round(float(v), 6) if isinstance(v, (int, float)) and not isinstance(v, bool) else v


def inquiry_view(engine_result: dict) -> dict[str, dict]:
    """本轮之后仍有效（非撤销/过期）的询价，按债券简称索引。"""
    out: dict[str, dict] = {}
    for inq in engine_result.get('current_results') or []:
        if inq.get('status') in ('cancelled', 'expired'):
            continue
        f = inq.get('fields') or {}
        out[f.get('bond_name') or inq.get('inquiry_id')] = {
            'inquiry_id': inq.get('inquiry_id'),
            'status': inq.get('status'),
            'our_direction': f.get('our_direction'),
            'yield_pct': _r(f.get('yield_pct')),
            'counter_yield_pct': _r(f.get('counter_yield_pct')),
            'volume_wan': _r(f.get('volume_wan')),
            'counter_volume_wan': _r(f.get('counter_volume_wan')),
        }
    return out


def _price_set(rec: dict) -> set:
    return {v for v in (rec.get('yield_pct'), rec.get('counter_yield_pct')) if v is not None}


class SessionChecker:
    """把数据集 expect.checks 逐条落成断言（离线与真实 Dify 两套测试共用）。"""

    def __init__(self, tc: unittest.TestCase):
        self.tc = tc

    def check(self, session: dict, chk: dict, turn: dict, before: dict[str, dict], status_code: int = 200) -> None:
        tc = self.tc
        eng = turn.get('engine_result') or {}
        after = inquiry_view(eng)
        ctx = f"{session['session_id']}/{chk['after_message_id']} after={after}"
        if chk.get('accepted') is not None:
            tc.assertEqual(status_code == 200, chk['accepted'], ctx)
        if chk.get('error') is False:
            tc.assertNotEqual(eng.get('processing_status'), 'security_blocked', ctx)
        if 'inquiry_count' in chk:
            tc.assertEqual(len(after), chk['inquiry_count'], ctx)
        bond_checks = list(chk.get('bonds') or [])
        if chk.get('bond_name'):
            bond_checks.append({k: chk[k] for k in ('bond_name', 'our_direction', 'yield_pct', 'yield_must_not') if k in chk})
        for bc in bond_checks:
            rec = after.get(bc['bond_name'])
            tc.assertIsNotNone(rec, f"缺少债券 {bc['bond_name']}：{ctx}")
            if 'our_direction' in bc:
                tc.assertEqual(rec['our_direction'], bc['our_direction'], ctx)
            if 'yield_pct' in bc:
                tc.assertIn(_r(bc['yield_pct']), _price_set(rec), ctx)
            for bad in bc.get('yield_must_not') or []:
                tc.assertNotIn(_r(bad), _price_set(rec), f'出现禁止的收益率 {bad}：{ctx}')
        if not bond_checks:
            if 'yield_pct' in chk or chk.get('yield_must_not'):
                tc.assertEqual(len(after), 1, ctx)
                rec = next(iter(after.values()))
                if 'yield_pct' in chk:
                    tc.assertIn(_r(chk['yield_pct']), _price_set(rec), ctx)
                for bad in chk.get('yield_must_not') or []:
                    tc.assertNotIn(_r(bad), _price_set(rec), ctx)
        if chk.get('price_changed') is False or chk.get('is_quote') is False or chk.get('is_yield') is False or chk.get('question') or chk.get('guessed') is False:
            for name, rec in before.items():
                if name in after:
                    for key in ('yield_pct', 'counter_yield_pct', 'volume_wan', 'counter_volume_wan', 'our_direction'):
                        tc.assertEqual(after[name][key], rec[key], f'{key} 被改动：{ctx}')
            tc.assertEqual(eng.get('amendment_results') or [], [], ctx)
        if chk.get('our_direction_unchanged') or chk.get('direction_changed') is False:
            for name, rec in before.items():
                if name in after:
                    tc.assertEqual(after[name]['our_direction'], rec['our_direction'], ctx)
        if 'shorthand' in chk:
            recs = [
                s for s in (eng.get('message_analysis') or {}).get('shorthand_recognitions') or []
                if s.get('kind') == 'YIELD_SHORTHAND' and s.get('raw_token') == chk['shorthand']
            ]
            tc.assertTrue(recs, f'未识别尾数 {chk["shorthand"]}：{ctx}')
            tc.assertEqual(_r(recs[0]['resolved_value']), _r(chk['yield_pct']), ctx)
            if 'anchor_yield_pct' in chk:
                tc.assertEqual(_r(recs[0]['anchor_yield_pct']), _r(chk['anchor_yield_pct']), ctx)
            if 'candidate_yields_pct' in chk:
                anchor = chk['anchor_yield_pct']
                frac = int(chk['shorthand']) / (10 ** len(chk['shorthand']))
                expected = [_r(int(anchor) + d + frac) for d in (-1, 0, 1)]
                tc.assertEqual(expected, [_r(x) for x in chk['candidate_yields_pct']], ctx)
            if chk.get('bp_cap_applied') is False:
                tc.assertTrue(recs[0].get('reference_anchor'), ctx)
            if 'nearest_distance_bp' in chk:
                tc.assertEqual(round(abs(chk['yield_pct'] - chk['anchor_yield_pct']) * 100), chk['nearest_distance_bp'], ctx)
        if chk.get('ocr_entered') is False:
            codes = [i.get('code') for i in eng.get('issues') or []]
            tc.assertIn('IMAGE_SKIPPED', codes, ctx)
            tc.assertNotIn('OCR_FAILED', codes, ctx)
        if 'reply_snapshot_keys' in chk:
            snap = (turn.get('message') or {}).get('reply_snapshot') or {}
            tc.assertEqual(sorted(snap.keys()), sorted(chk['reply_snapshot_keys']), ctx)
            dumped = json.dumps(snap, ensure_ascii=False)
            for bad in chk.get('reply_snapshot_must_not_contain') or []:
                tc.assertNotIn(bad, dumped, ctx)


class ImHarness:
    """起一个真实 HTTP 接收服务（默认 SQLite + 本地 DSL），按外部采集端的方式逐条推送。"""

    def __init__(self, tc: unittest.TestCase, *, db: bool = True, api_token: str | None = None, source_auth=None, hub: SessionEngineHub | None = None):
        self.tmp = tempfile.TemporaryDirectory(prefix='hx-im-', ignore_cleanup_errors=True)
        tc.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {'MSG_RECEIVER_MEDIA_DIR': str(Path(self.tmp.name) / 'media')})
        env.start()
        tc.addCleanup(env.stop)
        self.store = None
        if hub is None:
            self.store = UnifiedRelationalStore.from_sqlite(Path(self.tmp.name) / 'im.sqlite3') if db else None
            hub = SessionEngineHub(
                engine_mode='dsl',
                max_workers=4,
                pusher=ThreeRouteDownstreamPusher(timeout=2),
                db_store=self.store,
                source_auth=source_auth,
            )
        else:
            self.store = hub.db_store
        self.hub = hub
        self.server = MsgReceiverHTTPServer(('127.0.0.1', 0), make_receiver_handler(self.hub, api_token=api_token))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        tc.addCleanup(self.hub.close)
        tc.addCleanup(self.server.server_close)
        tc.addCleanup(self.server.shutdown)
        host, port = self.server.server_address
        self.url = f'http://{host}:{port}'
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.headers: dict[str, str] = {}

    def call(self, method: str, path: str, body=None, headers: dict | None = None, content_type: str | None = None) -> tuple[int, dict, dict]:
        hdrs = {'Accept': 'application/json', **self.headers}
        data = None
        if isinstance(body, (bytes, bytearray)):
            data = bytes(body)
            hdrs['Content-Type'] = content_type or 'application/octet-stream'
        elif body is not None:
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
            hdrs['Content-Type'] = 'application/json'
        hdrs.update(headers or {})
        req = urllib.request.Request(self.url + path, data=data, headers=hdrs, method=method)
        try:
            with self.opener.open(req, timeout=300) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else {}), {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, (json.loads(raw) if raw else {}), {k.lower(): v for k, v in exc.headers.items()}

    def post_event(self, event: dict, headers: dict | None = None) -> tuple[int, dict]:
        code, obj, _ = self.call('POST', '/v1/messages', event, headers=headers)
        return code, obj

    def upload(self, data: bytes, name: str = '', ftype: str = '', content_type: str = 'application/octet-stream') -> dict:
        q = urllib.parse.urlencode({k: v for k, v in (('name', name), ('type', ftype)) if v})
        code, obj, _ = self.call('POST', '/v1/files' + (f'?{q}' if q else ''), data, content_type=content_type)
        assert code == 200, (code, obj)
        return obj

    def drain(self, timeout: float = 0.0) -> int:
        """消费已到期的队列消息。timeout>0 时一直等到队列里没有 queued（含失败退避重试中的）消息。"""
        import time as _time
        total = 0
        deadline = _time.time() + timeout
        while True:
            n = self.hub.drain_async_queues(max_items=500)['parsed']
            total += n
            if n:
                continue
            if timeout <= 0 or _time.time() > deadline or self.store is None:
                return total
            if not (self.store.stats_snapshot().get('qidian_queue_by_status') or {}).get('queued'):
                return total
            _time.sleep(0.5)

    def turns(self, session_id: str, domain: str = 'spot_bond') -> dict[str, dict]:
        detail = self.hub.get_session_detail(domain, session_id) or {'turns': []}
        return {t['message']['message_id']: t for t in detail['turns']}


import urllib.parse  # noqa: E402  (ImHarness.upload)


def _iso_to_sec(iso: str) -> float:
    return datetime.fromisoformat(iso.replace('Z', '+00:00')).timestamp()


def dataset_events(h: ImHarness | None, session: dict, *, run_tag: str = '', self_id: str = SELF_ID) -> list[dict]:
    """数据集会话 → 外部采集端的单条消息事件序列（私聊：本账号 self_id + 对方 session_id）。图片先经 /v1/files 转存。"""
    peer = session['session_id'] + run_tag
    events = []
    for seq, msg in enumerate(session['messages'], 1):
        sent = msg['direction'] == 'sent'
        segs: list[dict] = []
        snap = msg.get('reply_snapshot')
        if msg.get('reply_to_message_id'):
            data = {'id': msg['reply_to_message_id']}
            if isinstance(snap, dict):
                data['text'] = snap.get('raw_text', '')
                if snap.get('message_time'):
                    data['time'] = snap['message_time']
                if snap.get('message_direction'):
                    data['user_id'] = self_id if snap['message_direction'] == 'sent' else peer
            segs.append({'type': 'reply', 'data': data})
        if msg.get('raw_text'):
            segs.append({'type': 'text', 'data': {'text': msg['raw_text']}})
        for im in msg.get('original_images') or []:
            up = h.upload(base64.b64decode(im['data_base64']), name=f"{msg['message_id']}.png", ftype='image')
            segs.append({'type': 'image', 'data': {'file': up['file_id']}})
        ev = {
            'post_type': 'message', 'message_type': 'private', 'sub_type': 'friend',
            'time': msg['message_time'], 'self_id': self_id, 'message_id': msg['message_id'], 'message_seq': seq,
            'user_id': self_id if sent else peer, 'sender': {'user_id': self_id if sent else peer, 'nickname': '我方交易员' if sent else peer},
            'message': segs, 'domain': 'spot_bond',
        }
        if sent:
            ev['target_id'] = peer
        events.append(ev)
    return events


def im_session_id(session: dict, run_tag: str = '', self_id: str = SELF_ID) -> str:
    return f"{self_id}:private:{session['session_id']}{run_tag}"


def run_dataset_session(tc: unittest.TestCase, h: ImHarness, session: dict, checker: SessionChecker, *, run_tag: str = '', on_turn=None, drain_timeout: float = 0.0) -> dict[str, dict]:
    for ev in dataset_events(h, session, run_tag=run_tag):
        code, ack = h.post_event(ev)
        tc.assertEqual(code, 200, f"{session['session_id']}/{ev['message_id']}: {ack}")
        tc.assertTrue(ack['accepted'], ack)
    h.drain(drain_timeout)
    by_mid = h.turns(im_session_id(session, run_tag))
    checks = {c['after_message_id']: c for c in session['expect']['checks']}
    before: dict[str, dict] = {}
    turns: dict[str, dict] = {}
    for msg in session['messages']:
        turn = by_mid.get(f"{im_session_id(session, run_tag)}:{msg['message_id']}")
        tc.assertIsNotNone(turn, f"{session['session_id']}/{msg['message_id']} 未被消费")
        if on_turn is not None:
            on_turn(turn)
        if msg['message_id'] in checks:
            checker.check(session, checks[msg['message_id']], turn, before)
        before = inquiry_view(turn['engine_result'])
        turns[msg['message_id']] = turn
    return turns


def mock_events(name: str, file_ids: dict[str, str] | None = None) -> list[dict]:
    raw = json.dumps(MOCK['scenarios'][name]['events'], ensure_ascii=False)
    for fname, fid in (file_ids or {}).items():
        raw = raw.replace('{{file:%s}}' % fname, fid)
    return json.loads(raw)


def _event(mid: str, seq: int, sec: int, text: str, *, user: str = '20002', target: str | None = None, mtype: str = 'private', group: str | None = None, **extra) -> dict:
    ev = {
        'post_type': 'message', 'message_type': mtype, 'time': 1796866200 + sec, 'self_id': '10001',
        'message_id': mid, 'message_seq': seq, 'user_id': user, 'message': [{'type': 'text', 'data': {'text': text}}],
    }
    if target:
        ev['target_id'] = target
    if group:
        ev['group_id'] = group
    ev.update(extra)
    return ev


class ImProtocolUnitTests(unittest.TestCase):
    """im_protocol 纯函数：会话键、方向、顺序键、消息段、CQ 码、校验错误码。"""

    def test_private_and_group_session_keys_and_direction(self) -> None:
        recv = normalize_event(_event('a', 1, 0, 'x'))
        self.assertEqual((recv['session_id'], recv['direction'], recv['peer_id']), ('10001:private:20002', 'received', '20002'))
        sent = normalize_event(_event('b', 2, 1, 'y', user='10001', target='20002'))
        self.assertEqual((sent['session_id'], sent['direction']), ('10001:private:20002', 'sent'))
        sent2 = normalize_event(dict(_event('b2', 3, 2, 'z', user='10001', target='20002'), post_type='message_sent'))
        self.assertEqual(sent2['direction'], 'sent')
        grp = normalize_event(_event('c', 1, 0, 'g', user='40004', mtype='group', group='30003'))
        self.assertEqual((grp['session_id'], grp['direction'], grp['user_id']), ('10001:group:30003', 'received', '40004'))
        self.assertEqual(grp['internal_message_id'], '10001:group:30003:c')

    def test_time_formats_and_order_key(self) -> None:
        a = normalize_event(_event('t1', 7, 0, 'x'))
        self.assertEqual(a['time_ms'], 1796866200 * 1000)
        b = normalize_event(dict(_event('t2', 8, 0, 'x'), time=1796866200123))
        self.assertEqual(b['time_ms'], 1796866200123)
        c = normalize_event(dict(_event('t3', 9, 0, 'x'), time='2026-12-10T09:30:00.5+08:00'))
        self.assertEqual(c['time_ms'], 1796866200500)
        self.assertEqual(c['message_time'], '2026-12-10T09:30:00.500+08:00')
        with self.assertRaisesRegex(ImEventError, 'TIME_TZ_REQUIRED'):
            normalize_event(dict(_event('t4', 1, 0, 'x'), time='2026-12-10T09:30:00'))

    def test_validation_error_codes(self) -> None:
        base = _event('v', 1, 0, 'x')
        cases = [
            ({'post_type': None}, 'POST_TYPE_REQUIRED'), ({'post_type': 'foo'}, 'POST_TYPE_INVALID'),
            ({'message_type': 'discuss'}, 'MESSAGE_TYPE_INVALID'), ({'self_id': ''}, 'SELF_ID_REQUIRED'),
            ({'message_id': None}, 'MESSAGE_ID_REQUIRED'), ({'user_id': None}, 'USER_ID_REQUIRED'),
            ({'time': None}, 'TIME_REQUIRED'), ({'time': 'yesterday'}, 'TIME_INVALID'),
            ({'message_seq': None}, 'MESSAGE_SEQ_REQUIRED'), ({'message_seq': -1}, 'MESSAGE_SEQ_INVALID'),
            ({'message_seq': True}, 'MESSAGE_SEQ_INVALID'), ({'message': [{'type': 'text', 'data': {'text': '  '}}]}, 'MESSAGE_CONTENT_EMPTY'),
            ({'message': None}, 'MESSAGE_REQUIRED'), ({'message': [{'data': {}}]}, 'MESSAGE_SEGMENT_INVALID'),
            ({'message_type': 'group'}, 'GROUP_ID_REQUIRED'), ({'domain': 'fx'}, 'DOMAIN_INVALID'), ({'vision': 'yes'}, 'VISION_MODE_INVALID'),
            ({'user_id': '10001'}, 'TARGET_ID_REQUIRED'), ({'user_id': '10001', 'target_id': '10001'}, 'TARGET_ID_INVALID'),
        ]
        for patch_, code in cases:
            with self.subTest(code=code):
                ev = dict(base)
                ev.update(patch_)
                with self.assertRaisesRegex(ImEventError, f'^{code}$'):
                    normalize_event(ev)

    def test_cq_string_and_segments(self) -> None:
        segs = parse_cq_string('[CQ:reply,id=c-001]2.09 出 2000 &#91;急&#93;[CQ:image,file=abc&#44;d]')
        self.assertEqual([s['type'] for s in segs], ['reply', 'text', 'image'])
        self.assertEqual(segs[0]['data'], {'id': 'c-001'})
        self.assertEqual(segs[1]['data']['text'], '2.09 出 2000 [急]')
        self.assertEqual(segs[2]['data']['file'], 'abc,d')
        sha = 'a' * 64
        ev = normalize_event(dict(_event('s', 1, 0, ''), message=[
            {'type': 'at', 'data': {'qq': '20002', 'name': '国利张三'}}, {'type': 'text', 'data': {'text': '24国开10 2.05'}},
            {'type': 'face', 'data': {'id': '1'}}, {'type': 'image', 'data': {'file': 'sha256:' + sha.upper()}},
            {'type': 'file', 'data': {'file': 'not-uploaded.pdf', 'name': 'a.pdf'}}, {'type': 'poke', 'data': {}},
        ]))
        self.assertEqual(ev['raw_text'], '@国利张三 24国开10 2.05')
        self.assertEqual(ev['content_type'], 'mixed')
        self.assertEqual([(a['type'], a['file_id']) for a in ev['attachments']], [('image', sha), ('file', None)])
        self.assertEqual(ev['ignored_segment_types'], ['poke'])
        only_file = normalize_event(dict(_event('f', 1, 0, ''), message=[{'type': 'record', 'data': {'file': sha}}]))
        self.assertEqual(only_file['content_type'], 'file')

    def test_non_message_events_ignored(self) -> None:
        for pt in ('meta_event', 'notice', 'request'):
            self.assertEqual(normalize_event({'post_type': pt}), {'ignored': True, 'post_type': pt})


class ImMessagesApiTests(unittest.TestCase):
    """POST /v1/messages：单条消息、会话有序消费、幂等、引用、群聊、无数据库模式。"""

    def setUp(self) -> None:
        env = patch.dict(os.environ, {'MSG_RECEIVER_PUBLIC_ONLY': '1', 'SPOT_VISION': 'auto', 'IM_REORDER_WINDOW_MS': '0'})
        env.start()
        self.addCleanup(env.stop)
        self.h = ImHarness(self)

    def test_private_reply_inquiry_from_mock(self) -> None:
        for ev in mock_events('private_reply_inquiry'):
            code, ack = self.h.post_event(ev)
            self.assertEqual(code, 200, ack)
            self.assertEqual((ack['accepted'], ack['status'], ack['session_id']), (True, 'queued', '10001:private:20002'))
        self.assertEqual(self.h.drain(), 2)
        turns = self.h.turns('10001:private:20002')
        t2 = turns['10001:private:20002:p-002']
        self.assertEqual(t2['message']['message_direction'], 'sent')
        self.assertEqual(t2['message']['reply_to_message_id'], '10001:private:20002:p-001')
        inq = inquiry_view(t2['engine_result'])['24国开10']
        self.assertEqual((inq['our_direction'], inq['yield_pct'], inq['volume_wan']), ('ofr', 2.04, 3000.0))
        self.assertEqual(t2['engine_result']['message_analysis']['attribution_level'], 'L2_REPLY_REFERENCE')

    def test_sent_private_without_target_rejected(self) -> None:
        code, obj = self.h.post_event(mock_events('private_sent_missing_target')[0])
        self.assertEqual((code, obj), (422, {'error': 'TARGET_ID_REQUIRED'}))

    def test_group_session_isolated_from_private(self) -> None:
        for ev in mock_events('group_multi_members') + mock_events('private_reply_inquiry'):
            self.assertEqual(self.h.post_event(ev)[0], 200)
        self.h.drain()
        g = self.h.turns('10001:group:30003')
        self.assertEqual(sorted(g), ['10001:group:30003:g-001', '10001:group:30003:g-002'])
        self.assertEqual([g[k]['message']['sender_id'] for k in sorted(g)], ['40004', '40005'])
        self.assertEqual(g['10001:group:30003:g-001']['message']['conversation_type'], 'group')
        self.assertNotIn('24国开10', json.dumps(g['10001:group:30003:g-001']['engine_result']['current_results'], ensure_ascii=False))
        self.assertEqual(sorted(self.h.turns('10001:private:20002')), ['10001:private:20002:p-001', '10001:private:20002:p-002'])

    def test_out_of_order_within_window_consumed_in_send_order(self) -> None:
        with patch.object(self.h.hub, 'im_reorder_window_ms', 60_000):
            for ev in mock_events('out_of_order_within_window'):
                self.assertEqual(self.h.post_event(ev)[0], 200)
        # 窗口未到期前不消费
        self.assertEqual(self.h.drain(), 0)
        db = Path(self.h.tmp.name) / 'im.sqlite3'
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE hx_qidian_messages SET available_at_ms=0 WHERE source_id='im:10001'")
        order: list[str] = []
        orig = self.h.hub.parse_message

        def _spy(payload):
            order.append(payload['message_id'])
            return orig(payload)

        with patch.object(self.h.hub, 'parse_message', side_effect=_spy):
            self.assertEqual(self.h.drain(), 2)
        self.assertEqual(order, ['10001:private:20002:o-001', '10001:private:20002:o-002'])
        turns = self.h.turns('10001:private:20002')
        for t in turns.values():
            self.assertNotIn('MESSAGE_OUT_OF_ORDER', [i.get('code') for i in t['engine_result'].get('issues') or []])
        self.assertEqual(inquiry_view(turns['10001:private:20002:o-002']['engine_result'])['24国开10']['yield_pct'], 2.04)

    def test_late_message_after_consumed_is_flagged(self) -> None:
        e1, e2 = mock_events('out_of_order_within_window')  # e1 = seq2, e2 = seq1
        self.assertEqual(self.h.post_event(e1)[0], 200)
        self.h.drain()
        self.assertEqual(self.h.post_event(e2)[0], 200)
        self.h.drain()
        late = self.h.turns('10001:private:20002')['10001:private:20002:o-001']
        issues = [i for i in late['engine_result'].get('issues') or [] if i.get('code') == 'MESSAGE_OUT_OF_ORDER']
        self.assertEqual(len(issues), 1)
        self.assertEqual((issues[0]['detail']['message_seq'], issues[0]['detail']['last_message_seq']), (1, 2))

    def test_duplicate_and_conflict(self) -> None:
        ev = mock_events('private_reply_inquiry')[0]
        self.assertEqual(self.h.post_event(ev)[1]['status'], 'queued')
        code, dup = self.h.post_event(copy.deepcopy(ev))
        self.assertEqual((code, dup['duplicate'], dup['status']), (200, True, 'duplicate'))
        tampered = copy.deepcopy(ev)
        tampered['message'][0]['data']['text'] = '240210 24国开10 2.06/2.03 5000/5000'
        self.assertEqual(self.h.post_event(tampered), (409, {'error': 'MESSAGE_ID_CONTENT_CONFLICT'}))
        self.assertEqual(self.h.drain(), 1)
        self.assertEqual(self.h.post_event(copy.deepcopy(ev))[1]['status'], 'duplicate')

    def test_cq_code_string_message(self) -> None:
        for ev in mock_events('cq_code_string'):
            self.assertEqual(self.h.post_event(ev)[0], 200)
        self.h.drain()
        t = self.h.turns('10001:private:20002')['10001:private:20002:c-002']
        self.assertEqual(t['message']['raw_text'], '2.09 出 2000 [急]')
        self.assertEqual(t['message']['reply_to_message_id'], '10001:private:20002:c-001')

    def test_meta_event_heartbeat_ignored_not_queued(self) -> None:
        code, ack = self.h.post_event(mock_events('meta_event_heartbeat')[0])
        self.assertEqual((code, ack), (200, {'accepted': True, 'ignored': True, 'post_type': 'meta_event'}))
        self.assertEqual(self.h.drain(), 0)

    def test_batch_quote_message_25_quotes(self) -> None:
        ev = mock_events('batch_quote_message')[0]
        self.assertEqual(self.h.post_event(ev)[0], 200)
        self.h.drain()
        t = self.h.turns('10001:private:20002')['10001:private:20002:b-001']
        quotes = t['engine_result']['quote_results']
        self.assertEqual(len(quotes), MOCK['scenarios']['batch_quote_message']['expect_quote_count'])
        self.assertEqual(quotes[0]['fields']['bond_code'], '259711')
        self.assertEqual((quotes[0]['fields']['ofr_yield_pct'], quotes[0]['fields']['ofr_volume_wan']), (2.09, 2000.0))
        self.assertEqual(quotes[-1]['fields']['bond_name'], '25潍坊城建MTN001A')
        batch = [d for d in t['downstream_deliveries'] if d['route'] == 'batch_quote']
        self.assertEqual(len(batch), 1)
        self.assertEqual(batch[0]['payload']['quote_count'], 25)

    def test_dataset_reference_sessions_over_im_events(self) -> None:
        checker = SessionChecker(self)
        for sid, session in SESSIONS.items():
            if sid == 'ref-vision-off':
                continue
            with self.subTest(session=sid):
                run_dataset_session(self, self.h, session, checker)

    def test_201_95_never_295(self) -> None:
        turns = run_dataset_session(self, self.h, SESSIONS['ref-201-95'], SessionChecker(self))
        dumped = json.dumps(turns['m2']['engine_result']['current_results'], ensure_ascii=False)
        self.assertNotIn('2.95', dumped)
        self.assertIn('1.95', dumped)

    def test_isolated_sessions_interleaved_then_parallel_consumed(self) -> None:
        a, b = SESSIONS['iso-anchor-201'], SESSIONS['iso-anchor-280']
        ea, eb = dataset_events(self.h, a), dataset_events(self.h, b)
        for x, y in zip(ea, eb):
            self.assertEqual(self.h.post_event(x)[0], 200)
            self.assertEqual(self.h.post_event(y)[0], 200)
        self.h.hub._bg_coordinator.start()
        self.addCleanup(self.h.hub._bg_coordinator.stop)
        deadline = __import__('time').time() + 30
        while __import__('time').time() < deadline:
            if len(self.h.turns(im_session_id(a))) == 2 and len(self.h.turns(im_session_id(b))) == 2:
                break
            __import__('time').sleep(0.1)
        ra = inquiry_view(self.h.turns(im_session_id(a))[f'{im_session_id(a)}:m2']['engine_result'])['23国开1']
        rb = inquiry_view(self.h.turns(im_session_id(b))[f'{im_session_id(b)}:m2']['engine_result'])['25光创Y1']
        self.assertEqual((ra['counter_yield_pct'], rb['counter_yield_pct']), (1.95, 2.95))

    def test_vision_off_image_message(self) -> None:
        session = SESSIONS['ref-vision-off']
        calls: list = []
        dsl_exec = self.h.hub._dsl_executors['spot_bond']

        class _RecordingDify:
            def parse(self, message, state=None, history=None, image_paths=None, master_data=None):
                calls.append({'image_paths': image_paths, 'vision': message.get('vision')})
                return dsl_exec.execute_spot_bond(message, state, history or [])[0], {'workflow_run_id': 'recorded'}

        self.h.hub._dify_clients['spot_bond'] = _RecordingDify()
        with patch.dict(os.environ, {'SPOT_VISION': session['env']['SPOT_VISION']}):
            turns = run_dataset_session(self, self.h, session, SessionChecker(self))
        self.assertEqual([c['image_paths'] for c in calls], [None, None])
        self.assertEqual(calls[0]['vision'], 'off')
        self.assertEqual(turns['vis-1']['engine_result']['processing_status'], 'needs_clarification')
        sid = im_session_id(session)
        imgs = self.h.store.list_message_images('spot_bond', sid, f'{sid}:vis-1')
        self.assertEqual([(i['role'], i['status'], i['has_bytes']) for i in imgs], [('body', 'available', 0)])
        cols = self.h.store.load_message_reply_columns('spot_bond', sid, f'{sid}:vis-2')
        self.assertEqual(cols['reply_to_message_id'], f'{sid}:vis-1')

    def test_inline_mode_without_database(self) -> None:
        h = ImHarness(self, db=False)
        evs = mock_events('private_reply_inquiry')
        code, ack = h.post_event(evs[0])
        self.assertEqual((code, ack['status']), (200, 'processed'))
        self.assertEqual(h.post_event(copy.deepcopy(evs[0]))[1]['status'], 'duplicate')
        self.assertEqual(h.post_event(evs[1])[1]['status'], 'processed')
        inq = inquiry_view(h.turns('10001:private:20002')['10001:private:20002:p-002']['engine_result'])['24国开10']
        self.assertEqual(inq['yield_pct'], 2.04)

    def test_concurrent_posts_two_sessions_inline(self) -> None:
        h = ImHarness(self, db=False)
        a, b = SESSIONS['iso-anchor-201'], SESSIONS['iso-anchor-280']
        ea, eb = dataset_events(h, a), dataset_events(h, b)
        for e in (ea[0], eb[0]):
            self.assertEqual(h.post_event(e)[0], 200)
        res: dict = {}
        threads = [threading.Thread(target=lambda e=e: res.setdefault(e['user_id'], h.post_event(e))) for e in (ea[1], eb[1])]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        ra = inquiry_view(h.turns(im_session_id(a))[f'{im_session_id(a)}:m2']['engine_result'])['23国开1']
        rb = inquiry_view(h.turns(im_session_id(b))[f'{im_session_id(b)}:m2']['engine_result'])['25光创Y1']
        self.assertEqual((ra['counter_yield_pct'], rb['counter_yield_pct']), (1.95, 2.95))


class ImFilesApiTests(unittest.TestCase):
    """POST /v1/files：附件转存；消息引用 file_id；图片走视觉链路，其余格式只留痕不报错。"""

    def setUp(self) -> None:
        env = patch.dict(os.environ, {'MSG_RECEIVER_PUBLIC_ONLY': '1', 'SPOT_VISION': 'auto', 'IM_REORDER_WINDOW_MS': '0'})
        env.start()
        self.addCleanup(env.stop)
        self.h = ImHarness(self)

    def test_raw_upload_dedupe_and_storage(self) -> None:
        up = self.h.upload(PNG_1X1, name='C:\\tmp\\quote.png', content_type='image/png')
        sha = hashlib.sha256(PNG_1X1).hexdigest()
        self.assertEqual((up['file_id'], up['sha256'], up['size'], up['type'], up['mime'], up['name'], up['duplicate']),
                         (sha, sha, len(PNG_1X1), 'image', 'image/png', 'quote.png', False))
        self.assertTrue(self.h.upload(PNG_1X1)['duplicate'])
        self.assertEqual((Path(self.h.tmp.name) / 'media' / sha[:2] / sha).read_bytes(), PNG_1X1)
        self.assertEqual(self.h.store.get_file(sha)['file_type'], 'image')

    def test_multipart_upload_and_type_inference(self) -> None:
        pdf = (MOCK_FILES / 'files' / 'term_sheet.pdf').read_bytes()
        boundary = 'hxBoundary' + uuid.uuid4().hex
        body = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="self_id"\r\n\r\n10001\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="条款.pdf"\r\nContent-Type: application/pdf\r\n\r\n'
        ).encode('utf-8') + pdf + f'\r\n--{boundary}--\r\n'.encode('utf-8')
        code, obj, _ = self.h.call('POST', '/v1/files', body, content_type=f'multipart/form-data; boundary={boundary}')
        self.assertEqual(code, 200, obj)
        self.assertEqual((obj['type'], obj['mime'], obj['name'], obj['size']), ('file', 'application/pdf', '条款.pdf', len(pdf)))
        amr = self.h.upload((MOCK_FILES / 'files' / 'voice.amr').read_bytes())
        self.assertEqual((amr['type'], amr['mime']), ('record', 'audio/amr'))

    def test_bad_uploads(self) -> None:
        self.assertEqual(self.h.call('POST', '/v1/files', b'')[0], 400)
        self.assertEqual(self.h.call('POST', '/v1/files?type=doc', b'abc')[1], {'error': 'FILE_TYPE_INVALID'})
        no_file = b'--x\r\nContent-Disposition: form-data; name="name"\r\n\r\na.png\r\n--x--\r\n'
        self.assertEqual(self.h.call('POST', '/v1/files', no_file, content_type='multipart/form-data; boundary=x')[1].get('error'),
                         'MULTIPART_FILE_FIELD_REQUIRED')
        self.assertEqual(self.h.call('POST', '/v1/files', b'garbage', content_type='multipart/form-data; boundary=x')[1].get('error'),
                         'MULTIPART_INVALID')
        with patch.object(self.h.hub.media_store, 'max_bytes', 4):
            self.assertEqual(self.h.call('POST', '/v1/files', b'12345')[:2], (413, {'error': 'FILE_TOO_LARGE'}))

    def test_image_message_bytes_reach_dify_and_missing_image_flagged(self) -> None:
        up = self.h.upload(PNG_1X1, name='quote.png', ftype='image')
        calls: list = []
        dsl_exec = self.h.hub._dsl_executors['spot_bond']

        class _RecordingDify:
            def parse(self, message, state=None, history=None, image_paths=None, master_data=None):
                calls.append({'images': [im['bytes'] for im in image_paths or []], 'attachments': message.get('attachments')})
                return dsl_exec.execute_spot_bond(message, state, history or [])[0], {'workflow_run_id': 'recorded'}

        self.h.hub._dify_clients['spot_bond'] = _RecordingDify()
        ev = mock_events('image_quote', {'quote.png': up['file_id']})[0]
        self.assertEqual(self.h.post_event(ev)[0], 200)
        self.h.drain()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['images'], [PNG_1X1])
        self.assertEqual(calls[0]['attachments'][0]['status'], 'available')
        self.assertTrue(calls[0]['attachments'][0]['verified'])

        # 默认 IM_ATOMIC_FILE_CHECK=1：附件未上传时原子退回 424，msg_parser 绝不动作
        missing = dict(copy.deepcopy(ev), message_id='i-002', message_seq=2, time=ev['time'] + 5)
        missing['message'][0]['data']['file'] = 'b' * 64
        m_code, m_body = self.h.post_event(missing)
        self.assertEqual(m_code, 424, m_body)
        self.assertTrue(m_body.get('atomic_rollback'))
        self.assertEqual(m_body.get('action'), 'REUPLOAD_FILE_AND_RESEND_MESSAGE')
        self.h.drain()
        self.assertEqual(len(calls), 1)

        # 显式关闭原子门控（IM_ATOMIC_FILE_CHECK=0 兼容降级，另起新会话避免受 20002 会话 seq=2 保序屏障阻塞）时，仍走 IMAGE_ORIGINAL_MISSING 软标记
        self.h.hub.im_atomic_file_check = False
        try:
            missing_soft = dict(copy.deepcopy(ev), user_id='20003', message_id='i-003', message_seq=1, time=ev['time'] + 10)
            missing_soft['message'][0]['data']['file'] = 'c' * 64
            self.assertEqual(self.h.post_event(missing_soft)[0], 200)
            self.h.drain()
            self.assertEqual(calls[1]['images'], [])
            t3 = self.h.turns('10001:private:20003')['10001:private:20003:i-003']
            self.assertEqual(t3['message']['attachments'][0]['status'], 'missing')
            self.assertIn('IMAGE_ORIGINAL_MISSING', [i.get('code') for i in t3['engine_result'].get('issues') or []])
        finally:
            self.h.hub.im_atomic_file_check = True

    def test_file_uploaded_after_message_but_within_window_is_used(self) -> None:
        # 默认原子退回保序模式：文件未上传时发 seq=1 返回 424 原子退回并立下队头屏障，后序 seq=2 排队等待；
        # 补传文件并重发 seq=1 后，严格按 seq=1 -> seq=2 顺序消费。
        ev = mock_events('image_quote', {'quote.png': hashlib.sha256(PNG_1X1).hexdigest()})[0]
        code1, rb1 = self.h.post_event(ev)
        self.assertEqual(code1, 424, rb1)
        self.assertTrue(rb1.get('atomic_rollback'))

        ev2 = _event('after-img-2', 2, (ev['time'] - 1796866200) + 5, '24国开10 2.05 bid 5000')
        self.assertEqual(self.h.post_event(ev2)[0], 200)
        self.assertEqual(self.h.drain(), 0, 'seq=2 must strictly wait behind seq=1 awaiting_file barrier')

        self.h.upload(PNG_1X1, ftype='image')
        self.assertEqual(self.h.post_event(ev)[0], 200)
        self.assertEqual(self.h.drain(), 2)
        turns_list = list(self.h.turns('10001:private:20002').keys())
        self.assertEqual(turns_list, ['10001:private:20002:i-001', '10001:private:20002:after-img-2'])
        t = self.h.turns('10001:private:20002')['10001:private:20002:i-001']
        self.assertEqual(t['message']['attachments'][0]['status'], 'available')
        self.assertTrue(t['message']['attachments'][0]['verified'])

    def test_unparsed_attachments_notice_and_attachment_only(self) -> None:
        pdf = self.h.upload((MOCK_FILES / 'files' / 'term_sheet.pdf').read_bytes(), name='term_sheet.pdf')
        amr = self.h.upload((MOCK_FILES / 'files' / 'voice.amr').read_bytes(), name='voice.amr')
        dify_calls: list = []
        dsl_exec = self.h.hub._dsl_executors['spot_bond']

        class _RecordingDify:
            def parse(self, message, state=None, history=None, image_paths=None, master_data=None):
                dify_calls.append(message['message_id'])
                return dsl_exec.execute_spot_bond(message, state, history or [])[0], {'workflow_run_id': 'recorded'}

        self.h.hub._dify_clients['spot_bond'] = _RecordingDify()
        for ev in mock_events('attachments_not_parsed', {'term_sheet.pdf': pdf['file_id'], 'voice.amr': amr['file_id']}):
            self.assertEqual(self.h.post_event(ev)[0], 200)
        self.assertEqual(self.h.drain(), 2)
        turns = self.h.turns('10001:private:20002')
        t1, t2 = turns['10001:private:20002:a-001'], turns['10001:private:20002:a-002']
        self.assertEqual(dify_calls, ['10001:private:20002:a-001'])
        self.assertEqual(t1['message']['raw_text'], '24国开10 2.05 bid 5000')
        self.assertEqual(t1['engine_result']['processing_status'], 'ok')
        n1 = t1['engine_result']['message_analysis']['notices']
        self.assertIn({'code': 'ATTACHMENT_NOT_PARSED', 'types': ['file']}, [{k: n[k] for k in ('code', 'types')} for n in n1])
        self.assertEqual(t2['engine_result']['message_intents'], ['ATTACHMENT_ONLY'])
        self.assertEqual(t2['engine_result']['processing_status'], 'ok')
        self.assertEqual(t2['execution_engine'], 'attachment-only')
        self.assertEqual(t2['message']['attachments'][0]['type'], 'record')
        self.assertIn('ATTACHMENT_NOT_PARSED', [n['code'] for n in t2['engine_result']['message_analysis']['notices']])

    def test_money_domain_routing_and_attachment_only(self) -> None:
        amr = self.h.upload((MOCK_FILES / 'files' / 'voice.amr').read_bytes())
        self.h.hub.source_auth.update_routing(account_domains={'10001': 'money_market'})
        ev = mock_events('attachments_not_parsed', {'term_sheet.pdf': 'd' * 64, 'voice.amr': amr['file_id']})[1]
        code, ack = self.h.post_event(ev)
        self.assertEqual((code, ack['domain']), (200, 'money_market'))
        txt = dict(_event('mm-1', 3, 30, '7D 1.85 5000万 出'), domain=None)
        txt.pop('domain')
        self.assertEqual(self.h.post_event(txt)[1]['domain'], 'money_market')
        self.assertEqual(self.h.post_event(dict(_event('sb-1', 4, 40, '24国开10 2.05 bid'), domain='spot_bond'))[1]['domain'], 'spot_bond')
        self.h.drain()
        t = self.h.turns('10001:private:20002', domain='money_market')['10001:private:20002:a-002']
        self.assertEqual((t['engine_result']['message_intents'], t['execution_engine']), (['ATTACHMENT_ONLY'], 'attachment-only'))
        self.assertIn('10001:private:20002:mm-1', self.h.turns('10001:private:20002', domain='money_market'))


class ImAuthAndRoutingTests(unittest.TestCase):
    LEGACY = (
        ('GET', '/v1/health'), ('GET', '/healthz'), ('POST', '/v1/messages/parse'), ('POST', '/v1/qidian/batches'),
        ('POST', '/v1/sessions/batch-parse'), ('GET', '/v1/workflows/config'), ('POST', '/v1/workflows/probe'),
        ('POST', '/v1/entities/fuzzy-match'), ('GET', '/v1/entities/es-status'), ('POST', '/v1/downstream/config'),
        ('GET', '/v1/messages'), ('GET', '/v1/files'), ('POST', '/v1/imports/parse-file'), ('POST', '/v1/qidian/drain'),
        ('POST', '/v1/deliveries/drain'), ('DELETE', '/v1/sessions/spot_bond/x'),
    )

    def setUp(self) -> None:
        env = patch.dict(os.environ, {'MSG_RECEIVER_POST_SECRET': 'cq-secret', 'IM_REORDER_WINDOW_MS': '0'})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('MSG_RECEIVER_PUBLIC_ONLY', None)
        auth = SourceAuthRegistry(source_keys={'seat-spot-01': 'spot-seat-token'})
        self.h = ImHarness(self, api_token='pub-token', source_auth=auth)
        self.ev = mock_events('private_reply_inquiry')[0]

    def test_legacy_paths_404_and_options_204(self) -> None:
        for method, path in self.LEGACY:
            with self.subTest(method=method, path=path):
                body = {'x': 1} if method == 'POST' else None
                self.assertEqual(self.h.call(method, path, body, headers={'Authorization': 'Bearer pub-token'})[:2], (404, {'error': 'NOT_FOUND'}))
                self.assertEqual(self.h.call(method, path, body)[:2], (404, {'error': 'NOT_FOUND'}))
                code, _, hdrs = self.h.call('OPTIONS', path, headers={'Origin': 'http://localhost:18180'})
                self.assertEqual((code, hdrs.get('access-control-allow-origin')), (204, 'http://localhost:18180'))

    def test_bearer_signature_and_seat_token(self) -> None:
        self.assertEqual(self.h.post_event(self.ev)[0], 401)
        self.assertEqual(self.h.post_event(self.ev, {'Authorization': 'Bearer spot-seat-token'})[0], 401)
        self.assertEqual(self.h.post_event(self.ev, {'Authorization': 'Bearer wrong'})[0], 401)
        self.assertEqual(self.h.post_event(self.ev, {'X-API-Key': 'pub-token'})[0], 200)
        body = json.dumps(dict(self.ev, message_id='sig-1'), ensure_ascii=False).encode('utf-8')
        sig = 'sha1=' + hmac.new(b'cq-secret', body, hashlib.sha1).hexdigest()
        self.assertEqual(self.h.call('POST', '/v1/messages', body, headers={'X-Signature': sig}, content_type='application/json')[0], 200)
        self.assertEqual(self.h.call('POST', '/v1/messages', body, headers={'X-Signature': 'sha1=' + '0' * 40}, content_type='application/json')[0], 401)
        self.assertEqual(self.h.call('POST', '/v1/files', PNG_1X1, headers={'Authorization': 'Bearer spot-seat-token'})[0], 401)
        self.assertEqual(self.h.call('POST', '/v1/files', PNG_1X1, headers={'Authorization': 'Bearer pub-token'})[0], 200)

    def test_batch_shapes_rejected(self) -> None:
        auth = {'Authorization': 'Bearer pub-token'}
        legacy_single = {'domain': 'spot_bond', 'session_id': 's', 'raw_text': '23国开1 ofr 2.01 2000'}
        self.assertEqual(self.h.post_event({'messages': [legacy_single]}, auth), (422, {'error': 'POST_TYPE_REQUIRED'}))
        self.assertEqual(self.h.post_event({'protocol': 'huaxia.qidian.v1', 'messages': []}, auth), (422, {'error': 'POST_TYPE_REQUIRED'}))
        self.assertEqual(self.h.post_event(legacy_single, auth), (422, {'error': 'POST_TYPE_REQUIRED'}))
        self.assertEqual(self.h.call('POST', '/v1/messages', [self.ev], headers=auth)[:2], (422, {'error': 'JSON_OBJECT_REQUIRED'}))

    def test_internal_routes_only_when_public_only_disabled(self) -> None:
        with patch.dict(os.environ, {'MSG_RECEIVER_PUBLIC_ONLY': '0'}):
            code, obj, _ = self.h.call('GET', '/v1/health', headers={'Authorization': 'Bearer pub-token'})
            self.assertEqual((code, obj.get('status')), (200, 'ok'))
            # 内部模式下 /v1/messages 仍只接受单条 IM 事件
            self.assertEqual(self.h.post_event({'messages': []}, {'Authorization': 'Bearer pub-token'})[0], 422)


class QidianInternalRouteTests(unittest.TestCase):
    """旧企点批次协议只在内部路由 /v1/qidian/batches（MSG_RECEIVER_PUBLIC_ONLY=0）上保留，异步排队不把图片字节写进 dispatch_json。"""

    def setUp(self) -> None:
        env = patch.dict(os.environ, {'MSG_RECEIVER_PUBLIC_ONLY': '0'})
        env.start()
        self.addCleanup(env.stop)
        auth = SourceAuthRegistry(source_keys={'seat-spot-01': 'spot-seat-token'})
        self.h = ImHarness(self, api_token='admin-token', source_auth=auth)

    def test_async_queue_keeps_image_bytes_out_of_dispatch_json(self) -> None:
        seat = {'Authorization': 'Bearer spot-seat-token'}
        img = {'status': 'available', 'size_bytes': len(PNG_1X1), 'sha256': hashlib.sha256(PNG_1X1).hexdigest(),
               'data_base64': base64.b64encode(PNG_1X1).decode()}
        batch = {
            'protocol': 'huaxia.qidian.v1', 'source_id': 'seat-spot-01', 'batch_id': 'e' * 32,
            'status': {'client_running': True, 'logged_in': True, 'online': True, 'account_id': 'trader-01',
                       'capture_status': 'ready', 'observed_at': '2026-12-09T02:00:00Z'},
            'messages': [{
                'message_id': 'q-img', 'conversation_id': 'peer-1', 'source_account_id': '我方交易员', 'sender_id': 'peer-1',
                'message_direction': 'received', 'message_time': '2026-12-09T09:00:00+08:00', 'raw_text': '',
                'source_text_complete': True, 'domain': 'spot_bond', 'content_type': 'image', 'original_images': [img],
            }],
        }
        code, obj, _ = self.h.call('POST', '/v1/qidian/batches?mode=async', batch, headers=seat)
        self.assertEqual((code, obj.get('queued_messages')), (200, 1))
        db_path = Path(self.h.tmp.name) / 'im.sqlite3'
        with sqlite3.connect(db_path) as conn:
            disp = conn.execute("SELECT dispatch_json FROM hx_qidian_messages WHERE message_id='q-img'").fetchone()[0]
            self.assertNotIn('data_base64', disp)
            self.assertIn('image_ref', disp)
        captured: list = []
        orig_parse = self.h.hub.parse_message

        def _spy(payload):
            captured.append(copy.deepcopy(payload.get('original_images')))
            return orig_parse(payload)

        with patch.object(self.h.hub, 'parse_message', side_effect=_spy):
            self.assertEqual(self.h.hub.drain_async_queues(max_items=5)['parsed'], 1)
        self.assertEqual(base64.b64decode(captured[0][0]['data_base64']), PNG_1X1)


if __name__ == '__main__':
    unittest.main()
