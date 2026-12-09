#!/usr/bin/env python3
"""将本轮逐消息证据附在原表右侧；只处理文件，不调用模型、不读取 gold。

用法：python3 scripts/append_message_results_excel.py --input runs.jsonl
      [--output-dir 全新目录] [--source-workbook 原表] [--messages 来源JSONL]

一个来源单元格仅接受一条本轮输入；重复、未知来源或原文不一致均拒绝。
message_id 使用执行输入值；未执行消息采用清单 message_id/case_id。
原包仅增补 XML，不通过 openpyxl 重存或重算公式。超长文本无损分片。
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import posixpath
import re
import sys
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape, quoteattr
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.export_excel_results import LABEL, NS, RNS, colname

_ENV_SOURCE = os.environ.get('HUAXIA_SOURCE_WORKBOOK')
DEFAULT_SOURCE = Path(_ENV_SOURCE) if _ENV_SOURCE else None
M = {'m': NS}
FIELDS = ('our_account_raw', 'funding_direction', 'huaxia_repo_direction', 'tenor',
          'amount_wan', 'rate_pct', 'counterparty_account_raw',
          'counterparty_institution_raw', 'our_trader_raw', 'counterparty_trader_raw')
QUOTE_EXTRA = ('tenor_min', 'tenor_max', 'tenor_options', 'min_ticket_wan', 'collateral_types',
               'rating_requirement_raw', 'issuer_requirements_raw', 'account_requirements_raw',
               'tags', 'other_requirements_raw', 'additional_conditions', 'pricing_conditions')
CONDITION_LABELS = {
    'amount_condition': '金额条件JSON', 'amount_lt_wan': '单笔金额小于（万元）',
    'amount_lte_wan': '单笔金额小于等于（万元）', 'amount_gt_wan': '单笔金额大于（万元）',
    'amount_gte_wan': '单笔金额大于等于（万元）', 'base_rate_pct': '基准利率（%）',
    'add_bp': '加点（bp）', 'add_rate_pct': '加点利率（百分点）', 'rate_pct': '明示条件利率（%）',
    'rate_expression': '报价表达式（原值）', 'effective_rate_pct': '计算后利率（%，返回原值）',
    'basis_status': '基准状态', 'rate_origin': '利率来源', 'condition_raw': '条件原文',
    'base_source_message_ids': '基准来源消息ID（JSON）',
    'condition_source_message_ids': '条件来源消息ID（JSON）',
}
CONDITION_FIELDS = tuple(CONDITION_LABELS)
ARRAYS = ('quote_results', 'message_items', 'current_results', 'final_results', 'collateral_results')
ARRAY_LABELS = ('报价', '本条抽取（非快照）', '当前询价（解析后快照）', '最终确认（解析状态）', '验券对券（解析后快照）')
DISPLAY_LABEL = dict(LABEL, kind='业务类型', request_kind='请求类型', inquiry_id='询价ID', quote_id='报价ID',
                     status='要素状态（原值）', version='版本', missing_fields='待补字段',
                     extraction_status='券项提取状态', verification_status='实际验券执行状态', discount_ratio='折算率（0到1）')
STATUS_TEXT = {'draft':'待补全','confirmed':'要素完整（非成交）','needs_clarification':'待复核',
               'cancelled':'已取消','parsed':'已提取','needs_review':'待复核'}
COLLATERAL_FIELDS = ('kind','request_kind','borrower_account_raw','lender_account_raw','tenor','counterparty_grade_raw',
                     'extraction_status','verification_status')
BOND_FIELDS = ('bond_code', 'market', 'bond_name_raw', 'eligibility', 'discount_raw',
               'discount_ratio', 'face_amount_wan', 'quantity', 'quantity_unit',
               'discounted_amount_wan', 'rating', 'perpetual_flag', 'reason_raw')
BASE = [('source_sheet', '源工作表'), ('source_cell', '源单元格'), ('message_id', '消息ID'),
        ('source_case_id', '来源清单ID'), ('raw_text', '本条原文'), ('execution', '本轮执行状态'),
        ('workflow_run_id', '真实Dify运行ID'), ('workflow_id', '流程ID'), ('elapsed_seconds', '耗时（秒）')]
SUMMARY = BASE + [('message_intents', '本条意图'), ('processing_status', '解析状态'),
                  ('inquiry_statuses','当前询价状态'),('collateral_statuses','验券对券提取状态')] + [
    ('quote_' + key, '报价fields｜' + LABEL[key]) for key in FIELDS
] + [('inquiry_'+key,'当前询价字段｜'+LABEL[key]) for key in FIELDS
] + [('collateral_'+key,'验券对券字段｜'+DISPLAY_LABEL.get(key,key)) for key in COLLATERAL_FIELDS
] + [('bond_'+key,'逐券字段｜'+DISPLAY_LABEL.get(key,key)) for key in BOND_FIELDS
] + list(zip(ARRAYS, ARRAY_LABELS)) + [
    ('result_json', '完整返回JSON'), ('evidence_json', '执行证据JSON'), ('error', '执行错误'),
    ('input_json', '完整输入记录JSON'), ('source_metadata_json', '来源清单原始元数据JSON')]
# 新列统一追加在既有列之后；JSON数组位置与quote_results分项序号对应。
SUMMARY += [('quote_' + key, '报价fields JSON（按报价序号）｜' + LABEL.get(key, key))
            for key in QUOTE_EXTRA] + [('quote_tenor_display', '报价期限显示（按报价序号）'),
                                      ('quote_condition_amount_display', '条件金额（报价序号.条件序号）')]
SUMMARY += [('quote_condition_' + key, '条件报价分项｜' + label)
            for key, label in CONDITION_LABELS.items()]
GROUP = ('kind', 'status', 'version', 'inquiry_id', 'quote_id', 'missing_fields', 'request_kind', 'borrower_account_raw', 'lender_account_raw',
         'record_id', 'source_message_ids', 'extraction_status', 'verification_status',
         'issues', 'review_required', 'review_reasons', 'meta')
ITEM_COLUMNS = BASE + [('result_path', '返回数组路径'), ('item_index', '分项序号')] + [
    (key, DISPLAY_LABEL.get(key, key)) for key in FIELDS + GROUP
] + [('item_json', '完整分项JSON')]
ITEM_COLUMNS += [(key, '报价fields JSON｜' + LABEL.get(key, key)) for key in QUOTE_EXTRA]
CONDITION_COLUMNS = BASE + [('result_path', '返回条件路径'), ('quote_id', '报价ID'),
                            ('item_index', '报价分项序号'), ('condition_index', '条件分项序号'),
                            ('tenor_display', '报价期限显示'), ('amount_display', '金额条件显示')
] + list(CONDITION_LABELS.items()) + [('condition_json', '完整条件JSON')]
BOND_COLUMNS = BASE + [('result_path', '返回数组路径'), ('item_index', '分项序号'),
                       ('bond_index', '券项序号')] + [
    (key, DISPLAY_LABEL.get(key, key)) for key in GROUP + ('tenor',) + BOND_FIELDS
] + [('bond_json', '完整券项JSON'), ('parent_json', '完整父项JSON')]
CHUNK_COLUMNS = [(key, label) for key, label in (
    ('fragment_id', '分片ID'), ('source_sheet', '源工作表'), ('source_cell', '源单元格'),
    ('message_id', '消息ID'), ('field', '来源字段'), ('part', '片序（从1起）'),
    ('total', '片数'), ('sha256', '完整文本SHA256'), ('text', '原始文本片段（按序拼接）'))]
NOTICE = ('本文件仅记录输入JSONL提供的执行证据，不计算准确率，不补标准答案。'
          'message_items是本条抽取；current_results是解析后快照；final_results是解析确认，不等于成交。'
          '缺少本轮记录明确标为未执行。报价10字段取quote_results[i].fields，当前询价字段取current_results[i].fields；'
          '券业务和逐券字段取collateral_results，按记录/券项序号换行，不把跨消息快照重复当作新增交易。'
          '新增报价fields JSON列按quote_results顺序排列；条件分项标记为报价序号.条件序号。'
          '条件报价明细仅取quote_results[i].fields.pricing_conditions，每个条件一行；'
          '表达式、计算后利率及来源消息ID均复制返回原值，不推导、不重算、不补值。'
          '超长文本见完整JSON分片，按分片ID及片序无损拼接。源表公式及缓存保留，不重算。')


def dump(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read_jsonl(path):
    rows = []
    for number, line in enumerate(Path(path).read_text(encoding='utf-8-sig').splitlines(), 1):
        if line.strip():
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError(f'{path}:{number}: 必须为JSON对象')
            dump(row)  # 拒绝非有限数，不将其悄悄转成空值。
            rows.append(row)
    return rows


def key(row):
    return row['source_sheet'], row['source_cell']


def text_value(value):
    if value is None:
        return ''
    return value if isinstance(value, str) else dump(value)


def tenor_display(fields):
    """只组合已返回的期限文本，不换算单位、不推导范围。"""
    parts = []
    if fields.get('tenor') is not None:
        parts.append('固定：' + text_value(fields['tenor']))
    if fields.get('tenor_min') is not None and fields.get('tenor_max') is not None:
        parts.append('范围：' + text_value(fields['tenor_min']) + ' 至 ' + text_value(fields['tenor_max']))
    else:
        for field, label in (('tenor_min', '下限：'), ('tenor_max', '上限：')):
            if fields.get(field) is not None:
                parts.append(label + text_value(fields[field]))
    if fields.get('tenor_options'):
        parts.append('备选：' + ' / '.join(text_value(value) for value in fields['tenor_options']))
    return '；'.join(parts)


def amount_display(condition):
    amount = condition.get('amount_condition')
    if not isinstance(amount, dict):
        return text_value(amount)
    operators = {'lt': '<', 'lte': '<=', 'gt': '>', 'gte': '>='}
    return ' '.join(text_value(value) for value in (
        amount.get('field'), operators.get(amount.get('operator'), amount.get('operator')),
        amount.get('value'), amount.get('unit')) if value is not None)


def xml_text(value):
    if re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]', value):
        raise ValueError('文本含XML不支持的字符')
    value = re.sub(r'_x[0-9A-Fa-f]{4}_', lambda m: '_x005F_' + m[0][1:], value)
    return escape(value).replace('\r', '&#13;')


def cell_xml(ref, value, style):
    value = text_value(value)
    if len(value.encode('utf-16-le')) // 2 > 32767:
        raise ValueError('单元格超过Excel限制，必须先分片')
    return (f'<c r="{ref}" s="{style}" t="inlineStr"><is><t xml:space="preserve">'
            f'{xml_text(value)}</t></is></c>')


def sheet_parts(parts):
    workbook = ET.fromstring(parts['xl/workbook.xml'])
    rels = ET.fromstring(parts['xl/_rels/workbook.xml.rels'])
    targets = {r.get('Id'): r.get('Target') for r in rels}
    out = {}
    for sheet in workbook.find('m:sheets', M):
        target = targets[sheet.get('{' + RNS + '}id')]
        path = target.lstrip('/') if target.startswith('/') else posixpath.normpath('xl/' + target)
        out[sheet.get('name')] = path
    return out


def cell_map(data):
    return {c.get('r'): c for c in ET.fromstring(data).findall('m:sheetData/m:row/m:c', M)}


def cell_value(cell, strings):
    if cell.get('t') == 'inlineStr':
        value = ''.join(t.text or '' for t in cell.findall('m:is//m:t', M))
        return re.sub(r'_x([0-9A-Fa-f]{4})_', lambda m: chr(int(m[1], 16)), value)
    value = cell.findtext('m:v', default='', namespaces=M)
    return strings[int(value)] if cell.get('t') == 's' else value


def column_number(ref):
    match = re.fullmatch(r'([A-Z]+)([1-9][0-9]*)', ref)
    if not match:
        raise ValueError(f'非法源单元格：{ref}')
    n = 0
    for letter in match[1]:
        n = n * 26 + ord(letter) - 64
    if n > 16384 or int(match[2]) > 1048576:
        raise ValueError('超出Excel行列范围')
    return n, int(match[2])


def bounds(data):
    root = ET.fromstring(data)
    refs = list(cell_map(data))
    for node in root.findall('m:mergeCells/m:mergeCell', M) + root.findall('m:dimension', M):
        refs += node.get('ref').split(':')
    coords = [column_number(ref) for ref in refs]
    return max((c for c, _ in coords), default=1), max((r for _, r in coords), default=1)


def insert_inside(xml, tag, addition):
    """保留原XML字节，仅在默认命名空间的指定容器末尾插入。"""
    end = f'</{tag}>'
    if end in xml:
        return xml.replace(end, addition + end, 1)
    pattern = rf'<{tag}\b([^<>]*?)/>'
    result, count = re.subn(pattern, lambda m: f'<{tag}{m[1]}>{addition}</{tag}>', xml, count=1)
    if count != 1:
        raise ValueError(f'未找到可保真增补的XML容器：{tag}')
    return result


def append_style(parts):
    raw = parts['xl/styles.xml'].decode('utf-8')
    root = ET.fromstring(raw)
    styles = root.find('m:cellXfs', M)
    index = len(styles)
    addition = ('<xf numFmtId="49" fontId="0" fillId="0" borderId="0" xfId="0" '
                'applyNumberFormat="1" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>')
    raw = insert_inside(raw, 'cellXfs', addition)
    raw, count = re.subn(r'(<cellXfs\b[^>]*\bcount=)["\'][0-9]+["\']',
                         lambda m: m[1] + quoteattr(str(index + 1)), raw, count=1)
    if count != 1:
        raise ValueError('styles缺少cellXfs计数')
    parts['xl/styles.xml'] = raw.encode('utf-8')
    return index


def append_source(data, rows, columns, style):
    start, maxrow = bounds(data)
    end = start + len(columns)
    if end > 16384:
        raise ValueError('源表右侧没有足够列')
    raw = data.decode('utf-8')
    additions = {1: ''.join(cell_xml(colname(start + i) + '1', label + '\n' + k, style)
                           for i, (k, label) in enumerate(columns, 1))}
    for number, row in rows.items():
        if number == 1:
            raise ValueError('消息位于标题行，不能追加标题')
        additions[number] = ''.join(cell_xml(colname(start + i) + str(number), row.get(k), style)
                                    for i, (k, _) in enumerate(columns, 1))
    seen = set()

    def update_row(match):
        opening, body = match[1], match[2] or ''
        number = int(re.search(r'\br=["\']([0-9]+)["\']', opening)[1])
        if number not in additions:
            return match[0]
        seen.add(number)
        opening = re.sub(r'\s+spans=["\'][^"\']*["\']', '', opening).rstrip('/ ')
        return opening + '>' + body + additions[number] + '</row>'

    raw = re.sub(r'(<row\b[^>]*?)(?:>(.*?)</row>|/>)', update_row, raw, flags=re.S)
    if seen != set(additions):
        raise ValueError(f'来源行缺失：{set(additions) - seen}')
    if '<dimension' in raw:
        raw, _ = re.subn(r'<dimension\b[^>]*/>', f'<dimension ref="A1:{colname(end)}{maxrow}"/>', raw, count=1)
    else:
        raw = raw.replace('<sheetData>', f'<dimension ref="A1:{colname(end)}{maxrow}"/><sheetData>', 1)
    # 仅为新增列设置宽度，原单元格所在列的宽度和格式保持不变。
    def update_cols(match):
        colroot = ET.fromstring(f'<cols>{match[1]}</cols>')
        kept = []
        for col in colroot:
            lo, hi = int(col.get('min')), int(col.get('max'))
            for a, b in ((lo, min(hi, start)), (max(lo, end + 1), hi)):
                if a <= b:
                    attrs = dict(col.attrib, min=str(a), max=str(b))
                    kept.append('<col ' + ' '.join(f'{k}={quoteattr(v)}' for k, v in attrs.items()) + '/>')
        new = [f'<col min="{start+i}" max="{start+i}" width="{48 if "json" in k or k in ARRAYS else 26}" customWidth="1"/>'
               for i, (k, _) in enumerate(columns, 1)]
        allcols = kept + new
        allcols.sort(key=lambda c: int(re.search(r'min="(\d+)"', c)[1]))
        return '<cols>' + ''.join(allcols) + '</cols>'

    if '<cols>' in raw:
        raw = re.sub(r'<cols>(.*?)</cols>', update_cols, raw, count=1, flags=re.S)
    else:
        raw = raw.replace('<sheetData>', update_cols(re.match(r'(.*)', '')) + '<sheetData>', 1)
    return raw.encode('utf-8'), start


def new_sheet(columns, rows, style):
    if len(rows) + 1 > 1048576:
        raise ValueError('明细超过Excel行数限制')
    lines = [f'<worksheet xmlns="{NS}"><dimension ref="A1:{colname(len(columns))}{len(rows)+1}"/>',
             '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>',
             '<cols>' + ''.join(f'<col min="{i}" max="{i}" width="32" customWidth="1"/>' for i in range(1, len(columns)+1)) + '</cols><sheetData>']
    for number, row in enumerate([{k: label + '\n' + k for k, label in columns}] + rows, 1):
        lines.append(f'<row r="{number}" ht="48" customHeight="1">' + ''.join(
            cell_xml(colname(i) + str(number), row.get(k), style) for i, (k, _) in enumerate(columns, 1)) + '</row>')
    lines.append(f'</sheetData><autoFilter ref="A1:{colname(len(columns))}{len(rows)+1}"/></worksheet>')
    return ''.join(lines).encode('utf-8')


def add_sheets(parts, sheets, style):
    workbook = parts['xl/workbook.xml'].decode('utf-8')
    rels = parts['xl/_rels/workbook.xml.rels'].decode('utf-8')
    content = parts['[Content_Types].xml'].decode('utf-8')
    existing = sheet_parts(parts)
    ids = {r.get('Id') for r in ET.fromstring(rels)}
    maxid = max(int(s.get('sheetId')) for s in ET.fromstring(workbook).find('m:sheets', M))
    for index, (name, columns, rows) in enumerate(sheets, 1):
        rid = f'appendEvidence{index}'
        path = f'xl/worksheets/appendEvidence{index}.xml'
        if name in existing or rid in ids or path in parts:
            raise ValueError(f'输出表名或包路径已存在：{name}')
        workbook = insert_inside(workbook, 'sheets', f'<sheet name={quoteattr(name)} sheetId="{maxid+index}" r:id="{rid}"/>')
        rels = insert_inside(rels, 'Relationships', f'<Relationship Id="{rid}" Type="{RNS}/worksheet" Target="worksheets/appendEvidence{index}.xml"/>')
        content = insert_inside(content, 'Types', f'<Override PartName="/{path}" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>')
        parts[path] = new_sheet(columns, rows, style)
    parts['xl/workbook.xml'] = workbook.encode('utf-8')
    parts['xl/_rels/workbook.xml.rels'] = rels.encode('utf-8')
    parts['[Content_Types].xml'] = content.encode('utf-8')


class Fragments:
    def __init__(self):
        self.rows = []
        self.by_text = {}

    def encode(self, value, row, field):
        value = text_value(value)
        if len(value.encode('utf-16-le')) // 2 <= 32767 and not value.startswith('【分片:'):
            return value
        if value not in self.by_text:
            ident = f'J{len(self.by_text)+1:06d}'
            chunks = [value[i:i+16000] for i in range(0, len(value), 16000)]
            for i, chunk in enumerate(chunks, 1):
                self.rows.append(dict(fragment_id=ident, source_sheet=row.get('source_sheet'),
                                      source_cell=row.get('source_cell'), message_id=row.get('message_id'),
                                      field=field, part=i, total=len(chunks), sha256=sha(value.encode()), text=chunk))
            self.by_text[value] = f'【分片:{ident}】完整JSON分片；{len(chunks)}片；SHA256={sha(value.encode())}'
        return self.by_text[value]

    def row(self, row):
        return {k: self.encode(v, row, k) for k, v in row.items()}


def validate_sources(parts, originals, inputs):
    sheets = sheet_parts(parts)
    strings = []
    if 'xl/sharedStrings.xml' in parts:
        strings = [re.sub(r'_x([0-9A-Fa-f]{4})_', lambda m: chr(int(m[1], 16)),
                         ''.join(t.text or '' for t in si.findall('.//m:t', M)))
                   for si in ET.fromstring(parts['xl/sharedStrings.xml'])]
    cells = {name: cell_map(parts[path]) for name, path in sheets.items()}
    sources = {}
    for original in originals:
        source = key(original)
        if source in sources:
            raise ValueError(f'来源清单重复：{source}')
        cell = cells.get(source[0], {}).get(source[1])
        if cell is None:
            raise ValueError(f'未匹配到原表单元格：{source}')
        expected = str(original.get('source_stored_value', original['raw_text']))
        if cell_value(cell, strings) != expected:
            raise ValueError(f'来源清单原文与原表不符：{source}')
        column_number(source[1])
        sources[source] = original
    by_source = {}
    ids = set()
    for record in inputs:
        source = key(record)
        if source not in sources or source in by_source:
            raise ValueError(f'未知或重复执行来源：{source}')
        if record['raw_text'] != sources[source]['raw_text']:
            raise ValueError(f'执行原文与来源清单不符：{source}')
        mid = record.get('message_id')
        if not isinstance(mid, str) or not mid or mid in ids:
            raise ValueError('执行message_id缺失或重复')
        if record.get('execution') not in ('succeeded', 'failed'):
            raise ValueError('execution只能为succeeded/failed')
        result, evidence = record.get('result'), record.get('evidence')
        if not isinstance(evidence, dict):
            raise ValueError('缺少执行evidence对象')
        if record['execution'] == 'succeeded':
            if not isinstance(result, dict):
                raise ValueError('成功执行缺少result对象')
            for field in ('workflow_run_id', 'workflow_id'):
                if not isinstance(evidence.get(field), str) or not evidence[field]:
                    raise ValueError(f'成功执行缺少{field}')
            elapsed = evidence.get('elapsed_seconds')
            if isinstance(elapsed, bool) or not isinstance(elapsed, (float, int)) or not math.isfinite(elapsed) or elapsed < 0:
                raise ValueError('成功执行缺少有效耗时')
        elif result is not None and not isinstance(result, dict):
            raise ValueError('失败执行的result只能为对象或null')
        for field in ARRAYS:
            if result and field in result:
                if not isinstance(result[field], list) or any(not isinstance(x, dict) for x in result[field]):
                    raise ValueError(f'{field}必须为对象数组')
                for item in result[field]:
                    fields = item.get('fields', item)
                    if not isinstance(fields, dict):
                        raise ValueError(f'{field}.fields必须为对象')
                    if field == 'quote_results':
                        if 'additional_conditions' in fields and not isinstance(fields['additional_conditions'], dict):
                            raise ValueError('quote_results.fields.additional_conditions必须为对象')
                        if 'pricing_conditions' in fields and (not isinstance(fields['pricing_conditions'], list) or
                                                               any(not isinstance(c, dict) for c in fields['pricing_conditions'])):
                            raise ValueError('quote_results.fields.pricing_conditions必须为对象数组')
                    if 'bond_items' in fields and (not isinstance(fields['bond_items'], list) or
                                                  any(not isinstance(b, dict) for b in fields['bond_items'])):
                        raise ValueError('bond_items必须为对象数组')
        by_source[source] = record
        ids.add(mid)
    return by_source


def build_rows(originals, by_source):
    messages, items, bonds, conditions = [], [], [], []
    for original in originals:
        record = by_source.get(key(original))
        evidence = record['evidence'] if record else {}
        result = (record.get('result') or {}) if record else {}
        base = {k: original[k] for k in ('source_sheet', 'source_cell', 'raw_text')}
        base.update(source_case_id=original.get('case_id'),
                    message_id=record['message_id'] if record else original.get('message_id', original.get('case_id')),
                    execution=record['execution'] if record else '未执行',
                    **{k: evidence.get(k) for k in ('workflow_run_id', 'workflow_id', 'elapsed_seconds')})
        row = dict(base, message_intents=result.get('message_intents', result.get('intents')),
                   processing_status=result.get('processing_status'),
                   result_json=dump(record.get('result')) if record else '',
                   evidence_json=dump(evidence) if record else '',
                   error=record.get('error') if record else '', input_json=dump(record) if record else '',
                   source_metadata_json=dump(original))
        row.update({k: dump(result[k]) if k in result else '' for k in ARRAYS})
        row['inquiry_statuses']='\n'.join(f'[{i}] '+STATUS_TEXT.get(item.get('status'),str(item.get('status')))
                                        for i,item in enumerate(result.get('current_results',[]),1))
        row['collateral_statuses']='\n'.join(f'[{i}] '+STATUS_TEXT.get(item.get('extraction_status'),str(item.get('extraction_status')))
                                           for i,item in enumerate(result.get('collateral_results',[]),1))
        quotes = result.get('quote_results', [])
        for field in QUOTE_EXTRA:
            row['quote_' + field] = dump([item.get('fields', {}).get(field) for item in quotes]) if quotes else ''
        row['quote_tenor_display'] = '\n'.join(
            f'[{i}] {tenor_display(item.get("fields", {}))}' for i, item in enumerate(quotes, 1))
        quote_conditions = [(i, j, item, condition) for i, item in enumerate(quotes, 1)
                            for j, condition in enumerate(item.get('fields', {}).get('pricing_conditions', []), 1)]
        row['quote_condition_amount_display'] = '\n'.join(
            f'[{i}.{j}] {amount_display(condition)}' for i, j, _, condition in quote_conditions)
        for field in CONDITION_FIELDS:
            row['quote_condition_' + field] = '\n'.join(
                f'[{i}.{j}] {dump(condition.get(field))}' for i, j, _, condition in quote_conditions)
        for i, j, item, condition in quote_conditions:
            conditionrow = dict(base, quote_id=item.get('quote_id'), item_index=i, condition_index=j,
                                result_path=f'result.quote_results[{i-1}].fields.pricing_conditions[{j-1}]',
                                tenor_display=tenor_display(item.get('fields', {})),
                                amount_display=amount_display(condition), condition_json=dump(condition))
            conditionrow.update({field: condition.get(field) for field in CONDITION_FIELDS})
            conditions.append(conditionrow)
        for field in FIELDS:
            row['quote_' + field] = '\n'.join(f'[{i}] {dump(item.get("fields", {}).get(field))}'
                                              for i, item in enumerate(result.get('quote_results', []), 1))
            row['inquiry_' + field] = '\n'.join(f'[{i}] {dump(item.get("fields", {}).get(field))}'
                                                for i, item in enumerate(result.get('current_results', []), 1))
        for field in COLLATERAL_FIELDS:
            row['collateral_'+field]='\n'.join(f'[{i}] {dump(item.get(field))}'
                                              for i,item in enumerate(result.get('collateral_results',[]),1))
        for field in BOND_FIELDS:
            row['bond_'+field]='\n'.join(f'[{i}.{j}] {dump(bond.get(field))}'
                                        for i,item in enumerate(result.get('collateral_results',[]),1)
                                        for j,bond in enumerate(item.get('bond_items',[]),1))
        messages.append(row)
        for array in ARRAYS:
            for index, item in enumerate(result.get(array, []), 1):
                fields = item.get('fields', {}) if array in ('quote_results', 'current_results', 'final_results') else item
                itemrow = dict(base, result_path=f'result.{array}[{index-1}]', item_index=index)
                itemrow.update({k: fields.get(k) for k in FIELDS})
                itemrow.update({k: item.get(k) for k in GROUP})
                if array == 'quote_results':
                    itemrow.update({k: dump(fields[k]) for k in QUOTE_EXTRA if k in fields})
                items.append(dict(itemrow, item_json=dump(item)))
                for bi, bond in enumerate(fields.get('bond_items', []), 1):
                    bondrow = dict(itemrow, bond_index=bi, tenor=fields.get('tenor'))
                    bondrow.update({k: bond.get(k) for k in BOND_FIELDS})
                    bonds.append(dict(bondrow, bond_json=dump(bond), parent_json=dump(item)))
    return messages, items, bonds, conditions


def semantic(node):
    return (node.tag, tuple(sorted(node.attrib.items())), node.text or '', tuple(semantic(c) for c in node))


def original_column_formats(tree, last):
    formats = {}
    for col in tree.findall('m:cols/m:col', M):
        attrs = {k: v for k, v in col.attrib.items() if k not in ('min', 'max')}
        for index in range(int(col.get('min')), min(int(col.get('max')), last) + 1):
            formats[index] = attrs
    return formats


def verify(original, exported, source_rows, tables, inputs, originals, starts):
    """从落盘xlsx重新解析，不用内存中的输出XML充当回读。"""
    with zipfile.ZipFile(exported) as archive:
        if archive.testzip():
            raise ValueError('输出ZIP校验失败')
        after = {name: archive.read(name) for name in archive.namelist()}
    original_sheets, output_sheets = sheet_parts(original), sheet_parts(after)
    if list(output_sheets)[:len(original_sheets)] != list(original_sheets):
        raise ValueError('原工作表顺序变化')
    checked, formulas, errors = 0, 0, 0
    for name, path in original_sheets.items():
        before_cells, after_cells = cell_map(original[path]), cell_map(after[path])
        for ref, cell in before_cells.items():
            if ref not in after_cells or semantic(cell) != semantic(after_cells[ref]):
                raise ValueError(f'原始值/公式/cache/样式发生变化：{name}!{ref}')
            checked += 1
            formulas += cell.find('m:f', M) is not None
            errors += cell.get('t') == 'e'
        for ref, cell in after_cells.items():
            if ref not in before_cells and (cell.get('t') == 'e' or cell.find('m:f', M) is not None):
                raise ValueError(f'新增公式或错误：{name}!{ref}')
        # 除dimension、cols、行的spans及新增单元格外，原表XML语义必须完全相同。
        a, b = ET.fromstring(original[path]), ET.fromstring(after[path])
        last_column, _ = bounds(original[path])
        if original_column_formats(a, last_column) != original_column_formats(b, last_column):
            raise ValueError(f'原表列宽或格式变化：{name}')
        for tree in (a, b):
            for tag in ('dimension', 'cols'):
                node = tree.find('m:' + tag, M)
                if node is not None:
                    tree.remove(node)
            for row in tree.findall('m:sheetData/m:row', M):
                row.attrib.pop('spans', None)
                for cell in list(row):
                    if cell.get('r') not in before_cells:
                        row.remove(cell)
        if semantic(a) != semantic(b):
            raise ValueError(f'原表格式/合并/元数据发生变化：{name}')
    changed = set(original_sheets.values()) | {'xl/styles.xml', 'xl/workbook.xml', 'xl/_rels/workbook.xml.rels', '[Content_Types].xml'}
    for part, data in original.items():
        if part not in changed and after.get(part) != data:
            raise ValueError(f'原包部件改变：{part}')
    # 原有样式条目、公式计算属性、已有关系等只能追加，不能替换。
    for part, container in [('xl/styles.xml', 'cellXfs'), ('xl/workbook.xml', 'sheets'),
                            ('xl/_rels/workbook.xml.rels', None), ('[Content_Types].xml', None)]:
        a, b = ET.fromstring(original[part]), ET.fromstring(after[part])
        ac = a.find('m:' + container, M) if container else a
        bc = b.find('m:' + container, M) if container else b
        for child in list(bc)[len(ac):]:
            bc.remove(child)
        if container == 'cellXfs':
            bc.attrib['count'] = ac.attrib['count']
        if semantic(a) != semantic(b):
            raise ValueError(f'原有包元数据改变：{part}')
    for name, columns, rows in tables:
        actual = cell_map(after[output_sheets[name]])
        if len(ET.fromstring(after[output_sheets[name]]).findall('m:sheetData/m:row', M)) != len(rows) + 1:
            raise ValueError(f'输出行数不符：{name}')
        for r, row in enumerate(rows, 2):
            for c, (field, _) in enumerate(columns, 1):
                cell = actual[colname(c) + str(r)]
                if cell.get('t') != 'inlineStr' or cell_value(cell, []) != text_value(row.get(field)):
                    raise ValueError(f'导出回读不符：{name}!{colname(c)}{r}')
    for name, rows in source_rows.items():
        actual = cell_map(after[output_sheets[name]])
        for r, row in rows.items():
            for c, (field, _) in enumerate(SUMMARY, starts[name]+1):
                if cell_value(actual[colname(c) + str(r)], []) != text_value(row.get(field)):
                    raise ValueError(f'源行结果回读不符：{name}!{colname(c)}{r}')
    def table(name, columns):
        cells = cell_map(after[output_sheets[name]])
        last = max(int(re.search(r'\d+$', ref)[0]) for ref in cells)
        return [{k: cell_value(cells[colname(i)+str(r)], []) for i, (k, _) in enumerate(columns, 1)}
                for r in range(2, last+1)]
    chunks = defaultdict(list)
    for row in table('完整JSON分片', CHUNK_COLUMNS):
        chunks[row['fragment_id']].append(row)
    decoded = {}
    for ident, rows in chunks.items():
        rows.sort(key=lambda r: int(r['part']))
        value = ''.join(r['text'] for r in rows)
        if [int(r['part']) for r in rows] != list(range(1, len(rows)+1)) or any(int(r['total']) != len(rows) or r['sha256'] != sha(value.encode()) for r in rows):
            raise ValueError(f'JSON分片不完整：{ident}')
        decoded[ident] = value
    def resolve(value):
        match = re.match(r'^【分片:(J[0-9]+)】', value)
        return decoded[match[1]] if match else value
    rows = table('逐消息解析明细', SUMMARY)
    read_inputs = []
    for row in rows:
        if row['execution'] != '未执行':
            record = json.loads(resolve(row['input_json']))
            if json.loads(resolve(row['result_json'])) != record.get('result'):
                raise ValueError('完整返回JSON回读不符')
            read_inputs.append(record)
    expected = {key(r): r for r in inputs}
    if {key(r): r for r in read_inputs} != expected or len(read_inputs) != len(inputs):
        raise ValueError('输入输出执行记录不一致')
    if len(rows) != len(originals) or {key(r) for r in rows} != {key(r) for r in originals}:
        raise ValueError('来源消息覆盖不完整')
    return dict(passed=True, original_sheet_count=len(original_sheets), original_cells_verified=checked,
                original_formulas_and_caches_verified=formulas, inherited_error_cells=errors,
                new_formula_errors=0, input_records=len(inputs), output_message_records=len(rows),
                execution_counts=dict(Counter(r['execution'] for r in rows)),
                all_source_rows_matched=True, complete_json_roundtrip=True,
                original_values_formulas_caches_styles_merges_unchanged=True,
                unchanged_package_parts_verified=len(set(original)-changed),
                output_detail_rows={n: len(r) for n, _, r in tables},
                formula_check_scope='静态逐值与公式缓存比较；未启动Excel重算')


def export(input_path, output_dir=None, source_workbook=None, messages_path=None):
    input_path = Path(input_path)
    messages_path = Path(messages_path or ROOT / 'datasets/original_messages.jsonl')
    chosen = source_workbook or DEFAULT_SOURCE
    if not chosen:
        raise ValueError('SOURCE_WORKBOOK_REQUIRED')
    source = Path(chosen)
    if not source.exists() and source_workbook is None:
        metadata = json.loads((ROOT / 'datasets/source-workbook-metadata.json').read_text(encoding='utf-8'))
        source = Path(metadata['source_workbook'])
        if not source.is_absolute():
            source = ROOT / source
    input_bytes, messages_bytes = input_path.read_bytes(), messages_path.read_bytes()
    inputs, originals = read_jsonl(input_path), read_jsonl(messages_path)
    if not originals:
        raise ValueError('来源清单不能为空')
    source_bytes = source.read_bytes()
    with zipfile.ZipFile(io.BytesIO(source_bytes)) as archive:
        infos = archive.infolist()
        original = {i.filename: archive.read(i) for i in infos}
        archive_comment = archive.comment
    by_source = validate_sources(original, originals, inputs)
    messages, items, bonds, conditions = build_rows(originals, by_source)
    fragments = Fragments()
    messages = [fragments.row(row) for row in messages]
    items = [fragments.row(row) for row in items]
    bonds = [fragments.row(row) for row in bonds]
    conditions = [fragments.row(row) for row in conditions]
    source_rows = defaultdict(dict)
    for row in messages:
        number = column_number(row['source_cell'])[1]
        if number in source_rows[row['source_sheet']]:
            raise ValueError('同一来源行含多个消息单元格，不能含糊覆盖')
        source_rows[row['source_sheet']][number] = row
    parts, starts = dict(original), {}
    style = append_style(parts)
    for name, path in sheet_parts(parts).items():
        if name in source_rows:
            parts[path], starts[name] = append_source(parts[path], source_rows[name], SUMMARY, style)
    info = [('说明', NOTICE), ('输入文件', str(input_path.resolve())), ('输入SHA256', sha(input_bytes)),
            ('来源清单SHA256', sha(messages_bytes)), ('原表SHA256', sha(source_bytes))]
    tables = [('逐消息解析明细', SUMMARY, messages), ('逐分项明细', ITEM_COLUMNS, items),
              ('逐券明细', BOND_COLUMNS, bonds), ('完整JSON分片', CHUNK_COLUMNS, fragments.rows),
              ('导出说明', [('key', '项目'), ('value', '说明')], [dict(key=k, value=v) for k, v in info]),
              ('条件报价明细', CONDITION_COLUMNS, conditions)]
    add_sheets(parts, tables, style)
    out = Path(output_dir) if output_dir else ROOT / 'outputs' / ('逐消息执行结果-' + datetime.now().strftime('%Y%m%d-%H%M%S-%f'))
    out.mkdir(parents=True, exist_ok=False)
    path = out / '资金语料_逐消息执行结果.xlsx'
    with zipfile.ZipFile(path, 'x', zipfile.ZIP_DEFLATED) as archive:
        archive.comment = archive_comment
        for info in infos:
            archive.writestr(info, parts[info.filename])
        for name in parts.keys() - original.keys():
            archive.writestr(name, parts[name])
    try:
        report = verify(original, path, source_rows, tables, inputs, originals, starts)
        report.update(created_at=datetime.now(timezone.utc).isoformat(), source_workbook=str(source.resolve()),
                      source_sha256=sha(source_bytes), input_path=str(input_path.resolve()),
                      input_sha256=sha(input_bytes), messages_sha256=sha(messages_bytes),
                      exporter_sha256=sha(Path(__file__).read_bytes()), output_path=str(path.resolve()),
                      output_sha256=sha(path.read_bytes()), original_workbook_unchanged=True)
    except Exception as error:
        report = dict(passed=False, error=str(error), output_path=str(path.resolve()))
        (out / 'export-verification.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        raise
    (out / 'export-verification.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', required=True, type=Path)
    parser.add_argument('--output-dir', type=Path, help='必须不存在；省略则创建带时间戳的新目录')
    parser.add_argument('--source-workbook', type=Path)
    parser.add_argument('--messages', type=Path, help='默认datasets/original_messages.jsonl；自检可传临时清单')
    args = parser.parse_args()
    report = export(args.input, args.output_dir, args.source_workbook, args.messages)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
