"""生成外部 IM 采集端（go-cqhttp / OneBot v11 风格）单条消息事件的 mock 数据。"""
import base64, json, struct, zlib
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(r'c:\Users\anlin\Desktop\盈米\蜂鸟项目\华夏理财')
OUT = ROOT / 'datasets' / 'im_events'
(OUT / 'files').mkdir(parents=True, exist_ok=True)
CST = timezone(timedelta(hours=8))
T0 = int(datetime(2026, 12, 10, 9, 30, tzinfo=CST).timestamp())


def png_1x1() -> bytes:
    def chunk(t, d):
        return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xffffffff)
    raw = b'\x00\xff\xff\xff'
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0)) + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b'')


(OUT / 'files' / 'quote.png').write_bytes(png_1x1())
(OUT / 'files' / 'term_sheet.pdf').write_bytes(b'%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n')
(OUT / 'files' / 'voice.amr').write_bytes(b'#!AMR\n' + bytes(range(64)))

SELF = '10001'
BROKER = '20002'
GROUP = '30003'
BATCH_TEXT = (ROOT / 'datasets' / 'im_events' / 'batch_quote_message.txt').read_text(encoding='utf-8').strip()


def ev(mid, seq, sec, *, user, segs, mtype='private', target=None, group=None, nick=None, post='message', **extra):
    e = {
        'post_type': post, 'message_type': mtype, 'sub_type': 'friend' if mtype == 'private' else 'normal',
        'time': T0 + sec, 'self_id': SELF, 'message_id': mid, 'message_seq': seq, 'user_id': user,
        'sender': {'user_id': user, 'nickname': nick or ('我方交易员' if user == SELF else '国利-张三')},
        'message': segs,
    }
    if target:
        e['target_id'] = target
    if group:
        e['group_id'] = group
        e['group_name'] = '信用债报价群'
    e.update(extra)
    return e


def text(t):
    return {'type': 'text', 'data': {'text': t}}


scenarios = {
    'private_reply_inquiry': {
        'desc': '私聊：经纪商发双边行情，我方引用回复“2.04 出 3000”（新建 ofr 询价，锚点取被引报价）',
        'events': [
            ev('p-001', 1, 0, user=BROKER, segs=[text('240210 24国开10 2.05/2.03 5000/5000')], domain='spot_bond'),
            ev('p-002', 2, 60, user=SELF, target=BROKER, segs=[{'type': 'reply', 'data': {'id': 'p-001'}}, text('2.04 出 3000')], domain='spot_bond'),
        ],
    },
    'private_sent_missing_target': {
        'desc': '私聊我方发出缺 target_id → 422 TARGET_ID_REQUIRED',
        'events': [ev('p-x01', 1, 0, user=SELF, segs=[text('24国开10 2.04 出')])],
    },
    'group_multi_members': {
        'desc': '群聊：两名成员先后报价，与私聊会话隔离',
        'events': [
            ev('g-001', 1, 0, user='40004', mtype='group', group=GROUP, nick='平安-李四', segs=[text('230205 23国开05 2.10/2.08 3000/2000')]),
            ev('g-002', 2, 30, user='40005', mtype='group', group=GROUP, nick='中信-王五', segs=[text('24国开10 2.06 bid 1000')]),
        ],
    },
    'out_of_order_within_window': {
        'desc': '同会话 seq=2 先到、seq=1 后到（在重排窗口内）→ 消费顺序 1,2',
        'events': [
            ev('o-002', 2, 10, user=SELF, target=BROKER, segs=[{'type': 'reply', 'data': {'id': 'o-001'}}, text('2.04 出 3000')]),
            ev('o-001', 1, 0, user=BROKER, segs=[text('240210 24国开10 2.05/2.03 5000/5000')]),
        ],
    },
    'cq_code_string': {
        'desc': 'CQ 码字符串消息（含转义与引用段）',
        'events': [
            ev('c-001', 1, 0, user=BROKER, segs='230205 23国开05 2.10/2.08 3000/2000'),
            ev('c-002', 2, 20, user=SELF, target=BROKER, segs='[CQ:reply,id=c-001]2.09 出 2000 &#91;急&#93;'),
        ],
    },
    'image_quote': {
        'desc': '先 POST /v1/files 上传图片，再发引用该 file_id 的图片消息',
        'files': [{'path': 'files/quote.png', 'type': 'image', 'name': 'quote.png'}],
        'events': [ev('i-001', 1, 0, user=BROKER, segs=[{'type': 'image', 'data': {'file': '{{file:quote.png}}'}}])],
    },
    'attachments_not_parsed': {
        'desc': '文件/语音附件：带文字时只解析文字 + ATTACHMENT_NOT_PARSED；纯附件 → ATTACHMENT_ONLY',
        'files': [{'path': 'files/term_sheet.pdf', 'type': 'file', 'name': 'term_sheet.pdf'}, {'path': 'files/voice.amr', 'type': 'record', 'name': 'voice.amr'}],
        'events': [
            ev('a-001', 1, 0, user=BROKER, segs=[text('24国开10 2.05 bid 5000'), {'type': 'file', 'data': {'file': '{{file:term_sheet.pdf}}', 'name': 'term_sheet.pdf'}}]),
            ev('a-002', 2, 10, user=BROKER, segs=[{'type': 'record', 'data': {'file': '{{file:voice.amr}}'}}]),
        ],
    },
    'meta_event_heartbeat': {
        'desc': 'go-cqhttp 心跳 meta_event → 200 ignored，不入队（服务没有单独心跳接口）',
        'events': [{'post_type': 'meta_event', 'meta_event_type': 'heartbeat', 'time': T0, 'self_id': SELF, 'status': {'online': True}, 'interval': 5000}],
    },
    'batch_quote_message': {
        'desc': '一条消息里 25 只券的批量行情（不是文件）→ 25 条报价 + 批量报价下游 25 条',
        'events': [ev('b-001', 1, 0, user=BROKER, segs=[text(BATCH_TEXT)], domain='spot_bond')],
        'expect_quote_count': 25,
    },
}

(OUT / 'mock_events.json').write_text(json.dumps({
    'protocol_note': '外部 IM 采集端单条消息事件（go-cqhttp / OneBot v11 风格），每个事件一个 POST /v1/messages；{{file:NAME}} 需替换为 POST /v1/files 返回的 file_id',
    'self_id': SELF,
    'scenarios': scenarios,
}, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')
print('ok', len(scenarios))
