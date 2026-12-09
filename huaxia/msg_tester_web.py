#!/usr/bin/env python3
"""华夏理财（现券 + 资金）前后端手工验证对话与逐条实时解析工作台服务 (msg_tester_web)。

架构契约：
1. 本服务仅负责前端 2026 Aurora Glass 可视化工作台、4列语料模板（消息角色、我方、对方、消息内容）生成与解析、
   分场景原始演示语料下发（不含任何预置解析结果），以及现券三路下游接口本地回调观测。
2. 页面期间的所有单条/逐条演示/导入消息解析请求，100% 实时通过 HTTP 调用独立后台服务 `msg_receiver`，
   由 `msg_receiver` 实时请求远端 Dify 1.18 工作流或实时编译执行 Dify 1.18 YAML DSL 节点（零预置 Mock 数据）。
3. 支持通过 `msg_tester_web.env` 与页面「⚙️ 工作流配置」灵活配置连接地址、默认步进延时及不同 Dify 工作流。
"""
from __future__ import annotations

import argparse
from collections import deque
import csv
import http.server
import io
import json
import logging
import os
from pathlib import Path
import re
import signal
import socketserver
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from huaxia.msg_receiver_service import load_env_file
from scripts.export_excel_results import Workbook

UI_HTML_PATH = Path(__file__).with_name('tester_ui.html')
XLSX_NS = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}

TEMPLATE_SAMPLE_ROWS = [
    {
        'role': '我方',
        'our_party': '我方交易员',
        'counterparty': '平安信用债',
        'content': '4.4411Y+NY  242580011.IB  25工行永续债01BC  2.2575*/2.2575*  --*/1000*+4000*  AAA/AAA  平安  中债  2.2306/2.5074',
    },
    {
        'role': '我方',
        'our_party': '我方交易员',
        'counterparty': '平安信用债',
        'content': '我要收券，实际bid 2.255，询ofr 2.26 2000万',
    },
    {
        'role': '对方',
        'our_party': '我方交易员',
        'counterparty': '平安信用债',
        'content': '暂时坚持2575了',
    },
    {
        'role': '我方',
        'our_party': '我方交易员',
        'counterparty': '平安信用债',
        'content': '二永有什么ofr吗',
    },
    {
        'role': '对方',
        'our_party': '我方交易员',
        'counterparty': '平安信用债',
        'content': '4.54Y+5Y  232580016.IB  25农行二级资本债01A(BC)  AAA  2.16*/2.16  1000/1000*+3000*  中债估值:2.1348',
    },
    {
        'role': '对方',
        'our_party': '我方交易员',
        'counterparty': '平安信用债',
        'content': '4.48Y+N  242580017.IB  25农行永续债01BC  AAA  2.27*/2.265*  --/5000  中债估值:2.2327',
    },
    {
        'role': '我方',
        'our_party': '我方交易员',
        'counterparty': '平安信用债',
        'content': '25农行永续债01BC 27有出吗',
    },
    {
        'role': '对方',
        'our_party': '我方交易员',
        'counterparty': '平安信用债',
        'content': '4.44Y+N  242580011.IB  25工行永续债01BC  AAA  2.26/2.2575*  --/1000  中债估值:2.2306\n\n2.26 给你 2k',
    },
    {
        'role': '我方',
        'our_party': '我方交易员',
        'counterparty': '平安信用债',
        'content': '给我吧',
    },
    {
        'role': '对方',
        'our_party': '我方交易员',
        'counterparty': '平安信用债',
        'content': 'done',
    },
    {
        'role': '对方',
        'our_party': '我方交易员',
        'counterparty': '平安信用债',
        'content': '【平安】1) 4.44Y + N  242580011  25工行永续债01BC  2.26行权  2000  12.04+0 信银理财 出给 中国理财',
    },
]


def build_template_xlsx_bytes() -> bytes:
    wb = Workbook('会话语料批量导入模板')
    wb.sheet(
        '会话导入语料',
        [
            ('role', '消息角色'),
            ('our_party', '我方'),
            ('counterparty', '对方'),
            ('content', '消息内容'),
        ],
        TEMPLATE_SAMPLE_ROWS,
        note='请从数据行起按对话先后顺序填写：消息角色（填“我方”或“对方”）、我方名称、对方名称、消息内容。同一对（我方+对方）将作为同一会话上下文逐条串行解析。',
        source='标准4列导入模板：消息角色 / 我方 / 对方 / 消息内容',
        freeze=4,
    )
    with tempfile.TemporaryDirectory(prefix='hx-tpl-') as td:
        tmp_path = Path(td) / 'template.xlsx'
        wb.save(tmp_path)
        return tmp_path.read_bytes()


def build_template_csv_bytes() -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(['消息角色', '我方', '对方', '消息内容'])
    for r in TEMPLATE_SAMPLE_ROWS:
        writer.writerow([r['role'], r['our_party'], r['counterparty'], r['content']])
    return ('\ufeff' + buf.getvalue()).encode('utf-8')


def _col_index_from_ref(cell_ref: str) -> int:
    letters = re.sub(r'\d+', '', cell_ref).upper()
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord('A') + 1)
    return max(0, idx - 1)


def _rows_to_batch_messages(raw_rows: list[list[str]]) -> list[dict]:
    """将 4 列原始行（消息角色、我方、对方、消息内容）清洗转换为有序原始消息列表。"""
    cleaned_rows = []
    for row in raw_rows:
        cols = [str(c or '').strip() for c in row]
        if not any(cols):
            continue
        c0 = cols[0].splitlines()[0].strip() if cols else ''
        if (
            c0 in ('消息角色', 'role', 'message_role')
            or '标准4列导入模板' in c0
            or '会话语料批量导入模板' in c0
            or c0.startswith('请从数据行起')
        ):
            continue
        if len(cols) < 4:
            if len(cols) == 2:
                cols = [cols[0], '我方交易员', '对手方', cols[1]]
            else:
                continue
        role_val, our_val, peer_val, content_val = cols[0], cols[1], cols[2], '\n'.join(cols[3:]).strip()
        if not content_val:
            continue
        our_p = our_val or '我方交易员'
        peer_p = peer_val or '对手方'
        cleaned_rows.append({
            'role': role_val or '我方',
            'our_party': our_p,
            'counterparty': peer_p,
            'session_id': f'{our_p}-{peer_p}',
            'raw_text': content_val,
        })
    if not cleaned_rows:
        raise ValueError('未识别到有效语料行，请确认包含 4 列：消息角色、我方、对方、消息内容')
    return cleaned_rows


MAX_XLSX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024


def parse_four_column_xlsx(raw_bytes: bytes) -> list[dict]:
    if len(raw_bytes) > MAX_XLSX_UNCOMPRESSED_BYTES:
        raise ValueError('XLSX_ZIP_SIZE_LIMIT_EXCEEDED')
    budget_used = 0

    def _read_bounded(zf: zipfile.ZipFile, entry_name: str) -> bytes:
        nonlocal budget_used
        info = zf.getinfo(entry_name)
        if info.file_size > MAX_XLSX_UNCOMPRESSED_BYTES or (budget_used + info.file_size) > MAX_XLSX_UNCOMPRESSED_BYTES:
            raise ValueError('XLSX_ZIP_SIZE_LIMIT_EXCEEDED')
        rem = MAX_XLSX_UNCOMPRESSED_BYTES - budget_used
        with zf.open(info) as fp:
            data = fp.read(rem + 1)
        if len(data) > rem:
            raise ValueError('XLSX_ZIP_SIZE_LIMIT_EXCEEDED')
        budget_used += len(data)
        return data

    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        total_declared = sum(zi.file_size for zi in zf.infolist() if not zi.is_dir())
        if total_declared > MAX_XLSX_UNCOMPRESSED_BYTES:
            raise ValueError('XLSX_ZIP_SIZE_LIMIT_EXCEEDED')
        wb = ET.fromstring(_read_bounded(zf, 'xl/workbook.xml'))
        rels = {
            el.attrib['Id']: el.attrib['Target']
            for el in ET.fromstring(_read_bounded(zf, 'xl/_rels/workbook.xml.rels'))
            if 'Id' in el.attrib and 'Target' in el.attrib
        }
        sst: list[str] = []
        if 'xl/sharedStrings.xml' in zf.namelist():
            for si in ET.fromstring(_read_bounded(zf, 'xl/sharedStrings.xml')).findall('m:si', XLSX_NS):
                sst.append(''.join(t.text or '' for t in si.findall('.//m:t', XLSX_NS)))
        first_sheet = wb.find('.//m:sheet', XLSX_NS)
        if first_sheet is None:
            raise ValueError('XLSX_NO_WORKSHEET')
        rid = first_sheet.attrib.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id') or ''
        if rid not in rels:
            raise ValueError('XLSX_WORKSHEET_REL_NOT_FOUND')
        target = rels[rid].lstrip('/')
        sheet_entry = target if target.startswith('xl/') else f'xl/{target}'
        root = ET.fromstring(_read_bounded(zf, sheet_entry))
        matrix: list[list[str]] = []
        for r in root.findall('.//m:sheetData/m:row', XLSX_NS):
            row_cells: dict[int, str] = {}
            for c in r.findall('m:c', XLSX_NS):
                col_idx = _col_index_from_ref(c.attrib.get('r', 'A1'))
                t = c.attrib.get('t')
                if t == 's':
                    raw_s_idx = (c.findtext('m:v', '', XLSX_NS) or '').strip()
                    if not raw_s_idx:
                        val = ''
                    else:
                        try:
                            s_idx = int(raw_s_idx)
                        except ValueError:
                            raise ValueError('XLSX_SHARED_STRING_INDEX_INVALID') from None
                        if not (0 <= s_idx < len(sst)):
                            raise ValueError('XLSX_SHARED_STRING_INDEX_OUT_OF_RANGE')
                        val = sst[s_idx]
                elif t == 'inlineStr':
                    val = ''.join(x.text or '' for x in c.findall('.//m:t', XLSX_NS))
                else:
                    val = c.findtext('m:v', '', XLSX_NS)
                row_cells[col_idx] = val
            if row_cells:
                max_c = max(row_cells)
                matrix.append([row_cells.get(i, '') for i in range(max_c + 1)])
    return _rows_to_batch_messages(matrix)


def parse_four_column_text(raw_text: str) -> list[dict]:
    s = raw_text.lstrip('\ufeff').strip()
    if not s:
        raise ValueError('EMPTY_IMPORT_TEXT')
    first_line = s.splitlines()[0]
    delimiter = '\t' if '\t' in first_line else ','
    reader = csv.reader(io.StringIO(s), delimiter=delimiter)
    return _rows_to_batch_messages(list(reader))


def decode_uploaded_messages(filename: str, raw: bytes) -> list[dict]:
    if filename.lower().endswith('.xlsx') or raw[:4] == b'PK\x03\x04':
        return parse_four_column_xlsx(raw)
    text = None
    for enc in ('utf-8-sig', 'gb18030', 'utf-8'):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError('无法解码导入文件，请使用 UTF-8 或 GBK 编码的 CSV 或标准 XLSX')
    return parse_four_column_text(text)


def build_preset_catalog() -> list[dict]:
    """构建现券（3个示例）与资金（3个示例）真实原始对话语料目录（仅含原始文本，零预置解析结果）。"""
    c2_text = (
        'ofr: 1.59Y+2Y 256250.SH 24湖产06 中债1.7705 AAA/AAA 1.72*出2200 '
        '2.74Y 281148.SH 25松阳01 中债2.0732 AA/-- 2.03*出3000 '
        '2.92Y 281580.SH 26西创K1 中债1.9587 AA/-- 1.93*出4000 '
        '2.96Y+2Y 282071.SH 26环湖01 中债2.0613 AA/-- 2.03*出5000 '
        '2.96Y+2Y 282101.SH 26长国02 中债2.0113 AAA/-- 2.03*出5000 '
        '2.97Y 282171.SH 26衢产Z1 中债2.0152 AAA/-- 1.98*出4000 '
        '4.34Y 259439.SH 25芜控03 中债2.1137 AAA/-- 2.06*出4000 '
        '4.96Y 282131.SH 26湖城02 中债2.1973 AAA/AAA 2.15*出5000 '
        '5Y 520003.SZ 26锡科K2 中债0 AA+/-- 2.13*出5000'
    )
    msg_file = ROOT / 'datasets/spot_bond/messages.jsonl'
    c7_text = c2_text
    if msg_file.is_file():
        for ln in msg_file.read_text(encoding='utf-8').splitlines():
            if '"source_cell": "C7"' in ln and '"批量语料"' in ln:
                c7_text = json.loads(ln)['raw_text']
                break

    def _mk_msgs(our_p: str, peer_p: str, pairs: list[tuple[str, str]]) -> list[dict]:
        return [
            {
                'role': role,
                'our_party': our_p,
                'counterparty': peer_p,
                'session_id': f'{our_p}-{peer_p}',
                'raw_text': txt,
            }
            for role, txt in pairs
        ]

    return [
        # ==================== 现券场景 (spot_bond) 4 个真实演示案例 ====================
        {
            'preset_id': 'fuzzy_eryong',
            'domain': 'spot_bond',
            'label': '① 模糊询价二永 → 多候选成交',
            'description': '单券对峙后发起品种级模糊询价(sfi-xxxx)，对手贴农行二永多候选报价，挑券议价并生成正式成交单五要素',
            'our_party': '我方交易员',
            'counterparty': '平安信用债',
            'messages': _mk_msgs(
                '我方交易员',
                '平安信用债',
                [
                    ('我方', TEMPLATE_SAMPLE_ROWS[0]['content']),
                    ('我方', '2.26出吗'),
                    ('对方', TEMPLATE_SAMPLE_ROWS[2]['content']),
                    ('我方', TEMPLATE_SAMPLE_ROWS[3]['content']),
                    ('对方', TEMPLATE_SAMPLE_ROWS[4]['content']),
                    ('对方', TEMPLATE_SAMPLE_ROWS[5]['content']),
                    ('我方', TEMPLATE_SAMPLE_ROWS[6]['content']),
                    ('对方', TEMPLATE_SAMPLE_ROWS[7]['content']),
                    ('我方', TEMPLATE_SAMPLE_ROWS[8]['content']),
                    ('对方', TEMPLATE_SAMPLE_ROWS[9]['content']),
                    ('对方', TEMPLATE_SAMPLE_ROWS[10]['content']),
                ],
            ),
        },
        {
            'preset_id': 'bid_ask_ofr_highlight',
            'domain': 'spot_bond',
            'label': '② 收券 Bid 2.55 询 Ofr 2.60 高亮',
            'description': '我方收券实际 Bid 2.55 询 Ofr 2.60 目标侧高亮，非标尾数 57 还原改价并触发成交接口推送',
            'our_party': '我方交易员',
            'counterparty': '国利信用债',
            'messages': _mk_msgs(
                '我方交易员',
                '国利信用债',
                [
                    ('对方', '3.50Y+N 242580034.IB 25成都银行永续债01 AAA --/2.60* --/3000 中债估值:2.5680 【国利】'),
                    ('我方', '25成都银行永续债01 我要收券，实际bid 2.55，询ofr 2.60 2000万'),
                    ('对方', '2.57最低了，2000可以给'),
                    ('我方', '57给我吧'),
                    ('对方', '【国利】1) 3.50Y+N 242580034.IB 25成都银行永续债01 2.57行权 2000 12.08+0 招银理财 出给 中国理财'),
                ],
            ),
        },
        {
            'preset_id': 'batch_quotes_25',
            'domain': 'spot_bond',
            'label': '③ 批量私域报价(9+25只) + 单券成交',
            'description': '批量解析多段紧凑私域行情并推送批量报价接口，随后点选 25共享01 单券议价至口头 done',
            'our_party': '我方交易员',
            'counterparty': '上田信用债',
            'messages': _mk_msgs(
                '我方交易员',
                '上田信用债',
                [
                    ('对方', c2_text),
                    ('对方', c7_text),
                    ('我方', '25共享01 10有出吗，要2k'),
                    ('对方', '2.09可以给2000'),
                    ('我方', '给我吧'),
                    ('对方', 'done'),
                ],
            ),
        },
        # ==================== 资金场景 (money_market) 3 个真实演示案例 ====================
        {
            'preset_id': 'money_repo_flow',
            'domain': 'money_market',
            'label': '① 正回购询价 → 改利率改量改本方户',
            'description': '对手发7D分级起点行情，本方发起正回购六要素询价，连续经历改利率、减量、增量与更正本方账户',
            'our_party': '华夏资金交易员',
            'counterparty': '股份行资金台',
            'messages': _mk_msgs(
                '华夏资金交易员',
                '股份行资金台',
                [
                    ('对方', '7d 1.58 单笔5k起，1.57 单笔1亿起 押AAA存单或利率'),
                    ('我方', '青禾稳健19号借7D，6200万，1.57%，发海岳信托锦程8号。'),
                    ('对方', '上面这笔利率改成1.543%，其他不动。'),
                    ('我方', '这笔金额减到4800万。'),
                    ('我方', '还是这笔，金额再增加650万。'),
                    ('我方', '这笔本方账户改为青禾稳健20号。'),
                ],
            ),
        },
        {
            'preset_id': 'money_dual_inquiry_cancel',
            'domain': 'money_market',
            'label': '② 双单并行(隔夜+7D) → 定向修改与撤单',
            'description': '同一会话内并行发起隔夜正回购与7D逆回购两笔询价，分别按序数/期限精准改量改价，并撤消第一笔隔夜单',
            'our_party': '华夏资金交易员',
            'counterparty': '城商行资金台',
            'messages': _mk_msgs(
                '华夏资金交易员',
                '城商行资金台',
                [
                    ('我方', '第一笔：青禾稳健19号借隔夜8100万，1.49%，发海岳信托锦程8号。'),
                    ('我方', '另起第二笔：青禾稳健19号出7D 2650万，1.56%。'),
                    ('对方', '第一笔隔夜金额改为7950万。'),
                    ('我方', '第二笔7天利率更正为1.552%。'),
                    ('我方', '第一笔隔夜取消，第二笔7天保持。'),
                ],
            ),
        },
        {
            'preset_id': 'money_collateral_check',
            'domain': 'money_market',
            'label': '③ 资金询价 + 押券清单 + 逐券折扣验券',
            'description': '发起信用债质押正回购并提报3只拟押券清单，对手逐券返回通过/不通过与95折/90折结果（绝不误当回购利率）',
            'our_party': '华夏资金交易员',
            'counterparty': '券商资管资金台',
            'messages': _mk_msgs(
                '华夏资金交易员',
                '券商资管资金台',
                [
                    ('我方', '汇盈2号 借7天 1.5亿 1.52% 押信用债，先帮看下券'),
                    ('我方', '券清单\n1105001\n1680102\n102400866'),
                    ('对方', '1105001.IB  11工行01   不通过\n1680102.IB  16鄂科投债  95折 通过'),
                    ('对方', '102400866.IB 24首旅MTN011B 90折 通过'),
                    ('我方', '好，发海岳信托锦程8号'),
                ],
            ),
        },
    ]


def build_presets() -> dict[str, tuple[str, list[dict]]]:
    """兼容旧版内部字典签名 `{preset_id: (domain, messages)}`。"""
    return {item['preset_id']: (item['domain'], item['messages']) for item in build_preset_catalog()}


class MockDownstreamStore:
    """本地测试服务内置的【现券专属】三路下游回调接收观测存储（真实接收来自 msg_receiver 的 HTTP POST）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.by_route: dict[str, deque[dict]] = {
            'inquiry': deque(maxlen=300),
            'deal': deque(maxlen=300),
            'batch_quote': deque(maxlen=300),
        }

    def record(self, route: str, payload: dict) -> dict:
        did = payload.get('delivery_id') or ''
        with self._lock:
            self.by_route.setdefault(route, deque(maxlen=300)).appendleft(payload)
        return {'accepted': True, 'delivery_id': did, 'route': route}

    def snapshot(self) -> dict:
        with self._lock:
            return {
                'counts': {k: len(v) for k, v in self.by_route.items()},
                'by_route': {k: list(v)[:30] for k, v in self.by_route.items()},
            }


class ReceiverGatewayClient:
    """严格通过 HTTP 调用独立后台 msg_receiver 服务的轻量客户端。"""

    def __init__(self, base_url: str, api_key: str | None = None, timeout: int = 120) -> None:
        self.base_url = base_url.rstrip('/')
        self.api_key = (api_key or '').strip() or None
        self.timeout = int(timeout)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        headers = {'Accept': 'application/json'}
        data = None
        if self.api_key:
            headers['Authorization'] = f'Bearer {self.api_key}'
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
            headers['Content-Type'] = 'application/json; charset=utf-8'
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                return resp.status, json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as he:
            raw = he.read().decode('utf-8', errors='replace')
            try:
                return he.code, json.loads(raw)
            except Exception:
                return he.code, {'error': raw or f'HTTP_{he.code}'}

    def call_raw(self, method: str, path: str, raw_bytes: bytes, content_type: str = 'application/octet-stream') -> tuple[int, dict]:
        headers = {'Accept': 'application/json', 'Content-Type': content_type}
        if self.api_key:
            headers['Authorization'] = f'Bearer {self.api_key}'
        req = urllib.request.Request(self.base_url + path, data=raw_bytes, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                return resp.status, json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as he:
            raw = he.read().decode('utf-8', errors='replace')
            try:
                return he.code, json.loads(raw)
            except Exception:
                return he.code, {'error': raw or f'HTTP_{he.code}'}


class TesterWebHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_timeout = 60

    def finish_request(self, request, client_address) -> None:
        request.settimeout(self.request_timeout)
        super().finish_request(request, client_address)


def make_tester_handler(
    gateway: ReceiverGatewayClient,
    mock_ds: MockDownstreamStore,
    presets: dict[str, tuple[str, list[dict]]],
    *,
    preset_catalog: list[dict] | None = None,
    web_config: dict | None = None,
):
    catalog = preset_catalog if preset_catalog is not None else build_preset_catalog()
    ui_cfg = dict(web_config or {})
    ui_cfg.setdefault('default_domain', 'spot_bond')
    ui_cfg.setdefault('demo_step_delay_ms', 2000)
    ui_cfg.setdefault('env_file', '')
    ui_cfg.setdefault('auto_bind_spot_downstream', True)

    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = 'HuaxiaMsgTesterWeb/1.18'
        sys_version = ''

        def log_message(self, fmt, *args):
            return

        def _send_bytes(self, code: int, content_type: str, data: bytes, extra_headers: dict | None = None) -> None:
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, code: int, obj: dict) -> None:
            self._send_bytes(
                code,
                'application/json; charset=utf-8',
                json.dumps(obj, ensure_ascii=False).encode('utf-8'),
            )

        def _read_bytes(self) -> bytes:
            try:
                length = int(self.headers.get('Content-Length') or '0')
            except ValueError:
                return b''
            if length <= 0 or length > 160 * 1024 * 1024:
                return b''
            return self.rfile.read(length)

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path in ('/', '/index.html'):
                return self._send_bytes(200, 'text/html; charset=utf-8', UI_HTML_PATH.read_bytes())
            if path == '/api/template.xlsx':
                return self._send_bytes(
                    200,
                    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    build_template_xlsx_bytes(),
                    {'Content-Disposition': 'attachment; filename="huaxia_chat_import_template.xlsx"'},
                )
            if path == '/api/template.csv':
                return self._send_bytes(
                    200,
                    'text/csv; charset=utf-8',
                    build_template_csv_bytes(),
                    {'Content-Disposition': 'attachment; filename="huaxia_chat_import_template.csv"'},
                )
            if path == '/api/meta':
                return self._send_json(200, {
                    'status': 'ok',
                    'service': 'msg_tester_web',
                    'receiver_url': gateway.base_url,
                    'tester_config': ui_cfg,
                })
            if path == '/api/presets':
                dom_filter = ((qs.get('domain') or [''])[0]).strip().lower()
                items = [p for p in catalog if not dom_filter or p['domain'] == dom_filter]
                return self._send_json(200, {'presets': items})
            if path == '/api/workflows/config':
                try:
                    code, wf_cfg = gateway.call('GET', '/v1/workflows/config')
                except Exception as exc:
                    code, wf_cfg = 503, {'error': str(exc)}
                return self._send_json(code, {
                    'tester_web_config': {
                        'receiver_url': gateway.base_url,
                        **ui_cfg,
                    },
                    'receiver_workflows': wf_cfg,
                })
            if path == '/api/health':
                ds_snap = mock_ds.snapshot()
                try:
                    code, rec_health = gateway.call('GET', '/healthz')
                    if (
                        code == 200
                        and isinstance(rec_health, dict)
                        and rec_health.get('status') == 'ok'
                        and ui_cfg.get('auto_bind_spot_downstream')
                    ):
                        ds_info = rec_health.get('downstream') if isinstance(rec_health.get('downstream'), dict) else {}
                        ep = rec_health.get('spot_downstream_endpoints') or ds_info.get('endpoints') or {}
                        if isinstance(ep, dict) and not any(ep.get(k) for k in ('inquiry', 'deal', 'batch_quote')):
                            srv_host, srv_port = self.server.server_address[:2]
                            cb_host = '127.0.0.1' if srv_host in ('0.0.0.0', '::', '') else srv_host
                            cb_base = f'http://{cb_host}:{srv_port}/mock-downstream/v1'
                            b_code, b_resp = gateway.call('POST', '/v1/downstream/config', {
                                'inquiry_url': f'{cb_base}/inquiry',
                                'deal_url': f'{cb_base}/deal',
                                'batch_quote_url': f'{cb_base}/batch-quote',
                            })
                            if b_code == 200 and isinstance(b_resp, dict) and isinstance(b_resp.get('endpoints'), dict):
                                if isinstance(rec_health.get('downstream'), dict):
                                    rec_health['downstream']['endpoints'] = b_resp['endpoints']
                except Exception as exc:
                    code, rec_health = 503, {'status': 'offline', 'error': str(exc)}
                return self._send_json(200, {
                    'tester_web': 'ok',
                    'receiver_url': gateway.base_url,
                    'receiver_http': code,
                    'receiver': rec_health,
                    'tester_config': ui_cfg,
                    'mock_downstream_counts': ds_snap['counts'],
                })
            if path == '/api/mock-downstream/records':
                return self._send_json(200, mock_ds.snapshot())
            if path == '/api/es/status':
                preview = urllib.parse.quote(str((qs.get('preview') or ['12'])[0]), safe='')
                try:
                    code, res = gateway.call('GET', f'/v1/entities/es-status?preview={preview}')
                except Exception as exc:
                    code, res = 503, {'error': str(exc)}
                return self._send_json(code, res)
            if path.startswith('/api/es/sample/'):
                kind = path[len('/api/es/sample/'):].strip().lower()
                if kind in ('bond', 'org', 'plan', 'prod'):
                    fname = f'hx_yingmi_{kind}_es_sync_20261208.txt'
                    sample_p = ROOT / 'datasets' / 'es_sync_samples' / fname
                    if sample_p.is_file():
                        return self._send_bytes(
                            200,
                            'text/plain; charset=utf-8',
                            sample_p.read_bytes(),
                            {'Content-Disposition': f'attachment; filename="{fname}"'},
                        )
                return self._send_json(404, {'error': 'SAMPLE_NOT_FOUND'})
            if path.startswith('/api/sessions/'):
                suffix = path[len('/api'):]
                code, res = gateway.call('GET', '/v1' + suffix)
                return self._send_json(code, res)
            return self._send_json(404, {'error': 'NOT_FOUND'})

        def do_POST(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            raw = self._read_bytes()

            # 【现券专属】三路下游接口真实 HTTP 接收回调端点（供独立 msg_receiver 推送调用）
            if path in ('/mock-downstream/v1/inquiry', '/mock-downstream/v1/deal', '/mock-downstream/v1/batch-quote'):
                route = path.rsplit('/', 1)[-1].replace('-', '_')
                payload = json.loads(raw.decode('utf-8')) if raw else {}
                ack = mock_ds.record(route, payload)
                return self._send_json(200, ack)

            try:
                if path == '/api/messages/parse':
                    body = json.loads(raw.decode('utf-8'))
                    code, res = gateway.call('POST', '/v1/messages/parse', body)
                    return self._send_json(code, res)

                if path == '/api/sessions/reset':
                    body = json.loads(raw.decode('utf-8'))
                    code, res = gateway.call('POST', '/v1/sessions/reset', body)
                    return self._send_json(code, res)

                if path == '/api/workflows/config':
                    body = json.loads(raw.decode('utf-8'))
                    if 'demo_step_delay_ms' in body and body['demo_step_delay_ms'] is not None:
                        ui_cfg['demo_step_delay_ms'] = max(0, min(5000, int(body['demo_step_delay_ms'])))
                    code, res = gateway.call('POST', '/v1/workflows/config', body)
                    return self._send_json(code, {'tester_web_config': ui_cfg, 'receiver_workflows': res})

                if path == '/api/workflows/probe':
                    body = json.loads(raw.decode('utf-8'))
                    code, res = gateway.call('POST', '/v1/workflows/probe', body)
                    return self._send_json(code, res)

                if path == '/api/es/fuzzy-match':
                    body = json.loads(raw.decode('utf-8'))
                    code, res = gateway.call('POST', '/v1/entities/fuzzy-match', body)
                    return self._send_json(code, res)

                if path == '/api/es/sync':
                    body = json.loads(raw.decode('utf-8')) if raw else {}
                    code, res = gateway.call('POST', '/v1/entities/es-sync', body)
                    return self._send_json(code, res)

                if path == '/api/es/sync-upload':
                    fname = urllib.parse.quote((qs.get('filename') or ['upload.zip'])[0], safe='')
                    rep = urllib.parse.quote((qs.get('replace_type') or ['1'])[0], safe='')
                    extra_q = ''
                    if 'ok_present' in qs:
                        ok_p = urllib.parse.quote((qs.get('ok_present') or ['0'])[0], safe='')
                        extra_q += f'&ok_present={ok_p}'
                    if 'push_remote' in qs:
                        push_p = urllib.parse.quote((qs.get('push_remote') or ['1'])[0], safe='')
                        extra_q += f'&push_remote={push_p}'
                    code, res = gateway.call_raw('POST', f'/v1/entities/es-sync-upload?filename={fname}&replace_type={rep}{extra_q}', raw)
                    return self._send_json(code, res)

                if path == '/api/es/config':
                    body = json.loads(raw.decode('utf-8'))
                    code, res = gateway.call('POST', '/v1/entities/es-config', body)
                    return self._send_json(code, res)

                # 仅拆解 4 列导入文件/文本为原始消息序列（供前端逐条发送实时调用 Dify 解析）
                if path == '/api/parse-import-text':
                    body = json.loads(raw.decode('utf-8'))
                    msgs = parse_four_column_text(body.get('text') or '')
                    return self._send_json(200, {'messages': msgs, 'count': len(msgs)})

                if path == '/api/parse-import-file':
                    fname = (qs.get('filename') or [''])[0]
                    msgs = decode_uploaded_messages(fname, raw)
                    return self._send_json(200, {'messages': msgs, 'count': len(msgs)})

                # 保留兼容后端批量顺序解析接口
                if path == '/api/import-text':
                    body = json.loads(raw.decode('utf-8'))
                    msgs = parse_four_column_text(body.get('text') or '')
                    code, res = gateway.call('POST', '/v1/sessions/batch-parse', {
                        'domain': body.get('domain') or 'spot_bond',
                        'reset_before': bool(body.get('reset_before', True)),
                        'messages': msgs,
                    })
                    return self._send_json(code, res)

                if path == '/api/import-file':
                    fname = (qs.get('filename') or [''])[0]
                    dom = (qs.get('domain') or ['spot_bond'])[0]
                    reset_before = ((qs.get('reset') or ['1'])[0]) == '1'
                    msgs = decode_uploaded_messages(fname, raw)
                    code, res = gateway.call('POST', '/v1/sessions/batch-parse', {
                        'domain': dom,
                        'reset_before': reset_before,
                        'messages': msgs,
                    })
                    return self._send_json(code, res)

                if path == '/api/presets/run':
                    body = json.loads(raw.decode('utf-8'))
                    pid = body.get('preset_id') or ''
                    if pid not in presets:
                        return self._send_json(404, {'error': f'UNKNOWN_PRESET:{pid}'})
                    dom, msgs = presets[pid]
                    code, res = gateway.call('POST', '/v1/sessions/batch-parse', {
                        'domain': dom,
                        'reset_before': True,
                        'messages': msgs,
                    })
                    return self._send_json(code, {'domain': dom, 'preset_id': pid, 'batch': res})

            except ValueError as ve:
                return self._send_json(422, {'error': str(ve)})
            except Exception as exc:
                return self._send_json(500, {'error': f'{type(exc).__name__}:{exc}'})

            return self._send_json(404, {'error': 'NOT_FOUND'})

    return Handler


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='华夏理财（现券+资金）手工验证页面测试服务 (msg_tester_web)')
    ap.add_argument('--env-file', default=os.environ.get('MSG_TESTER_ENV_FILE', 'msg_tester_web.env'))
    ap.add_argument('--host', default=None)
    ap.add_argument('--port', type=int, default=None)
    ap.add_argument('--receiver-url', default=None)
    ap.add_argument('--receiver-api-key', default=None)
    ap.add_argument('--no-auto-bind-downstream', action='store_true', help='不自动将 msg_receiver 的现券三路下游URL绑定到本测试台回调')
    ap.add_argument('--check-config', action='store_true', help='仅校验配置并输出 JSON 后退出')
    args = ap.parse_args(argv)

    resolved_env = load_env_file(Path(args.env_file))
    host = args.host or os.environ.get('MSG_TESTER_HOST', '127.0.0.1')
    port = args.port if args.port is not None else int(os.environ.get('MSG_TESTER_PORT', '18182'))
    receiver_url = args.receiver_url or os.environ.get('MSG_RECEIVER_URL', 'http://127.0.0.1:18181')
    receiver_api_key = args.receiver_api_key if args.receiver_api_key is not None else os.environ.get('MSG_RECEIVER_API_KEY', '')
    timeout_sec = int(os.environ.get('MSG_RECEIVER_TIMEOUT_SECONDS', '120'))
    default_domain = os.environ.get('DEFAULT_DOMAIN', 'spot_bond').strip().lower()
    if default_domain not in ('spot_bond', 'money_market'):
        default_domain = 'spot_bond'
    step_delay_ms = int(os.environ.get('DEMO_STEP_DELAY_MS', '2000'))
    env_auto_bind = os.environ.get('AUTO_BIND_SPOT_DOWNSTREAM', 'true').strip().lower() not in ('0', 'false', 'no')
    auto_bind = (not args.no_auto_bind_downstream) and env_auto_bind

    web_cfg = {
        'env_file': str(resolved_env) if resolved_env else '',
        'default_domain': default_domain,
        'demo_step_delay_ms': step_delay_ms,
        'auto_bind_spot_downstream': auto_bind,
    }
    if args.check_config:
        print(json.dumps({'event': 'check-config', 'status': 'ok', 'host': host, 'port': port, 'receiver_url': receiver_url, 'config': web_cfg}, ensure_ascii=False))
        return 0

    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s.%(msecs)03d [%(levelname)s] %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
    )
    gateway = ReceiverGatewayClient(receiver_url, api_key=receiver_api_key, timeout=timeout_sec)
    mock_ds = MockDownstreamStore()
    catalog = build_preset_catalog()
    presets = {item['preset_id']: (item['domain'], item['messages']) for item in catalog}

    server = TesterWebHTTPServer(
        (host, port),
        make_tester_handler(gateway, mock_ds, presets, preset_catalog=catalog, web_config=web_cfg),
    )
    actual_host, actual_port = server.server_address
    callback_host = '127.0.0.1' if actual_host in ('0.0.0.0', '::') else actual_host
    callback_base = f'http://{callback_host}:{actual_port}/mock-downstream/v1'

    if auto_bind:
        try:
            code, resp = gateway.call('POST', '/v1/downstream/config', {
                'inquiry_url': f'{callback_base}/inquiry',
                'deal_url': f'{callback_base}/deal',
                'batch_quote_url': f'{callback_base}/batch-quote',
            })
            logging.info('[LIFECYCLE] auto-bound msg_receiver Spot Bond 3 downstream endpoints -> %s (HTTP %s: %s)', callback_base, code, resp)
        except Exception as exc:
            logging.warning('[LIFECYCLE] msg_receiver not yet reachable during startup bind (%s); can start msg_receiver anytime', exc)

    def _on_signal(signum, _frame):
        logging.info('[LIFECYCLE] msg_tester_web stopping (signal=%s)', signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, _on_signal)

    logging.info(
        '[LIFECYCLE] msg_tester_web started on http://%s:%d -> calling backend msg_receiver at %s',
        actual_host,
        actual_port,
        gateway.base_url,
    )
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
