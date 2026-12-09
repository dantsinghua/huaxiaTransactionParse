#!/usr/bin/env python3
"""将《现券语料验证场景.xlsx》全量 7 个工作表提取为结构化现券测试数据集（纯标准库）。

产物目录：datasets/spot_bond/
- source-extract.json：全量7张工作表（二次确认、现券测试场景、case统计、case1.0-0401、case2.0-0410、批量语料、全流程3.0case）无损单元格提取
- cases.jsonl：多轮对话序列用例集（case1.0-0401、case2.0-0410 [兼容别名 case2.0-0401]、全流程3.0case、二次确认拆轮对话）
- messages.jsonl：全量逐消息结构化测试集（保留原表单元格原文 raw_cell_text、纯净对话正文 raw_text、参考测试语料 reference_test_text 与 QA 备注）
- scenarios_and_stats.json：现券测试场景（A001~C004）、case统计（94条分类映射）、二次确认原表对照及批量语料台账
- manifest.json：数据集统计汇总与 SHA256 清单
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_WORKBOOK = ROOT / 'datasets/spot_bond/现券语料验证场景.xlsx'
OUT_DIR = ROOT / 'datasets/spot_bond'
NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
RNS = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
M = {'m': NS}
TZ_SHANGHAI = timezone(timedelta(hours=8))

QA_COMMENT_RE = re.compile(
    r'(?:^|(?<=\s))--\s*(?:[（(]?(?:改价|代码|需要|需|该文字|我方发起|针对|调整|最新测试)|代码换|我方发起成交[:：]?[\s\S]*$).*$',
    re.M,
)
TRAILING_QA_PAREN_RE = re.compile(
    r'[ \t]*[（(](?:需要回复[^）)]*|针对行权的[^）)]*)[）)]\s*$'
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def excel_serial_to_iso(value: str | float | None, fallback_index: int = 0) -> str:
    """Excel 1900 日期序列号（含 Lotus 1-2-3 闰年偏移，基准 1899-12-30）转东八区 ISO 时间。"""
    if value is not None and str(value).strip():
        try:
            serial = float(str(value).strip())
            if 30000 <= serial <= 70000:
                dt = datetime(1899, 12, 30, tzinfo=TZ_SHANGHAI) + timedelta(days=serial)
                # 四舍五入到毫秒，保留同秒内先后顺序
                ms = round(dt.microsecond / 1000) * 1000
                if ms == 1_000_000:
                    dt = dt.replace(microsecond=0) + timedelta(seconds=1)
                else:
                    dt = dt.replace(microsecond=ms)
                return dt.isoformat(timespec='milliseconds' if dt.microsecond else 'seconds')
        except ValueError:
            pass
    base = datetime(2026, 4, 1, 9, 0, 0, tzinfo=TZ_SHANGHAI) + timedelta(seconds=fallback_index * 5)
    return base.isoformat(timespec='seconds')


def extract_workbook(xlsx_path: Path) -> dict:
    raw_bytes = xlsx_path.read_bytes()
    with zipfile.ZipFile(xlsx_path) as zf:
        parts = {name: zf.read(name) for name in zf.namelist()}

    strings = []
    if 'xl/sharedStrings.xml' in parts:
        for si in ET.fromstring(parts['xl/sharedStrings.xml']):
            txt = ''.join(t.text or '' for t in si.findall('.//m:t', M))
            txt = re.sub(r'_x([0-9A-Fa-f]{4})_', lambda m: chr(int(m[1], 16)), txt)
            strings.append(txt)

    wb = ET.fromstring(parts['xl/workbook.xml'])
    rels = {r.get('Id'): r.get('Target') for r in ET.fromstring(parts['xl/_rels/workbook.xml.rels'])}

    sheets = {}
    sheet_order = []
    for sheet in wb.find('m:sheets', M):
        name = sheet.get('name')
        sheet_order.append(name)
        target = rels[sheet.get('{' + RNS + '}id')]
        sp = target.lstrip('/') if target.startswith('/') else posixpath.normpath('xl/' + target)
        root = ET.fromstring(parts[sp])
        merges = [mc.get('ref') for mc in root.findall('m:mergeCells/m:mergeCell', M)]
        rows = []
        for row_el in root.findall('m:sheetData/m:row', M):
            rnum = int(row_el.get('r'))
            cells = {}
            for c in row_el.findall('m:c', M):
                ref = c.get('r')
                ctype = c.get('t')
                if ctype == 's':
                    val = strings[int(c.findtext('m:v', '0', M))]
                elif ctype == 'inlineStr':
                    val = ''.join(x.text or '' for x in c.findall('m:is//m:t', M))
                    val = re.sub(r'_x([0-9A-Fa-f]{4})_', lambda m: chr(int(m[1], 16)), val)
                else:
                    val = c.findtext('m:v', '', M)
                if val != '':
                    cells[ref] = val
            if cells:
                rows.append({'row': rnum, 'cells': cells})
        sheets[name] = {'xml_path': sp, 'merges': merges, 'non_empty_rows': len(rows), 'rows': rows}

    return {
        'workbook_name': xlsx_path.name,
        'workbook_sha256': sha256_bytes(raw_bytes),
        'sheet_order': sheet_order,
        'sheets': sheets,
    }


def split_qa_cell_text(raw_cell_text: str) -> dict:
    """拆分单元格中的『原始语料 / 测试语料 / QA -- 注释』，确保输入纯净且原文零丢失。"""
    text = raw_cell_text or ''
    qa_notes = []

    # 1. 提取明确的 --我方发起成交 多行块或行尾 -- QA 备注
    deal_note_match = re.search(r'\n\s*--我方发起成交[:：]\s*([\s\S]+)$', text)
    reference_deal_text = None
    if deal_note_match:
        reference_deal_text = deal_note_match.group(1).strip()
        qa_notes.append('我方发起成交: ' + reference_deal_text)
        text = text[:deal_note_match.start()]

    def collect_qa(match: re.Match) -> str:
        qa_notes.append(match.group(0).strip().lstrip('-').strip())
        return ''

    text = QA_COMMENT_RE.sub(collect_qa, text)
    paren_match = TRAILING_QA_PAREN_RE.search(text)
    if paren_match:
        qa_notes.append(paren_match.group(0).strip())
        text = text[:paren_match.start()]

    # 2. 拆分 原始语料/原文语料 与 测试语料/测试语句
    orig_match = re.match(
        r'^\s*(?:原始语料|原文语料)\s*[:：]\s*([\s\S]*?)(?:\n+\s*(?:测试语料|测试语句)\s*[:：]\s*([\s\S]*))?$',
        text.strip(),
    )
    reference_test_text = reference_deal_text
    if orig_match:
        orig_part = (orig_match.group(1) or '').strip()
        test_part = (orig_match.group(2) or '').strip() or None
        if test_part:
            test_part = re.sub(r'^试语料[:：]\s*', '', test_part)
            reference_test_text = test_part if not reference_test_text else f'{test_part}\n{reference_test_text}'
        if orig_part in ('', '空') and test_part and not re.search(r'^[《<]?空', test_part):
            clean_text = test_part
        else:
            clean_text = orig_part
    else:
        inline_test = re.split(r'\n+\s*(?:测试语料|测试语句)\s*[:：]\s*', text.strip(), maxsplit=1)
        if len(inline_test) == 2:
            clean_text = inline_test[0].strip()
            reference_test_text = inline_test[1].strip()
        else:
            clean_text = text.strip()

    return {
        'raw_text': clean_text,
        'reference_test_text': reference_test_text,
        'qa_note': ' | '.join(qa_notes) if qa_notes else None,
    }


def parse_case_stats(sheet_data: dict) -> tuple[list[dict], dict[tuple[str, str], dict]]:
    stats_rows = []
    by_key = {}
    current_batch = None
    for item in sheet_data['rows']:
        r = item['row']
        if r == 1:
            continue
        c = item['cells']
        if f'A{r}' in c:
            current_batch = c[f'A{r}'].strip()
        case_no = str(c.get(f'B{r}', '')).strip()
        rec = {
            'source_sheet': 'case统计',
            'source_row': r,
            'batch': current_batch,
            'case_no': case_no,
            'test_status': c.get(f'C{r}', '').strip() or None,
            'issue_reason': c.get(f'D{r}', '').strip() or None,
            'quote_category': c.get(f'E{r}', '').strip() or None,
            'inquiry_category': c.get(f'F{r}', '').strip() or None,
            'deal_category': c.get(f'G{r}', '').strip() or None,
        }
        stats_rows.append(rec)
        if current_batch and case_no:
            by_key[(current_batch, case_no)] = rec
    return stats_rows, by_key


def parse_dialogue_sheet(
    sheet_name: str,
    sheet_data: dict,
    stats_lookup: dict[tuple[str, str], dict],
    batch_alias: str | None = None,
) -> tuple[list[dict], list[dict]]:
    """解析 case1.0-0401、case2.0-0410、全流程3.0case 三个多轮对话工作表。"""
    is_30 = sheet_name == '全流程3.0case'
    msg_col = 'G' if is_30 else 'H'
    time_col = 'F' if is_30 else 'G'

    cases = []
    all_messages = []
    current_case = None
    seen_case_ids = set()

    def start_case(header_row: int, raw_label: str, description: str | None = None):
        nonlocal current_case
        label_clean = re.sub(r'\s+', ' ', raw_label.strip())
        # 提取 case 序号用于关联 case统计
        case_no = None
        if is_30:
            m30 = re.search(r'case3\.0\s+case(\d+)', label_clean, re.I)
            if m30:
                case_no = m30.group(1)
        else:
            m12 = re.search(r'case\s*(\d+)', label_clean, re.I)
            if m12:
                case_no = m12.group(1)

        slug = re.sub(r'[^A-Za-z0-9_.-]+', '_', label_clean).strip('_').lower()
        base_id = f'{sheet_name}::{slug}'
        case_id = base_id
        suffix = 2
        while case_id in seen_case_ids:
            case_id = f'{base_id}_part{suffix}'
            suffix += 1
        seen_case_ids.add(case_id)

        stat = stats_lookup.get((sheet_name, case_no or ''))
        current_case = {
            'case_id': case_id,
            'batch': sheet_name,
            'batch_aliases': [sheet_name] + ([batch_alias] if batch_alias else []),
            'case_label': label_clean,
            'case_no': case_no,
            'description': description.lstrip(':： ').strip() if description else None,
            'header_row': header_row,
            'stats_metadata': stat,
            'messages': [],
        }
        cases.append(current_case)

    for item in sheet_data['rows']:
        r = item['row']
        c = item['cells']
        if not is_30 and r == 1:
            continue
        role = c.get(f'B{r}', '').strip()
        if role not in ('发送', '接收'):
            label = c.get(f'A{r}') or c.get(f'B{r}') or ''
            desc = c.get(f'C{r}')
            if label.strip():
                start_case(r, label, desc)
            continue

        if current_case is None:
            start_case(r, 'case_default')

        raw_cell_text = c.get(f'{msg_col}{r}', '')
        parsed_text = split_qa_cell_text(raw_cell_text)
        step_val = c.get(f'A{r}', str(len(current_case['messages']) + 1)).strip()
        trader_name = c.get(f'C{r}', '').strip() or '本方交易员'
        institution = '华夏理财' if is_30 else (c.get(f'D{r}', '').strip() or '中国')
        peer_type = c.get(f'D{r}' if is_30 else f'E{r}', '').strip() or 'QQ用户'
        peer_name = c.get(f'E{r}' if is_30 else f'F{r}', '').strip() or '对手方'
        serial_raw = c.get(f'{time_col}{r}', '').strip() or None
        direction = 'sent' if role == '发送' else 'received'

        msg_idx = len(current_case['messages']) + 1
        message_id = f'{current_case["case_id"]}::m{msg_idx:03d}_r{r}'
        session_pair = f'{trader_name}-{peer_name}'
        # 全流程3.0case 为完整的连续会话上下文：以 (本方交易员 a1 - 对手方 b1) 为会话单位保持全流程贯通；
        # case1.0 / case2.0 为独立抽样用例，按 case + (a1-b1) 隔离以防重复拷贝用例互相干扰。
        if is_30:
            session_id = f'session::全流程3.0case::{session_pair}'
            conv_id = session_id
        else:
            session_id = f'session::{current_case["case_id"]}::{session_pair}'
            conv_id = f'conv::{current_case["case_id"]}'
        account_id = f'trader::{trader_name}'
        sender_id = account_id if direction == 'sent' else f'peer::{peer_name}'

        msg_record = {
            'message_id': message_id,
            'case_id': current_case['case_id'],
            'batch': sheet_name,
            'batch_aliases': current_case['batch_aliases'],
            'case_label': current_case['case_label'],
            'source_sheet': sheet_name,
            'source_cell': f'{msg_col}{r}',
            'source_row': r,
            'step_no': step_val,
            'session_pair': session_pair,
            'session_id': session_id,
            'conversation_id': conv_id,
            'source_account_id': account_id,
            'sender_id': sender_id,
            'sender_name': trader_name if direction == 'sent' else peer_name,
            'our_trader_name': trader_name,
            'our_institution': institution,
            'counterparty_type': peer_type,
            'counterparty_name': peer_name,
            'role_raw': role,
            'message_direction': direction,
            'excel_time_serial': serial_raw,
            'message_time': excel_serial_to_iso(serial_raw, len(all_messages)),
            'raw_cell_text': raw_cell_text,
            'raw_text': parsed_text['raw_text'],
            'reference_test_text': parsed_text['reference_test_text'],
            'qa_note': parsed_text['qa_note'],
            'content_type': 'text',
            'contains_image_placeholder': bool(re.search(r'\[/pic/[^\]]+\]', raw_cell_text, re.I)),
            'empty_cell': raw_cell_text == '',
        }
        current_case['messages'].append(msg_record)
        all_messages.append(msg_record)

    return cases, all_messages


def parse_double_confirm_sheet(sheet_data: dict) -> tuple[list[dict], list[dict], list[dict]]:
    """解析『二次确认』工作表：既保留原表对照记录，也拆分为多轮可执行对话用例。"""
    raw_records = []
    cases = []
    messages = []
    speaker_re = re.compile(r'^(我方|本方|经纪商回复|经纪商|对方)\s*[:：]\s*', re.M)

    for item in sheet_data['rows']:
        r = item['row']
        if r == 1:
            continue
        c = item['cells']
        seq_no = c.get(f'A{r}', '').strip()
        scene = c.get(f'B{r}', '').strip() or None
        normal_flow = c.get(f'C{r}', '')
        confirm_flow = c.get(f'D{r}', '')
        raw_records.append({
            'source_sheet': '二次确认',
            'source_row': r,
            'seq_no': seq_no,
            'scenario_name': scene,
            'standard_dialogue': normal_flow or None,
            'double_confirm_dialogue': confirm_flow or None,
            'populated': bool(normal_flow or confirm_flow),
        })
        for col, variant, block in [('C', 'standard', normal_flow), ('D', 'double_confirm', confirm_flow)]:
            if not block.strip():
                continue
            case_id = f'二次确认::seq{seq_no}_{variant}'
            conv_id = f'conv::{case_id}'
            matches = list(speaker_re.finditer(block))
            case_msgs = []
            for idx, m in enumerate(matches, 1):
                speaker = m.group(1)
                start = m.end()
                end = matches[idx].start() if idx < len(matches) else len(block)
                utterance = block[start:end].strip()
                direction = 'sent' if speaker in ('我方', '本方') else 'received'
                msg_rec = {
                    'message_id': f'{case_id}::m{idx:03d}_{col}{r}',
                    'case_id': case_id,
                    'batch': '二次确认',
                    'batch_aliases': ['二次确认'],
                    'case_label': f'序号{seq_no}-{variant}',
                    'source_sheet': '二次确认',
                    'source_cell': f'{col}{r}',
                    'source_row': r,
                    'step_no': str(idx),
                    'session_pair': '我方-经纪商',
                    'session_id': f'session::{case_id}::我方-经纪商',
                    'conversation_id': conv_id,
                    'source_account_id': 'trader::我方',
                    'sender_id': 'trader::我方' if direction == 'sent' else 'peer::经纪商',
                    'sender_name': '我方' if direction == 'sent' else '经纪商',
                    'our_trader_name': '我方',
                    'our_institution': '华夏理财',
                    'counterparty_type': '经纪商',
                    'counterparty_name': '经纪商',
                    'role_raw': '发送' if direction == 'sent' else '接收',
                    'message_direction': direction,
                    'excel_time_serial': None,
                    'message_time': excel_serial_to_iso(None, 2000 + len(messages)),
                    'raw_cell_text': block if idx == 1 else f'[{col}{r} 第{idx}轮] {speaker}：{utterance}',
                    'raw_text': utterance,
                    'reference_test_text': None,
                    'qa_note': scene,
                    'content_type': 'text',
                    'contains_image_placeholder': False,
                    'empty_cell': False,
                    'sub_turn_of_cell': True,
                }
                case_msgs.append(msg_rec)
                messages.append(msg_rec)
            cases.append({
                'case_id': case_id,
                'batch': '二次确认',
                'batch_aliases': ['二次确认'],
                'case_label': f'序号{seq_no} ({variant})',
                'case_no': seq_no,
                'description': scene,
                'header_row': r,
                'stats_metadata': None,
                'messages': case_msgs,
            })
    return raw_records, cases, messages


def parse_test_scenarios_sheet(sheet_data: dict) -> tuple[list[dict], list[dict]]:
    """解析『现券测试场景』工作表（A001~C004）。"""
    scenarios = []
    messages = []
    current_group = None
    for item in sheet_data['rows']:
        r = item['row']
        if r == 1:
            continue
        c = item['cells']
        if f'A{r}' in c:
            current_group = c[f'A{r}'].strip()
        code = c.get(f'B{r}', '').strip()
        category = c.get(f'C{r}', '').strip()
        sample = c.get(f'D{r}', '')
        expected_desc = c.get(f'E{r}', '').strip() or None
        status = c.get(f'F{r}', '').strip() or None
        scenarios.append({
            'source_sheet': '现券测试场景',
            'source_row': r,
            'source_cell': f'D{r}',
            'group': current_group,
            'scenario_id': code,
            'scenario_category': category,
            'sample_text': sample,
            'expected_description': expected_desc,
            'test_result': status,
        })
        parsed_text = split_qa_cell_text(sample)
        messages.append({
            'message_id': f'现券测试场景::{code}_D{r}',
            'case_id': f'现券测试场景::{code}',
            'batch': '现券测试场景',
            'batch_aliases': ['现券测试场景'],
            'case_label': f'{code} {category}',
            'source_sheet': '现券测试场景',
            'source_cell': f'D{r}',
            'source_row': r,
            'step_no': '1',
            'session_pair': f'场景验证-{code}',
            'session_id': f'session::现券测试场景::{code}',
            'conversation_id': f'conv::现券测试场景::{code}',
            'source_account_id': 'trader::场景验证',
            'sender_id': 'peer::场景语料',
            'sender_name': '场景语料',
            'our_trader_name': '场景验证',
            'our_institution': '华夏理财',
            'counterparty_type': '经纪商/对手方',
            'counterparty_name': '场景语料',
            'role_raw': '接收',
            'message_direction': 'received',
            'excel_time_serial': None,
            'message_time': excel_serial_to_iso(None, 3000 + len(messages)),
            'raw_cell_text': sample,
            'raw_text': parsed_text['raw_text'],
            'reference_test_text': parsed_text['reference_test_text'],
            'qa_note': expected_desc,
            'content_type': 'text',
            'contains_image_placeholder': False,
            'empty_cell': not bool(sample.strip()),
        })
    return scenarios, messages


def parse_batch_corpus_sheet(sheet_data: dict) -> tuple[list[dict], list[dict]]:
    """解析『批量语料』工作表（29条有效批量报价 + 16行编号占位）。"""
    records = []
    messages = []
    for item in sheet_data['rows']:
        r = item['row']
        if r == 1:
            continue
        c = item['cells']
        seq_no = c.get(f'A{r}', '').strip()
        date_serial = c.get(f'B{r}', '').strip() or None
        raw_corpus = c.get(f'C{r}', '')
        prev_result = c.get(f'D{r}', '').strip() or None
        populated = bool(raw_corpus.strip())
        records.append({
            'source_sheet': '批量语料',
            'source_row': r,
            'source_cell': f'C{r}',
            'seq_no': seq_no,
            'excel_date_serial': date_serial,
            'raw_text': raw_corpus or None,
            'previous_test_result': prev_result,
            'populated': populated,
        })
        if populated:
            messages.append({
                'message_id': f'批量语料::b{int(seq_no):03d}_C{r}',
                'case_id': f'批量语料::batch_{int(seq_no):03d}',
                'batch': '批量语料',
                'batch_aliases': ['批量语料'],
                'case_label': f'批量语料#{seq_no}',
                'source_sheet': '批量语料',
                'source_cell': f'C{r}',
                'source_row': r,
                'step_no': '1',
                'session_pair': f'批量行情接收-行情源{int(seq_no):03d}',
                'session_id': f'session::批量语料::{int(seq_no):03d}',
                'conversation_id': f'conv::批量语料::{int(seq_no):03d}',
                'source_account_id': 'trader::批量行情接收',
                'sender_id': 'peer::市场行情源',
                'sender_name': '市场行情源',
                'our_trader_name': '批量行情接收',
                'our_institution': '华夏理财',
                'counterparty_type': '经纪商/对手方',
                'counterparty_name': '市场行情源',
                'role_raw': '接收',
                'message_direction': 'received',
                'excel_time_serial': date_serial,
                'message_time': excel_serial_to_iso(date_serial, 4000 + len(messages)),
                'raw_cell_text': raw_corpus,
                'raw_text': raw_corpus.strip(),
                'reference_test_text': None,
                'qa_note': prev_result,
                'content_type': 'text',
                'contains_image_placeholder': False,
                'empty_cell': False,
            })
    return records, messages


def write_jsonl(path: Path, rows: list[dict]) -> str:
    content = ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows).encode('utf-8')
    path.write_bytes(content)
    return sha256_bytes(content)


def build_dataset(workbook_path: Path = DEFAULT_WORKBOOK, out_dir: Path = OUT_DIR) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    extract = extract_workbook(workbook_path)
    sheets = extract['sheets']

    stats_rows, stats_lookup = parse_case_stats(sheets['case统计'])
    c1_cases, c1_msgs = parse_dialogue_sheet('case1.0-0401', sheets['case1.0-0401'], stats_lookup)
    c2_cases, c2_msgs = parse_dialogue_sheet('case2.0-0410', sheets['case2.0-0410'], stats_lookup, batch_alias='case2.0-0401')
    c3_cases, c3_msgs = parse_dialogue_sheet('全流程3.0case', sheets['全流程3.0case'], stats_lookup)
    dc_raw, dc_cases, dc_msgs = parse_double_confirm_sheet(sheets['二次确认'])
    sc_raw, sc_msgs = parse_test_scenarios_sheet(sheets['现券测试场景'])
    bc_raw, bc_msgs = parse_batch_corpus_sheet(sheets['批量语料'])

    all_cases = c1_cases + c2_cases + c3_cases + dc_cases
    all_messages = c1_msgs + c2_msgs + c3_msgs + bc_msgs + sc_msgs + dc_msgs

    # 校验唯一性
    msg_ids = [m['message_id'] for m in all_messages]
    if len(msg_ids) != len(set(msg_ids)):
        raise ValueError('Duplicate message_id generated')

    extract_bytes = json.dumps(extract, ensure_ascii=False, indent=2).encode('utf-8')
    (out_dir / 'source-extract.json').write_bytes(extract_bytes)

    scenarios_bundle = {
        'double_confirmation_rows': dc_raw,
        'spot_test_scenarios': sc_raw,
        'case_statistics': stats_rows,
        'batch_corpus_inventory': bc_raw,
    }
    scenarios_bytes = json.dumps(scenarios_bundle, ensure_ascii=False, indent=2).encode('utf-8')
    (out_dir / 'scenarios_and_stats.json').write_bytes(scenarios_bytes)

    cases_sha = write_jsonl(out_dir / 'cases.jsonl', all_cases)
    messages_sha = write_jsonl(out_dir / 'messages.jsonl', all_messages)

    manifest = {
        'dataset_version': 'spot-bond-1.0',
        'source_workbook': workbook_path.name,
        'source_workbook_sha256': extract['workbook_sha256'],
        'sheet_names': extract['sheet_order'],
        'sheet_note': '原表第5个sheet名称为 case2.0-0410（对应需求中的 case2.0-0401，已在 batch_aliases 中双向映射）',
        'counts': {
            'total_cases': len(all_cases),
            'total_messages': len(all_messages),
            'by_sheet_cases': {
                'case1.0-0401': len(c1_cases),
                'case2.0-0410': len(c2_cases),
                '全流程3.0case': len(c3_cases),
                '二次确认': len(dc_cases),
            },
            'by_sheet_messages': {
                'case1.0-0401': len(c1_msgs),
                'case2.0-0410': len(c2_msgs),
                '全流程3.0case': len(c3_msgs),
                '批量语料': len(bc_msgs),
                '现券测试场景': len(sc_msgs),
                '二次确认': len(dc_msgs),
            },
            'case_statistics_rows': len(stats_rows),
            'spot_test_scenarios': len(sc_raw),
            'batch_corpus_populated': len(bc_msgs),
            'batch_corpus_empty_placeholders': len(bc_raw) - len(bc_msgs),
            'double_confirmation_populated': sum(1 for r in dc_raw if r['populated']),
        },
        'files': {
            'source-extract.json': sha256_bytes(extract_bytes),
            'cases.jsonl': cases_sha,
            'messages.jsonl': messages_sha,
            'scenarios_and_stats.json': sha256_bytes(scenarios_bytes),
        },
    }
    (out_dir / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workbook', type=Path, default=DEFAULT_WORKBOOK)
    parser.add_argument('--output-dir', type=Path, default=OUT_DIR)
    args = parser.parse_args()
    manifest = build_dataset(args.workbook, args.output_dir)
    print(json.dumps(manifest, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
