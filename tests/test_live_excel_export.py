"""Exporter-only tests with temporary synthetic responses; no model is executed.

The real_dify_workflow marker emulates batch_test's on-disk schema, not real evidence.
Every fixture summary explicitly states its synthetic provenance. No fixture is delivered.
"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile

from scripts import export_live_excel_results as live


def document(status='success', **fields):
    return {'processing_status': status, 'intents': ['REPO_QUOTE'],
            'items': [{'kind': 'REPO_QUOTE', 'funding_direction': '出',
                       'huaxia_repo_direction': '正回购', 'tenor': '1M',
                       'amount_wan': 20000, 'rate_pct': 1.54, **fields}]}


def response(case_id='text', actual=None, error=None, exact=True, diffs=None):
    return {'case_id': case_id, 'actual': document() if actual is None else actual,
            'error': error, 'elapsed_seconds': 1.25, 'request_seconds': 1.0,
            'queue_seconds': .25, 'dify_elapsed_seconds': .9,
            'score': {'exact_match': exact, 'diffs': diffs or []}}


def sheet(book, name):
    return next(sheet for sheet in book.sheets if sheet['name'] == name)


class LiveExcelExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='synthetic-export-logic-only-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.gold = [
            {'case_id': 'text', 'sample_type': 'expanded', 'input': {'raw_text': '=借\r\n出1M 2亿1.54%', 'content_type': 'text'},
             'expected': document(), 'annotation_note': 'Synthetic exporter fixture, not a model run'},
            {'case_id': 'image', 'sample_type': 'synthetic_image', 'input': {'raw_text': '', 'content_type': 'image', 'image_paths': ['synthetic.png']},
             'rendered_text': 'AUDIT ONLY: 出1M 2亿1.54%', 'expected': document()},
            {'case_id': 'missing', 'input': {'raw_text': '未执行样本', 'content_type': 'text'}, 'expected': document()},
        ]
        self.gold_path = self.root / 'gold.jsonl'
        self.write_jsonl(self.gold_path, self.gold)

    @staticmethod
    def write_jsonl(path, rows):
        path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows), encoding='utf-8')

    def run_dir(self, name, rows, **summary_fields):
        path = self.root / name
        path.mkdir(parents=True)
        self.write_jsonl(path / 'results.jsonl', rows)
        summary = {'execution_mode': 'real_dify_workflow', 'samples': len(rows),
                   'exact_accuracy': sum(row['score']['exact_match'] for row in rows) / len(rows),
                   'requested_rps': 1, 'completed_rps': .7, 'latency_max_seconds': 1.25,
                   'dataset_sha256': 'synthetic-fixture-subset-hash',
                   'notes': ['SYNTHETIC EXPORT LOGIC FIXTURE ONLY; NOT A REAL MODEL TEST'], **summary_fields}
        (path / 'summary.json').write_text(json.dumps(summary), encoding='utf-8')
        return path

    def books(self, paths):
        runs = [live.load_run(path, suite, {case['case_id'] for case in self.gold}) for path, suite in paths]
        return live.build_books(self.gold, runs)

    def test_multirun_same_case_never_overwritten_and_metrics_not_pooled(self):
        first = self.run_dir('a/run', [response()])
        second = self.run_dir('b/run', [response(exact=False)])
        load = self.run_dir('load', [response()], requested_rps=10)
        test, parsed = self.books([(first, '功能'), (second, '功能'), (load, '压测')])
        rows = sheet(test, '功能逐条结果')['rows']
        self.assertEqual(len(rows), 2)
        self.assertEqual({row['run_id'] for row in rows}, {str(first), str(second)})
        metrics = [row for row in sheet(test, '功能指标（逐run）')['rows'] if row['metric'] == 'exact_accuracy']
        self.assertEqual([row['value'] for row in metrics], [1, 0])
        self.assertEqual(len(sheet(test, '压测逐条结果')['rows']), 1)
        self.assertEqual(len([row for row in sheet(parsed, '回购报价')['rows'] if row['result_basis'] == 'Dify实际输出记录']), 3)
        self.assertEqual({row['case_id'] for row in sheet(test, '功能未运行')['rows']}, {'image', 'missing'})

    def test_actual_standard_and_failure_details_stay_separate(self):
        diffs = [{'field': 'items[0].amount_wan', 'expected': 20000, 'actual': 123}]
        path = self.run_dir('wrong', [response(actual=document(amount_wan=123), exact=False, diffs=diffs)])
        test, parsed = self.books([(path, '功能')])
        rows = [row for row in sheet(parsed, '回购报价')['rows'] if row['case_id'] == 'text']
        self.assertEqual([(row['result_basis'], row['amount_wan']) for row in rows], [('Dify实际输出记录', 123), ('标准答案', 20000)])
        failure = sheet(test, '失败及差异')['rows'][0]
        self.assertEqual(failure['raw_text'], self.gold[0]['input']['raw_text'])
        self.assertEqual(failure['diffs'], diffs)
        self.assertEqual(json.loads(failure['actual_json'])['items'][0]['amount_wan'], 123)
        self.assertEqual(sheet(test, '字段差异')['rows'][0]['actual_value'], '123')

    def test_call_failure_parse_failure_unknown_direction_and_missing_are_distinct(self):
        failure = {'processing_status': 'parse_error', 'intents': [], 'items': [], 'issues': ['TimeoutError']}
        cases = [response(error='TimeoutError', actual=failure, exact=False),
                 response(actual=failure, exact=False),
                 response(actual=document('direction_unresolved', funding_direction=None, huaxia_repo_direction=None))]
        path = self.run_dir('states', cases)
        test, parsed = self.books([(path, '功能')])
        rows = sheet(test, '功能逐条结果')['rows']
        self.assertEqual([row['run_status'] for row in rows], ['模型调用失败', '模型解析失败', '方向未知'])
        self.assertEqual(rows[0]['actual_basis'], '批测器错误兜底（非模型识别）')
        self.assertEqual(rows[0]['error'], 'TimeoutError')
        self.assertEqual(sheet(test, '功能未运行')['rows'][0]['run_status'], '未运行')
        actual = [row for row in sheet(parsed, '回购报价')['rows'] if row['result_basis'] == 'Dify实际输出记录'][0]
        self.assertIsNone(actual['huaxia_repo_direction'])
        self.assertEqual(actual['amount_wan'], 20000)

    def test_image_audit_never_fills_input_or_transcription(self):
        path = self.run_dir('images', [response('image')])
        test, _ = self.books([(path, '功能')])
        row = sheet(test, '功能逐条结果')['rows'][0]
        self.assertEqual(row['raw_text'], '')
        self.assertEqual(row['rendered_text'], self.gold[1]['rendered_text'])
        self.assertIsNone(row['transcription'])
        actual = document()
        actual['transcription'] = 'MODEL FIELD FROM SYNTHETIC RESPONSE'
        second = self.run_dir('with-transcription', [response('image', actual=actual)])
        test, _ = self.books([(second, '功能')])
        self.assertEqual(sheet(test, '功能逐条结果')['rows'][0]['transcription'], actual['transcription'])

    def test_misclassified_intent_bonds_parts_and_conditions_are_preserved(self):
        actual = {'processing_status': 'success', 'intents': ['BOND_LIST'],
                  'items': [{'kind': 'BOND_LIST', 'bond_items': [{'bond_code': '032380746', 'discount_ratio': .95}],
                             'amount_parts_wan': [0, 100], 'pricing_conditions': [{'rate_pct': 1.54, 'add_bp': 0}]}]}
        path = self.run_dir('nested', [response(actual=actual, exact=False)])
        _, parsed = self.books([(path, '功能')])
        self.assertEqual(sheet(parsed, '债券明细')['rows'][0]['bond_code'], '032380746')
        self.assertEqual(sheet(parsed, '债券明细')['rows'][0]['discount_ratio'], .95)
        self.assertEqual([row['part_amount_wan'] for row in sheet(parsed, '明示金额分笔')['rows']], [0, 100])
        self.assertEqual(sheet(parsed, '条件定价')['rows'][0]['rate_pct'], 1.54)
        self.assertEqual(sheet(parsed, '债券清单')['rows'][0]['result_basis'], 'Dify实际输出记录')
        self.assertTrue(all(row['result_basis'] == '标准答案' for row in sheet(parsed, '回购报价')['rows']))

    def test_export_exactly_three_files_full_readback_and_inputs_unchanged(self):
        actual = document(bond_items=[{'bond_code': '032380746', 'discount_ratio': .95}])
        path = self.run_dir('functional', [response(actual=actual)])
        inputs = [self.gold_path, path / 'results.jsonl', path / 'summary.json']
        before = {str(item): item.read_bytes() for item in inputs}
        out = self.root / 'output'
        report = live.export_results([path], [], out, self.gold_path)
        self.assertEqual(len(list(out.iterdir())), 3)
        self.assertTrue(report['inputs_unchanged'])
        self.assertEqual(before, {str(item): item.read_bytes() for item in inputs})
        self.assertTrue(all(item['roundtrip_cells_checked'] > 0 and item['validation'] == 'passed' for item in report['files']))
        with zipfile.ZipFile(out / '华夏理财_真实解析字段结果.xlsx') as archive:
            cells = [cell for name in archive.namelist() if name.startswith('xl/worksheets/')
                     for cell in ET.fromstring(archive.read(name)).findall('.//{' + live.NS + '}c')]
            code = [cell for cell in cells if ''.join(cell.itertext()) == '032380746']
            self.assertTrue(code)
            self.assertTrue(all(cell.get('t') == 'inlineStr' for cell in code))
            self.assertFalse(any(cell.find('{' + live.NS + '}f') is not None for cell in cells))
            for raw, style_ids in [('1.54', {'9', '10'}), ('0.95', {'11', '12'})]:
                self.assertTrue(any(cell.get('s') in style_ids and ''.join(cell.itertext()) == raw for cell in cells))

    def test_existing_output_and_source_directory_are_protected(self):
        path = self.run_dir('input', [response()])
        with self.assertRaisesRegex(ValueError, 'source run'):
            live.export_results([path], [], path, self.gold_path)
        out = self.root / 'protected'
        out.mkdir()
        target = out / '导出核验.json'
        target.write_text('DO NOT OVERWRITE')
        with self.assertRaises(FileExistsError):
            live.export_results([path], [], out, self.gold_path)
        self.assertEqual(target.read_text(), 'DO NOT OVERWRITE')
        self.assertEqual(len(list(out.iterdir())), 1)

    def test_reject_nonlive_unknown_case_incomplete_and_duplicate_runs(self):
        for name, rows, fields, message in [
            ('saved', [response()], {'execution_mode': 'score_saved_outputs'}, 'Not a real'),
            ('unknown', [response('unknown')], {}, 'Unknown gold'),
            ('incomplete', [response()], {'samples': 2}, 'sample count'),
        ]:
            with self.subTest(name=name):
                path = self.run_dir(name, rows, **fields)
                with self.assertRaisesRegex(ValueError, message):
                    live.export_results([path], [], self.root / (name + '-output'), self.gold_path)
        path = self.run_dir('duplicate', [response()])
        with self.assertRaisesRegex(ValueError, 'Duplicate run'):
            live.export_results([path], [path], self.root / 'out', self.gold_path)
        with self.assertRaisesRegex(ValueError, 'At least one'):
            live.export_results([], [], self.root / 'out', self.gold_path)

    def test_overlong_input_fails_before_deliverables_not_truncated(self):
        self.gold[0]['input']['raw_text'] = 'x' * 32768
        self.write_jsonl(self.gold_path, self.gold)
        path = self.run_dir('long', [response()])
        out = self.root / 'long-output'
        with self.assertRaisesRegex(ValueError, 'cell limit'):
            live.export_results([path], [], out, self.gold_path)
        self.assertFalse(out.exists())

    def test_load_only_does_not_claim_functional_execution_or_ten_rps(self):
        path = self.run_dir('load-only', [response()], requested_rps=2)
        test, _ = self.books([(path, '压测')])
        self.assertEqual(len(sheet(test, '功能未运行')['rows']), len(self.gold))
        self.assertEqual(sheet(test, '功能指标（逐run）')['rows'][0]['value'], '未运行')
        self.assertEqual(sheet(test, '压测指标（逐run）')['rows'][-1]['value'], '该run不是10rps目标速率')

    def test_malformed_output_is_retained_for_audit(self):
        path = self.run_dir('malformed', [response(actual='not a dict', exact=False),
                                        response(actual={'processing_status': 'success', 'items': 'bad', 'intents': []}, exact=False)])
        test, _ = self.books([(path, '功能')])
        rows = sheet(test, '失败及差异')['rows']
        row = rows[0]
        self.assertTrue(all(item['run_status'] == '模型输出结构异常' for item in rows))
        self.assertEqual(json.loads(row['actual_json']), 'not a dict')

    def test_readback_detects_tampered_value(self):
        book = live.Workbook('Synthetic logic fixture, not model output')
        book.sheet('fixture', [('raw_text', '原文')], [{'raw_text': 'original'}], note='SYNTHETIC ONLY')
        path = self.root / 'tamper.xlsx'
        book.save(path)
        book.sheets[0]['rows'][0]['raw_text'] = 'changed expected'
        with self.assertRaises(AssertionError):
            live.validate_snapshot(path, book)

    def test_cli_repeated_functional_dirs_and_load_dir(self):
        # Real project gold supplies only a known case id; all responses remain synthetic.
        case = live.read_jsonl(live.ROOT / 'datasets/gold.jsonl')[0]
        one = self.run_dir('cli-one', [response(case['case_id'])])
        two = self.run_dir('cli-two', [response(case['case_id'])])
        load = self.run_dir('cli-load', [response(case['case_id'])], requested_rps=10)
        out = self.root / 'cli-output'
        result = subprocess.run([sys.executable, str(live.ROOT / 'scripts/export_live_excel_results.py'),
                                 '--functional-dir', str(one), '--functional-dir', str(two),
                                 '--load-dir', str(load), '--output-dir', str(out)],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual([run['suite'] for run in report['runs']], ['功能', '功能', '压测'])
        self.assertEqual(len(list(out.iterdir())), 3)


if __name__ == '__main__':
    unittest.main()
