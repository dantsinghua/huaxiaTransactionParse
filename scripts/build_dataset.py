#!/usr/bin/env python3
"""Build auditable single-message fixtures; never call an extraction model/parser.

Only standard library. Semantic labels are authored in datasets/annotations.py.
Spreadsheet display recovery is input preparation, not answer inference.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from copy import deepcopy
import csv
from decimal import Decimal
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EXTRACT = ROOT / 'datasets/source-extract.json'
DEFAULT_WORKBOOK = Path('/mnt/d/Program Files/Tencent/Saved Files/xwechat_files/wxid_gxa7gpsglery21_83aa/msg/file/2026-11/资金语料_脱敏版20261110.xlsx')
SHEETS = {
    '报价行情-正回购': ('quote_lend', 'quote', 'B', 68),
    '报价行情-逆回购': ('quote_borrow', 'quote', 'B', 10),
    '询价结果-正回购': ('chat_positive', 'chat', 'K', 253),
    '询价结果-逆回购': ('chat_reverse', 'chat', 'K', 595),
    '对券': ('collateral_result', 'collateral_result', 'B', 19),
    '验券': ('collateral_request', 'collateral_request', 'B', 18),
}
NS = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def dumps(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def load_display_metadata(workbook):
    with zipfile.ZipFile(workbook) as archive:
        root = ET.fromstring(archive.read('xl/styles.xml'))
        formats = {'9': '0%', '10': '0.00%'}
        formats.update({n.attrib['numFmtId']: n.attrib['formatCode']
                        for n in root.findall('m:numFmts/m:numFmt', NS)})
        styles = [formats.get(n.attrib.get('numFmtId'), '')
                  for n in root.find('m:cellXfs', NS)]
        book = ET.fromstring(archive.read('xl/workbook.xml'))
        rels = ET.fromstring(archive.read('xl/_rels/workbook.xml.rels'))
        targets = {n.attrib['Id']: n.attrib['Target'] for n in rels}
        cells = {}
        for sheet in book.find('m:sheets', NS):
            rid = sheet.attrib['{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id']
            target = targets[rid]
            path = target.lstrip('/') if target.startswith('/') else 'xl/' + target
            tree = ET.fromstring(archive.read(path))
            for cell in tree.findall('.//m:sheetData/m:row/m:c', NS):
                v = cell.find('m:v', NS)
                cells[(sheet.attrib['name'], cell.attrib['r'])] = {
                    'type': cell.attrib.get('t', 'n'),
                    'stored': v.text if v is not None else None,
                    'format': styles[int(cell.attrib.get('s', '0'))],
                }
        return cells


def collect_originals(extract, workbook=None):
    if workbook:
        metadata = load_display_metadata(workbook)
    else:
        provenance = json.loads((ROOT / 'datasets/source-workbook-metadata.json').read_text(encoding='utf-8'))
        assert sha256(extract) == provenance['source_extract_sha256'], 'Source extract checksum mismatch'
        metadata = {(r['source_sheet'], r['source_cell']): r for r in provenance['display_metadata']}
    originals = []
    counts = Counter()
    for sheet in json.loads(extract.read_text(encoding='utf-8')):
        name = sheet['sheet']['name']
        if name not in SHEETS:
            continue
        prefix, category, column, _ = SHEETS[name]
        for row in sheet['rows']:
            columns = {re.sub(r'\d+$', '', c['cell']): c for c in row['cells']}
            cell = columns.get(column)
            if cell is None or cell.get('value') is None:
                continue
            value = str(cell['value'])
            if not value.strip() or value == '消息内容':
                continue
            meta = metadata[(name, cell['cell'])]
            text = value
            changed = False
            if meta['type'] == 'n' and '%' in meta['format']:
                # The eight source cells use built-in format 10, two decimals.
                match = re.fullmatch(r'0(?:\.(0+))?%', meta['format'])
                if match is None:
                    raise ValueError(f'Unsupported percent display: {name}!{cell["cell"]}')
                places = len(match.group(1) or '')
                text = format(Decimal(value) * 100, f'.{places}f') + '%'
                changed = True
            role = columns.get('B', {}).get('value') if category == 'chat' else None
            if category == 'chat' and role not in ('发送', '接收'):
                raise ValueError(f'Missing source role: {name}!{cell["cell"]}')
            direction = 'sent' if role == '发送' else 'received'
            original_id = f'original_{prefix}_{cell["cell"]}'
            originals.append({
                'case_id': original_id, 'source_sheet': name, 'source_cell': cell['cell'],
                'source_category': category, 'source_stored_value': value,
                'source_number_format': meta['format'], 'display_format_applied': changed,
                'message_direction': direction,
                'direction_metadata_origin': 'source_role_column_B' if role else 'fixture_assumption_received',
                'sender_institution': '华夏理财' if direction == 'sent' else '对手机构',
                'raw_text': text, 'contains_image_placeholder': bool(re.search(r'\[/(?:pic|face)/', text)),
                'image_available': False,
            })
            counts[name] += 1
    assert dict(counts) == {name: spec[3] for name, spec in SHEETS.items()}, counts
    assert len(originals) == 963
    return originals


def load_annotations():
    spec = importlib.util.spec_from_file_location('manual_fixtures', ROOT / 'datasets/annotations.py')
    module = importlib.util.module_from_spec(spec)
    # compile/exec avoids writing a __pycache__ during data generation.
    exec(compile(Path(spec.origin).read_text(encoding='utf-8'), spec.origin, 'exec'), module.__dict__)
    return module


def canonical_text(text):
    return re.sub(r'\s+', '', text).casefold()


def build_cases(originals, annotations):
    by_source = {(r['source_sheet'], r['source_cell']): r for r in originals}
    cases, by_original = [], {}
    for a in annotations.ORIGINALS:
        raw = by_source[(a['source_sheet'], a['source_cell'])]
        assert raw['case_id'] not in by_original, raw['case_id']
        case = {
            'case_id': raw['case_id'], 'source_sheet': raw['source_sheet'], 'source_cell': raw['source_cell'],
            'sample_type': 'original', 'parent_case_id': None, 'split': None,
            'input': {'message_id': raw['case_id'], 'content_type': 'text', 'raw_text': raw['raw_text'],
                      'message_direction': raw['message_direction'], 'sender_institution': raw['sender_institution'],
                      'master_data_json': '[]'},
            'expected': deepcopy(a['expected']), 'annotation_note': a['annotation_note'],
        }
        if raw['direction_metadata_origin'] == 'fixture_assumption_received':
            case['annotation_note'] += ' 独立场景表无收发元数据，本夹具明确设为received；方向不取自工作表名称。'
        cases.append(case)
        by_original[case['case_id']] = case
    for a in annotations.EXPANDED:
        raw = by_source[(a['source_sheet'], a['source_cell'])]
        assert raw['case_id'] in by_original, ('Expansion needs annotated parent', a)
        direction = a['message_direction']
        cases.append({
            'case_id': a['case_id'], 'source_sheet': raw['source_sheet'], 'source_cell': raw['source_cell'],
            'sample_type': 'expanded', 'parent_case_id': raw['case_id'], 'split': None,
            'input': {'message_id': a['case_id'], 'content_type': 'text', 'raw_text': a['raw_text'],
                      'message_direction': direction, 'sender_institution': '华夏理财' if direction == 'sent' else '对手机构',
                      'master_data_json': '[]'},
            'expected': deepcopy(a['expected']), 'annotation_note': a['annotation_note'],
        })

    # Union exact/whitespace-equivalent content and every parent/child, including
    # unannotated source rows. A duplicate in another sheet cannot leak to test.
    union = {r['case_id']: r['case_id'] for r in originals}
    union.update({c['case_id']: c['case_id'] for c in cases})
    def find(key):
        while union[key] != key:
            union[key] = union[union[key]]
            key = union[key]
        return key
    def join(left, right):
        l, r = find(left), find(right)
        union[max(l, r)] = min(l, r)
    seen = {}
    for r in originals + [dict(case_id=c['case_id'], raw_text=c['input']['raw_text']) for c in cases]:
        key = canonical_text(r['raw_text'])
        if key in seen:
            join(r['case_id'], seen[key])
        else:
            seen[key] = r['case_id']
    for c in cases:
        if c['parent_case_id']:
            join(c['case_id'], c['parent_case_id'])
    def split(key):
        return 'test' if int(hashlib.sha256(find(key).encode()).hexdigest()[:8], 16) % 5 == 0 else 'dev'
    for c in cases:
        c['split'] = split(c['case_id'])
    for r in originals:
        r['split'] = split(r['case_id'])
        r['split_group'] = find(r['case_id'])
    return cases


def add_synthetic_images(cases, output, font_path):
    # The user explicitly authorized deterministic Pillow text rendering.
    # Images are never claimed to be original WeChat evidence.
    import PIL
    from PIL import Image, ImageDraw, ImageFont
    font = ImageFont.truetype(str(font_path), 32)
    selected = [
        'original_quote_lend_B2', 'expanded_unit_thousand_lower_借_sent',
        'expanded_tenor_month3_directed', 'expanded_tenor_month1_missing',
        'expanded_elements_no_direction', 'expanded_condition_two_tiers',
        'original_collateral_result_B5', 'original_collateral_result_B16',
        'expanded_bond_table_quantity', 'expanded_request_with_accounts',
    ]
    by_id = {c['case_id']: c for c in cases}
    directory = output / 'synthetic_images'
    directory.mkdir(parents=True, exist_ok=True)
    manifests = []
    for index, parent_id in enumerate(selected, 1):
        parent = by_id[parent_id]
        content = parent['input']['raw_text']
        lines = []
        for paragraph in content.split('\n'):
            line = ''
            for char in paragraph:
                if font.getlength(line + char) > 960:
                    lines.append(line)
                    line = char
                else:
                    line += char
            lines.append(line)
        canvas = Image.new('RGB', (1024, max(144, 64 + 48 * len(lines))), 'white')
        draw = ImageDraw.Draw(canvas)
        for line_index, line in enumerate(lines):
            draw.text((32, 24 + line_index * 48), line, fill='black', font=font)
        image_path = directory / f'synthetic_{index:02d}.png'
        canvas.save(image_path, format='PNG', compress_level=9)
        # Dataset image_paths are relative to workspace, never /tmp or source-XLSX paths.
        relative = image_path.resolve().relative_to(ROOT).as_posix()
        case_id = f'synthetic_image_{index:02d}'
        inp = deepcopy(parent['input'])
        inp.update(message_id=case_id, content_type='image', raw_text='', image_paths=[relative])
        cases.append({
            'case_id': case_id, 'source_sheet': parent['source_sheet'], 'source_cell': parent['source_cell'],
            'sample_type': 'synthetic_image', 'parent_case_id': parent_id, 'split': parent['split'],
            'input': inp, 'expected': deepcopy(parent['expected']), 'rendered_text': content,
            'annotation_note': '确定性Pillow文字渲染的合成PNG，绝非原始微信图；预期答案只复制已独立标注父文本。输入raw_text留空，rendered_text仅供数据审计，不能注入被测输入。',
        })
        with Image.open(image_path) as check:
            check.verify()
        manifests.append({'case_id': case_id, 'parent_case_id': parent_id, 'split': parent['split'],
                          'image_path': relative, 'sha256': sha256(image_path), 'width': canvas.width,
                          'height': canvas.height, 'rendered_text': content, 'origin': 'synthetic_text_rendering'})
    return {'renderer': 'Pillow', 'pillow_version': PIL.__version__, 'font_path': str(font_path),
            'font_sha256': sha256(font_path), 'font_size': 32, 'images': manifests}


def validate(originals, cases, contract):
    ids = set()
    source = {(r['source_sheet'], r['source_cell']): r for r in originals}
    allowed = {
        'REPO_QUOTE': contract['repo_defaults'], 'REPO_ELEMENTS': contract['repo_defaults'],
        'COLLATERAL_REQUEST': contract['request_defaults'],
        'COLLATERAL_RESULT': contract['bond_group_defaults'],
        'BOND_LIST': contract['bond_group_defaults'],
    }
    all_cases = {c['case_id']: c for c in cases}
    text_splits = defaultdict(set)
    for c in cases:
        assert c['case_id'] not in ids
        ids.add(c['case_id'])
        assert c['sample_type'] in ('original', 'expanded', 'synthetic_image')
        assert c['split'] in ('dev', 'test')
        inp, exp = c['input'], c['expected']
        assert inp['message_id'] == c['case_id']
        assert inp['master_data_json'] == '[]'
        text = c.get('rendered_text', inp['raw_text'])
        if c['sample_type'] == 'synthetic_image':
            assert inp['content_type'] == 'image' and inp['raw_text'] == ''
            for path in inp['image_paths']:
                assert not Path(path).is_absolute() and '..' not in Path(path).parts
                assert (ROOT / path).is_file()
        else:
            assert inp['content_type'] == 'text'
        assert inp['message_direction'] in ('sent', 'received')
        assert inp['sender_institution'] == ('华夏理财' if inp['message_direction'] == 'sent' else '对手机构')
        assert exp['processing_status'] in contract['statuses']
        assert set(exp['intents']) <= set(contract['intents'])
        assert exp['intents'] or exp['processing_status'] in ('unsupported', 'parse_error')
        assert len(exp['intents']) == len(set(exp['intents']))
        if exp['intents'] and exp['intents'] != ['CHAT']:
            assert set(exp['intents']) == {item['kind'] for item in exp['items']}
        if c['sample_type'] == 'original':
            assert not c['parent_case_id']
            assert inp['raw_text'] == source[(c['source_sheet'], c['source_cell'])]['raw_text']
        else:
            parent = all_cases[c['parent_case_id']]
            assert parent['split'] == c['split']
            if c['sample_type'] == 'expanded':
                assert parent['sample_type'] == 'original'
            else:
                assert parent['sample_type'] in ('original', 'expanded')
                assert c['expected'] == parent['expected'] and text == parent['input']['raw_text']
        text_splits[canonical_text(text)].add(c['split'])
        if exp['intents'] == ['CHAT']:
            assert exp['items'] == []
        if re.fullmatch(r'\d+(?:\.\d+)?', text.strip()):
            assert exp['intents'] == ['CHAT'] and exp['items'] == []
        unresolved = False
        for item in exp['items']:
            kind = item['kind']
            assert kind in allowed, kind
            assert set(item) <= set(allowed[kind]) | {'kind', 'evidence_text'}, set(item) - set(allowed[kind])
            assert kind in contract['intents'] and kind in exp['intents']
            full = {**allowed[kind], **item}
            if kind == 'COLLATERAL_REQUEST':
                assert full['request_kind'] in ('request', 'consultation', 'future', 'negation', 'completed')
            if kind in ('REPO_QUOTE', 'REPO_ELEMENTS'):
                fd, hd = full['funding_direction'], full['huaxia_repo_direction']
                if fd is None:
                    assert hd is None
                    unresolved = True
                else:
                    assert fd in ('借', '出') and hd in ('正回购', '逆回购')
                    subject = full['direction_subject']
                    assert subject in ('sender', 'huaxia', 'counterparty')
                    own = subject == 'huaxia' or (subject == 'sender' and inp['message_direction'] == 'sent')
                    assert hd == ('正回购' if (fd == '借') == own else '逆回购')
                for key in ('tenor', 'tenor_min', 'tenor_max'):
                    assert full[key] is None or re.fullmatch(r'[1-9]\d*[DMY]', full[key]), (c['case_id'], key)
                for key in ('rate_pct', 'amount_wan', 'amount_min_wan', 'amount_max_wan', 'min_ticket_wan'):
                    assert full[key] is None or (type(full[key]) in (int, float) and full[key] >= 0)
                for tag in full['tags']:
                    assert tag in text, (c['case_id'], 'tag', tag)
                if full['amount_parts_wan']:
                    assert full['amount_wan'] is None, (c['case_id'], 'Do not sum parts')
                for condition in full['pricing_conditions']:
                    assert set(condition) <= {'amount_lt_wan', 'amount_gte_wan', 'add_bp', 'rate_pct'}
            for key, value in item.items():
                if key.endswith('_raw') and value is not None:
                    assert value in text, (c['case_id'], key, value)
            for bond in item.get('bond_items', []):
                assert set(bond) <= set(contract['bond_defaults']), (c['case_id'], bond)
                if bond.get('bond_code') is not None:
                    assert isinstance(bond['bond_code'], str) and '.' not in bond['bond_code'], (c['case_id'], 'Split market suffix from code')
                    if bond['bond_code'] + '.IB' in text:
                        assert bond.get('market') == 'IB', (c['case_id'], 'Preserve explicit IB market')
                for key in ('bond_code', 'bond_name_raw', 'discount_raw', 'reason_raw', 'rating'):
                    if bond.get(key) is not None:
                        assert bond[key] in text, (c['case_id'], key, bond[key])
                assert bond.get('eligibility') in ('通过', '不通过', None)
                assert bond.get('discount_ratio') is None or 0 <= bond['discount_ratio'] <= 1
                assert bond.get('perpetual_flag') is None or type(bond['perpetual_flag']) is bool
                for key in ('face_amount_wan', 'quantity', 'discounted_amount_wan'):
                    assert bond.get(key) is None or (type(bond[key]) in (int, float) and bond[key] >= 0)
        if unresolved:
            assert exp['processing_status'] == 'direction_unresolved', c['case_id']
        if exp['processing_status'] == 'direction_unresolved':
            assert unresolved, c['case_id']
    assert all(len(s) == 1 for s in text_splits.values())
    assert len(cases) >= 200
    assert {i for c in cases for i in c['expected']['intents']} == set(contract['intents'])
    for split in ('dev', 'test'):
        assert {i for c in cases if c['split'] == split for i in c['expected']['intents']} == set(contract['intents'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--extract', type=Path, default=DEFAULT_EXTRACT)
    parser.add_argument('--workbook', type=Path, help='Optional original XLSX for live display-metadata cross-check')
    parser.add_argument('--output', type=Path, default=ROOT / 'datasets')
    parser.add_argument('--synthetic-images', action='store_true', help='Add 10 deterministic PNG fixtures; requires Pillow')
    parser.add_argument('--font', type=Path, default=Path('/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc'))
    args = parser.parse_args()
    contract = json.loads((ROOT / 'schemas/contract.json').read_text(encoding='utf-8'))
    originals = collect_originals(args.extract, args.workbook)
    annotations = load_annotations()
    cases = build_cases(originals, annotations)
    image_manifest = add_synthetic_images(cases, args.output, args.font) if args.synthetic_images else None
    validate(originals, cases, contract)
    gold = {c['case_id']: c for c in cases}
    unannotated = []
    for r in originals:
        if r['case_id'] in gold:
            continue
        reason = annotations.DEFERRED.get((r['source_sheet'], r['source_cell']))
        if not reason:
            reason = ('消息含图片或表情占位，未获得原图；尚未逐项人工标注可见文字。' if r['contains_image_placeholder'] else
                      '未完成该条单消息的逐字段人工标注；不能借用前后聊天、整段询价结果或主数据历史补答案。')
        unannotated.append({**r, 'gold_status': 'not_annotated', 'reason': reason})
    provenance = json.loads((ROOT / 'datasets/source-workbook-metadata.json').read_text(encoding='utf-8'))
    coverage = {
        'schema_version': contract['schema_version'], 'annotation_method': '固定人工语义标注；无被测代码/模型调用；构建器仅展开夹具与校验',
        'source_workbook': str(args.workbook or provenance['source_workbook']),
        'source_workbook_sha256': sha256(args.workbook) if args.workbook else provenance['source_workbook_sha256'],
        'source_extract': str(args.extract), 'source_extract_sha256': sha256(args.extract),
        'contract_sha256': sha256(ROOT / 'schemas/contract.json'),
        'annotations_sha256': sha256(ROOT / 'datasets/annotations.py'),
        'build_script_sha256': sha256(__file__),
        'source_workbook_metadata_sha256': sha256(ROOT / 'datasets/source-workbook-metadata.json'),
        'prompt_contract_sha256': sha256(ROOT / 'prompts/extract.txt'),
        'original_total': len(originals), 'original_by_sheet': dict(Counter(r['source_sheet'] for r in originals)),
        'original_unique_visible_text': len({canonical_text(r['raw_text']) for r in originals}),
        'independent_scenario_rows': 115,
        'independent_scenario_gold': sum(c['sample_type'] == 'original' and not c['source_sheet'].startswith('询价') for c in cases),
        'gold_total': len(cases), 'gold_by_sample_type': dict(Counter(c['sample_type'] for c in cases)),
        'gold_original_by_sheet': dict(Counter(c['source_sheet'] for c in cases if c['sample_type'] == 'original')),
        'gold_by_split': dict(Counter(c['split'] for c in cases)),
        'gold_by_intent': dict(Counter(i for c in cases for i in c['expected']['intents'])),
        'gold_by_status': dict(Counter(c['expected']['processing_status'] for c in cases)),
        'gold_by_direction_metadata': dict(Counter(c['input']['message_direction'] for c in cases)),
        'gold_by_content_type': dict(Counter(c['input']['content_type'] for c in cases)),
        'unannotated_original_total': len(unannotated),
        'unannotated_by_sheet': dict(Counter(r['source_sheet'] for r in unannotated)),
        'unannotated_reasons': dict(Counter(r['reason'] for r in unannotated)),
        'percent_display_recovery': [{'source_sheet': r['source_sheet'], 'source_cell': r['source_cell'],
                                      'stored': r['source_stored_value'], 'display': r['raw_text']}
                                     for r in originals if r['display_format_applied']],
        'original_image_placeholder_count': sum(r['contains_image_placeholder'] for r in originals),
        'source_images_used': 0,
        'split_policy': '父子与去空白忽略大小写后的重复全文连通分组；组ID SHA256首8位mod5=0为test，其余dev。不声称整个聊天会话隔离。',
        'expected_semantics': '省略字段等于contract默认值，参与评分；证据文本由guard检查原文依据，不要求逐字匹配gold。',
        'item_kind_enum': [i for i in contract['intents'] if i != 'CHAT'],
        'limitations': [
            '115为独立场景表行数，含重复文本，不声称115种互异语义。',
            '独立场景表未记录收发，原始gold采用明确received夹具；原文方向不明时不从表名推断。',
            '未标注原始逐行列于unannotated_originals.jsonl；没有全量标准答案。',
            '图片路径是文本占位，未读取或宣称拥有图片。含可读表格的文本只标注文字。',
            '全部为空主数据，不验证历史推断、主数据匹配或真实业务验收。合成图片只验证本地产物可读取，不代表视觉模型已通过。',
            '本任务只校验数据结构与固定标签，不运行被测提取器，不报告模型准确率。',
        ],
        'validation': {'structure_and_labels': 'passed', 'parent_split_consistency': 'passed',
                       'normalized_duplicate_split_consistency': 'passed', 'raw_source_count': 'passed',
                       'formal_kind_enum': 'passed', 'all_six_intents_each_split': 'passed',
                       'eligibility_enum': 'passed', 'raw_fields_are_source_substrings': 'passed',
                       'bond_code_market_separation': 'passed'},
    }
    args.output.mkdir(parents=True, exist_ok=True)
    image_cases = [c for c in cases if c['sample_type'] == 'synthetic_image']
    for name, rows in [('original_messages.jsonl', originals), ('gold.jsonl', cases),
                       ('images.jsonl', image_cases), ('unannotated_originals.jsonl', unannotated)]:
        (args.output / name).write_text(''.join(dumps(r) + '\n' for r in rows), encoding='utf-8')
    deferred = {r['case_id']: r for r in unannotated}
    with (args.output / '原始语料-预期JSON-来源.csv').open('w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(['case_id', 'sample_type', 'parent_case_id', 'split', '原始语料', '预期JSON', '来源', 'source_sheet', 'source_cell', '标注状态', '说明'])
        for raw in originals:
            case = gold.get(raw['case_id'])
            writer.writerow([raw['case_id'], 'original', '', raw['split'], raw['raw_text'],
                             dumps(case['expected']) if case else '', f"{raw['source_sheet']}!{raw['source_cell']}",
                             raw['source_sheet'], raw['source_cell'], 'gold' if case else 'not_annotated',
                             case['annotation_note'] if case else deferred[raw['case_id']]['reason']])
        for c in cases:
            if c['sample_type'] != 'original':
                writer.writerow([c['case_id'], c['sample_type'], c['parent_case_id'], c['split'], c.get('rendered_text', c['input']['raw_text']),
                                 dumps(c['expected']), f"{c['source_sheet']}!{c['source_cell']}", c['source_sheet'], c['source_cell'], 'gold', c['annotation_note']])
    (args.output / 'coverage.json').write_text(json.dumps(coverage, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    if image_manifest is not None:
        (args.output / 'synthetic-images-manifest.json').write_text(json.dumps(image_manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    generated = ['original_messages.jsonl', 'gold.jsonl', 'images.jsonl', 'unannotated_originals.jsonl',
                 '原始语料-预期JSON-来源.csv', 'coverage.json']
    if image_manifest is not None:
        generated += ['synthetic-images-manifest.json'] + [str(Path(r['image_path']).relative_to(args.output.resolve().relative_to(ROOT)))
                                                         for r in image_manifest['images']]
    manifest = {
        'source_xlsx_sha256': coverage['source_workbook_sha256'],
        'source_extract_sha256': coverage['source_extract_sha256'],
        'contract_sha256': coverage['contract_sha256'],
        'build_script_sha256': coverage['build_script_sha256'],
        'annotations_sha256': coverage['annotations_sha256'],
        'files': {name: sha256(args.output / name) for name in generated},
    }
    (args.output / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({k: coverage[k] for k in ('original_total', 'gold_total', 'gold_by_sample_type', 'independent_scenario_gold', 'unannotated_original_total', 'gold_by_split')}, ensure_ascii=False))


if __name__ == '__main__':
    main()
