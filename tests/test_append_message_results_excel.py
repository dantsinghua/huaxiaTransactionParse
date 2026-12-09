"""独立文件回读自检，仅临时合成夹具；不调用产品解析器/模型/gold。"""
import copy
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile

from scripts import append_message_results_excel as exporter
from scripts.export_excel_results import Workbook

NS = {'s': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}


def read_book(path):
    """独立实现关系映射、inline/shared文本读取及分片重组。"""
    with zipfile.ZipFile(path) as archive:
        parts = {n: archive.read(n) for n in archive.namelist()}
    targets = {n.get('Id'): n.get('Target') for n in ET.fromstring(parts['xl/_rels/workbook.xml.rels'])}
    sheets, cells = {}, {}
    shared = []
    if 'xl/sharedStrings.xml' in parts:
        shared = [''.join(t.text or '' for t in si.findall('.//s:t', NS))
                  for si in ET.fromstring(parts['xl/sharedStrings.xml'])]
    for s in ET.fromstring(parts['xl/workbook.xml']).find('s:sheets', NS):
        target = targets[s.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id')]
        name = s.get('name')
        root = ET.fromstring(parts[target.lstrip('/') if target.startswith('/') else 'xl/' + target])
        sheets[name] = root
        values = {}
        for c in root.findall('s:sheetData/s:row/s:c', NS):
            if c.get('t') == 'inlineStr':
                value = ''.join(t.text or '' for t in c.findall('.//s:t', NS))
                value = re.sub(r'_x([0-9a-fA-F]{4})_', lambda m: chr(int(m[1], 16)), value)
            elif c.get('t') == 's':
                value = shared[int(c.findtext('s:v', namespaces=NS))]
            else:
                value = c.findtext('s:v', default='', namespaces=NS)
            values[c.get('r')] = value
        cells[name] = values
    return parts, sheets, cells


def rows(cells):
    headers = {re.sub(r'\d+$', '', ref): value.split('\n')[-1] for ref, value in cells.items() if re.search(r'\d+$', ref)[0] == '1'}
    numbers = sorted({int(re.search(r'\d+$', ref)[0]) for ref in cells} - {1})
    return [{key: cells.get(col + str(n), '') for col, key in headers.items()} for n in numbers]


class AppendMessageExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='append-message-export-fixture-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'source.xlsx'
        self.messages = self.root / 'messages.jsonl'
        self.input = self.root / 'input.jsonl'
        self.originals = [dict(case_id=f'case-{i}', source_sheet='来源表', source_cell=f'A{i+4}',
                               raw_text=text, source_stored_value=text, arbitrary_metadata={'i': i})
                          for i, text in enumerate(['=报价\r\n出 _x0041_', '调用失败', '没有本轮执行'], 1)]
        book = Workbook('临时导出自检，非真实模型结果')
        book.sheet('来源表', [('raw_text', '消息'), ('meta', '保留元数据')],
                   [dict(raw_text=m['raw_text'], meta='原值') for m in self.originals])
        for index in range(6):
            book.sheet(f'保留表{index}', [('x', '原列')], [dict(x=index)])
        book.save(self.source)
        with zipfile.ZipFile(self.source) as archive:
            parts = {name: archive.read(name) for name in archive.namelist()}
        sheet = parts['xl/worksheets/sheet1.xml'].decode()
        # 原有公式及明确cache，既有错误仅作保留检查，禁止重算或清空。
        sheet = sheet.replace('</row>', '<c r="C1" s="7"><f>SUM(1,2)</f><v>3</v></c></row>', 1)
        sheet = sheet.replace('</sheetData>', '<row r="8"><c r="A8" t="e"><f>1/0</f><v>#DIV/0!</v></c></row></sheetData>')
        sheet = sheet.replace('A1:B7', 'A1:C8')
        # 模拟真实OOXML中需转义的字面_x0041_。
        sheet = sheet.replace('_x0041_', '_x005F_x0041_')
        parts['xl/worksheets/sheet1.xml'] = sheet.encode()
        with zipfile.ZipFile(self.source, 'w', zipfile.ZIP_DEFLATED) as archive:
            for name, data in parts.items():
                archive.writestr(name, data)
        bond = {'bond_code': '001234', 'bond_name_raw': '临时券', 'eligibility': None}
        collateral = dict(kind='COLLATERAL_REQUEST', request_kind='request', borrower_account_raw=None,
                          lender_account_raw='临时出资户', tenor='7D', bond_items=[bond, {'bond_code': None}],
                          record_id='test-record', source_message_ids=['run-message-1'],
                          extraction_status='needs_review', verification_status='not_executed',
                          issues=[{'code': 'fixture-only'}], meta={'fixture': True}, unknown_extra=['保留'])
        self.result = dict(message_intents=['REPO_QUOTE', 'COLLATERAL_REQUEST'],
                           quote_results=[{'fields': {'tenor': '1D', 'amount_wan': 0, 'rate_pct': 1.5}},
                                          {'fields': {'tenor': '7D', 'our_account_raw': None}}],
                           message_items=[{'kind': 'REPO_QUOTE', 'tenor': '14D'}, copy.deepcopy(collateral)],
                           current_results=[{'inquiry_id': 'old', 'fields': {'tenor': '30D'}}],
                           final_results=[{'fields': {'tenor': '90D'}}], collateral_results=[collateral])
        self.records = [dict(source_sheet='来源表', source_cell='A5', message_id='run-message-1',
                             raw_text=self.originals[0]['raw_text'], execution='succeeded', result=self.result,
                             evidence=dict(workflow_run_id='fixture-run-1', workflow_id='fixture-workflow', elapsed_seconds=.25)),
                        dict(source_sheet='来源表', source_cell='A6', message_id='run-message-2',
                             raw_text=self.originals[1]['raw_text'], execution='failed', result=None,
                             evidence=dict(workflow_run_id=None, workflow_id=None, elapsed_seconds=1), error='FixtureTimeout')]
        self.write(self.messages, self.originals)
        self.write(self.input, self.records)

    @staticmethod
    def write(path, values):
        path.write_text(''.join(json.dumps(v, ensure_ascii=False) + '\n' for v in values), encoding='utf-8')

    def export(self, name='output'):
        return exporter.export(self.input, self.root / name, self.source, self.messages)

    def test_independent_roundtrip_preserves_source_and_public_fields(self):
        before = self.source.read_bytes()
        _, original_sheets, _ = read_book(self.source)
        report = self.export()
        parts, sheets, cells = read_book(report['output_path'])
        self.assertTrue(report['passed'])
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(list(sheets)[:7], list(original_sheets))
        for name, original in original_sheets.items():
            old = {c.get('r'): ET.tostring(c) for c in original.findall('s:sheetData/s:row/s:c', NS)}
            new = {c.get('r'): ET.tostring(c) for c in sheets[name].findall('s:sheetData/s:row/s:c', NS)}
            for ref, value in old.items():
                self.assertEqual(value, new[ref], (name, ref))
        with zipfile.ZipFile(self.source) as archive:
            self.assertEqual(parts['_rels/.rels'], archive.read('_rels/.rels'))
        self.assertEqual(report['original_formulas_and_caches_verified'], 2)
        self.assertEqual(report['inherited_error_cells'], 1)
        self.assertEqual(report['new_formula_errors'], 0)
        messages = rows(cells['逐消息解析明细'])
        self.assertEqual([r['execution'] for r in messages], ['succeeded', 'failed', '未执行'])
        self.assertEqual(messages[0]['quote_tenor'], '[1] "1D"\n[2] "7D"')
        self.assertEqual(messages[0]['raw_text'], self.originals[0]['raw_text'])
        self.assertEqual(json.loads(messages[0]['result_json']), self.result)
        self.assertEqual(json.loads(messages[1]['result_json']), None)
        self.assertEqual(messages[2]['result_json'], '')
        self.assertEqual(messages[2]['workflow_run_id'], '')
        items = rows(cells['逐分项明细'])
        by_path = {r['result_path']: r for r in items}
        self.assertEqual(by_path['result.message_items[0]']['tenor'], '14D')
        self.assertEqual(by_path['result.current_results[0]']['tenor'], '30D')
        self.assertEqual(by_path['result.final_results[0]']['tenor'], '90D')
        self.assertEqual(by_path['result.collateral_results[0]']['verification_status'], 'not_executed')
        bonds = rows(cells['逐券明细'])
        self.assertEqual(len(bonds), 4)  # 本条抽取与公共快照分别保留，不能合并。
        self.assertEqual([r['bond_code'] for r in bonds], ['001234', '', '001234', ''])
        self.assertTrue(all(r['eligibility'] == '' for r in bonds))
        source = cells['来源表']
        status_col = next(re.sub(r'\d+$', '', ref) for ref, value in source.items() if value == '本轮执行状态\nexecution')
        self.assertEqual([source[status_col + str(r)] for r in [5, 6, 7]], ['succeeded', 'failed', '未执行'])

    def test_long_json_emoji_and_literal_fragment_marker_roundtrip(self):
        self.records[0]['result']['long_unknown'] = '证据😀\r\n' * 13000
        self.records[0]['result']['literal'] = '【分片:J000001】'
        self.write(self.input, self.records)
        report = self.export()
        _, _, cells = read_book(report['output_path'])
        message = rows(cells['逐消息解析明细'])[0]
        self.assertTrue(message['result_json'].startswith('【分片:'))
        chunks = rows(cells['完整JSON分片'])
        ident = re.match(r'【分片:([^】]+)】', message['result_json'])[1]
        selected = sorted((r for r in chunks if r['fragment_id'] == ident), key=lambda r: int(r['part']))
        joined = ''.join(r['text'] for r in selected)
        self.assertEqual(json.loads(joined), self.records[0]['result'])
        self.assertEqual(hashlib.sha256(joined.encode()).hexdigest(), selected[0]['sha256'])
        for sheet in cells.values():
            self.assertTrue(all(len(value.encode('utf-16-le')) // 2 <= 32767 for value in sheet.values()))

    def test_fail_closed_bad_mapping_duplicate_and_missing_run_evidence(self):
        mutations = [lambda r: r[0].update(source_cell='A99'),
                     lambda r: r.append(copy.deepcopy(r[0])),
                     lambda r: r[0].update(raw_text='错配原文'),
                     lambda r: r[0]['evidence'].pop('workflow_run_id'),
                     lambda r: r[0]['result'].update(collateral_results={}),
                     lambda r: r[0]['result']['collateral_results'][0].update(bond_items=[None])]
        for index, mutate in enumerate(mutations):
            with self.subTest(index=index):
                records = copy.deepcopy(self.records)
                mutate(records)
                self.write(self.input, records)
                with self.assertRaises(ValueError):
                    self.export(str(index))
                self.assertFalse((self.root / str(index)).exists())

    def test_existing_directory_refused_and_empty_input_marks_all_unexecuted(self):
        self.write(self.input, [])
        report = self.export()
        self.assertEqual(report['execution_counts'], {'未执行': 3})
        data = Path(report['output_path']).read_bytes()
        with self.assertRaises(FileExistsError):
            self.export()
        self.assertEqual(data, Path(report['output_path']).read_bytes())

    def test_cli_with_temporary_fixture(self):
        run = subprocess.run([sys.executable, str(Path(exporter.__file__)), '--input', str(self.input),
                              '--output-dir', str(self.root / 'cli'), '--source-workbook', str(self.source),
                              '--messages', str(self.messages)], capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        report = json.loads(run.stdout)
        self.assertTrue(report['passed'])
        self.assertEqual(report['input_records'], 2)
        self.assertEqual(json.loads((self.root / 'cli/export-verification.json').read_text()), report)

    @unittest.skipUnless(bool(exporter.DEFAULT_SOURCE and exporter.DEFAULT_SOURCE.exists()), '真实原表当前不可用')
    def test_original_seven_sheet_template_with_two_fixture_records_only(self):
        # 输入仍是两条明确的合成证据，输出只存在于TemporaryDirectory中。
        originals = exporter.read_jsonl(exporter.ROOT / 'datasets/original_messages.jsonl')
        for record, original in zip(self.records, originals):
            record.update({k: original[k] for k in ('source_sheet', 'source_cell', 'raw_text')})
        self.write(self.input, self.records)
        report = exporter.export(self.input, self.root / 'original-template-fixture', exporter.DEFAULT_SOURCE)
        self.assertEqual(report['original_sheet_count'], 7)
        self.assertEqual(report['output_message_records'], 963)
        self.assertEqual(report['execution_counts'], {'succeeded': 1, 'failed': 1, '未执行': 961})
        self.assertEqual(report['original_formulas_and_caches_verified'], 110)
        self.assertTrue(report['complete_json_roundtrip'])


if __name__ == '__main__':
    unittest.main()
