"""条件报价导出开发者测试：仅临时合成证据，不运行解析器、模型或 gold。"""
import copy
import json
import re
import unittest
from unittest.mock import patch
import zipfile

from scripts import append_message_results_excel as exporter
from tests import test_append_message_results_excel as fixtures
from tests.test_append_message_results_excel import read_book, rows


class QuoteConditionExcelTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.AppendMessageExportTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.rule = {
            'amount_condition': {'field': 'single_amount_wan', 'operator': 'lt', 'value': 6000, 'unit': '万元'},
            'amount_lt_wan': 6000, 'base_rate_pct': 1.55, 'add_bp': 2, 'add_rate_pct': .02,
            'rate_expression': '1.55+0.02', 'effective_rate_pct': 1.57,
            'basis_status': 'known', 'rate_origin': 'derived', 'condition_raw': '小于6000w+2bp',
            'base_source_message_ids': ['earlier-base'], 'condition_source_message_ids': ['run-message-1'],
        }
        self.extra = {
            'tenor_min': '1D', 'tenor_max': '14D', 'tenor_options': ['1D', '7D', '1M'],
            'min_ticket_wan': 0, 'collateral_types': ['国债', '次级债'],
            'rating_requirement_raw': 'AAA', 'issuer_requirements_raw': '央企',
            'account_requirements_raw': '可专户', 'tags': ['早还', '整量'],
            'other_requirements_raw': '宽松对券',
            'additional_conditions': {'collateral': {'allowed_types': ['国债', '次级债']},
                                      'repayment': {'early_return': False}, 'unresolved': []},
            'pricing_conditions': [self.rule],
        }
        self.quotes = [dict(quote_id='q-first', fields=dict(tenor='7D', rate_pct=1.55, **self.extra)),
                       dict(quote_id='q-empty', fields={'tenor': '1M', 'pricing_conditions': [],
                                                       'additional_conditions': {}})]
        self.fixture.records[0]['result']['quote_results'] = self.quotes

    def export(self, name='conditions'):
        self.fixture.write(self.fixture.input, self.fixture.records)
        report = self.fixture.export(name)
        return report, read_book(report['output_path'])[2]

    def test_json_columns_and_condition_line_bindings_preserve_original_columns(self):
        before = self.fixture.source.read_bytes()
        report, cells = self.export()
        self.assertTrue(report['passed'])
        self.assertEqual(self.fixture.source.read_bytes(), before)
        self.assertEqual(report['original_formulas_and_caches_verified'], 2)
        summary = rows(cells['逐消息解析明细'])[0]
        for field, expected in self.extra.items():
            self.assertEqual(json.loads(summary['quote_' + field]),
                             [expected, self.quotes[1]['fields'].get(field)])
        self.assertEqual(summary['quote_rate_pct'], '[1] 1.55\n[2] null')
        self.assertEqual(summary['quote_tenor'], '[1] "7D"\n[2] "1M"')
        self.assertIn('[1] 固定：7D；范围：1D 至 14D；备选：1D / 7D / 1M', summary['quote_tenor_display'])
        self.assertIn('[2] 固定：1M', summary['quote_tenor_display'])
        self.assertEqual(summary['quote_condition_amount_display'], '[1.1] single_amount_wan < 6000 万元')
        self.assertEqual(summary['quote_condition_add_bp'], '[1.1] 2')
        self.assertEqual(summary['quote_condition_rate_expression'], '[1.1] "1.55+0.02"')
        self.assertEqual(summary['quote_condition_effective_rate_pct'], '[1.1] 1.57')
        detail = rows(cells['条件报价明细'])
        self.assertEqual(len(detail), 1)
        row = detail[0]
        self.assertEqual([row[k] for k in ('source_sheet', 'source_cell', 'message_id', 'quote_id',
                                         'item_index', 'condition_index', 'result_path')],
                         ['来源表', 'A5', 'run-message-1', 'q-first', '1', '1',
                          'result.quote_results[0].fields.pricing_conditions[0]'])
        self.assertEqual(json.loads(row['condition_json']), self.rule)
        for field, value in self.rule.items():
            actual = json.loads(row[field]) if isinstance(value, (dict, list)) else row[field]
            self.assertEqual(actual, value if isinstance(value, (dict, list, str)) else str(value), field)
        self.assertEqual(report['output_detail_rows']['条件报价明细'], 1)
        # 原报价十列位置固定，新增列只在既有汇总列之后追加。
        headers = {v.split('\n')[-1]: re.sub(r'\d+$', '', k)
                   for k, v in cells['来源表'].items() if re.search(r'\d+$', k)[0] == '1'}
        for index, field in enumerate(exporter.FIELDS, 17):
            self.assertEqual(headers['quote_' + field], exporter.colname(index))
        for field in self.extra:
            self.assertEqual(cells['来源表'][headers['quote_' + field] + '5'], summary['quote_' + field])
        for row in rows(cells['逐消息解析明细'])[1:]:
            self.assertEqual(row['quote_pricing_conditions'], '')

    def test_comparisons_missing_basis_and_supplied_values_are_never_recomputed(self):
        rules = []
        for index, operator in enumerate(('lt', 'lte', 'gt', 'gte')):
            rule = copy.deepcopy(self.rule)
            rule.pop('amount_lt_wan')
            rule['amount_' + operator + '_wan'] = 0 if index == 0 else 6000
            rule['amount_condition'].update(operator=operator, value=0 if index == 0 else 6000)
            # 故意不一致的输入证明导出器只抄值，不修正金额或计算利率。
            rule.update(add_bp=0, add_rate_pct=0, rate_expression='原表达式', effective_rate_pct=9.99)
            rules.append(rule)
        missing = copy.deepcopy(self.rule)
        missing.update(base_rate_pct=None, effective_rate_pct=None, rate_expression='x.xx+0.02',
                       basis_status='missing', base_source_message_ids=[])
        self.quotes[0]['fields']['pricing_conditions'] = rules
        self.quotes[1]['fields']['pricing_conditions'] = [missing, {'condition_raw': '未提供计算字段'}]
        # 快照中相同条件不应重复生成条件报价明细。
        self.fixture.records[0]['result']['current_results'] = copy.deepcopy(self.quotes)
        _, cells = self.export()
        detail = rows(cells['条件报价明细'])
        self.assertEqual(len(detail), 6)
        self.assertEqual([r['item_index'] for r in detail], ['1'] * 4 + ['2', '2'])
        self.assertEqual([r['condition_index'] for r in detail], ['1', '2', '3', '4', '1', '2'])
        for row, rule in zip(detail, rules + [missing, {'condition_raw': '未提供计算字段'}]):
            self.assertEqual(json.loads(row['condition_json']), rule)
        for row, operator in zip(detail, ('lt', 'lte', 'gt', 'gte')):
            self.assertEqual(row['effective_rate_pct'], '9.99')
            self.assertEqual(row['add_bp'], '0')
            self.assertEqual(row['rate_expression'], '原表达式')
            self.assertTrue(all(row['amount_' + other + '_wan'] == ''
                                for other in ('lt', 'lte', 'gt', 'gte') if other != operator))
        self.assertEqual(detail[-2]['effective_rate_pct'], '')
        self.assertEqual(detail[-2]['base_rate_pct'], '')
        self.assertEqual(detail[-2]['base_source_message_ids'], '[]')
        self.assertEqual(detail[-1]['rate_expression'], '')

    def test_new_json_and_raw_condition_fragments_roundtrip(self):
        text = '条件😀\r\n' * 9000
        self.rule['condition_raw'] = text
        self.extra['additional_conditions']['other_raw'] = [text]
        _, cells = self.export()
        chunks = rows(cells['完整JSON分片'])

        def resolve(value):
            match = re.match(r'^【分片:([^】]+)】', value)
            if not match:
                return value
            selected = sorted((r for r in chunks if r['fragment_id'] == match[1]), key=lambda r: int(r['part']))
            return ''.join(r['text'] for r in selected)

        row = rows(cells['条件报价明细'])[0]
        self.assertEqual(resolve(row['condition_raw']), text)
        self.assertEqual(json.loads(resolve(row['condition_json'])), self.rule)
        summary = rows(cells['逐消息解析明细'])[0]
        self.assertEqual(json.loads(resolve(summary['quote_additional_conditions']))[0],
                         self.extra['additional_conditions'])

    def test_malformed_condition_containers_fail_before_output(self):
        for index, fields in enumerate(({'pricing_conditions': {}}, {'pricing_conditions': [None]},
                                        {'additional_conditions': '非JSON对象'})):
            with self.subTest(fields=fields):
                self.quotes[0]['fields'] = fields
                with self.assertRaises(ValueError):
                    self.export('invalid-' + str(index))
                self.assertFalse((self.fixture.root / ('invalid-' + str(index))).exists())

    def test_readback_rejects_tampered_condition_column(self):
        original_verify = exporter.verify

        def tamper(original, path, *args):
            with zipfile.ZipFile(path) as archive:
                parts = {name: archive.read(name) for name in archive.namelist()}
            target = exporter.sheet_parts(parts)['条件报价明细']
            self.assertIn(b'>1.55+0.02<', parts[target])
            parts[target] = parts[target].replace(b'>1.55+0.02<', b'>9.99<', 1)
            with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
                for name, data in parts.items():
                    archive.writestr(name, data)
            return original_verify(original, path, *args)

        with patch.object(exporter, 'verify', side_effect=tamper):
            with self.assertRaisesRegex(ValueError, '导出回读不符：条件报价明细'):
                self.export('tampered')
        report = json.loads((self.fixture.root / 'tampered/export-verification.json').read_text())
        self.assertFalse(report['passed'])


if __name__ == '__main__':
    unittest.main()
