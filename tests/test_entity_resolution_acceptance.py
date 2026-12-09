"""独立公开合同验收；虚构主数据，不读旧gold，不调用模型或数据库。

只检查 resolve_entity 的输入输出，不导入其规范化/排序/打分辅助函数。
score 是排序信号，不规定阈值、概率含义或模糊算法。编号/法人反例允许
安全拒绝或待复核，禁止自动落标。raw_name 沿用既有公开匹配字段名。
非法 schema 按合同中唯一 invalid 状态 invalid_master_data 明确返回。
模块采用延迟导入：未实现时测试可收集，但实际执行红灯，不跳过或 xfail。
"""
from copy import deepcopy
import importlib
import json
import math
from pathlib import Path
import unittest


DATASET = Path(__file__).resolve().parents[1] / 'datasets/entity-resolution-acceptance-20261124.json'
FIXTURE = json.loads(DATASET.read_text(encoding='utf-8'))
RECORDS = {row['entity_id']: row for row in FIXTURE['records']}
CASES = {row['case_id']: row for row in FIXTURE['cases']}
STATUSES = {'matched', 'review_required', 'ambiguous', 'unmatched', 'invalid_master_data'}


def record(fixture_id='a-3', **updates):
    row = deepcopy(RECORDS[fixture_id])
    row.update(updates)
    return row


def snapshot(*rows):
    return {'version': FIXTURE['snapshot_version'], 'records': list(rows)}


class EntityResolutionAcceptance(unittest.TestCase):
    def resolve(self, raw_name, entity_type, master, context=None, limit=5):
        original = deepcopy((raw_name, entity_type, master, context))
        resolver = importlib.import_module('huaxia.entity_resolution').resolve_entity
        result = resolver(raw_name, entity_type, master, context=context, limit=limit)
        self.assertEqual((raw_name, entity_type, master, context), original, '查询不得改写输入或主数据')
        self.assertIsInstance(result, dict)
        required = {'raw_name', 'match_status', 'entity_id', 'standard_name',
                    'candidates', 'method', 'snapshot_version', 'reasons'}
        self.assertTrue(required <= result.keys(), required - result.keys())
        self.assertEqual(result['raw_name'], raw_name, '原文必须原样保留')
        self.assertIn(result['match_status'], STATUSES)
        self.assertIsInstance(result['method'], str)
        self.assertTrue(result['method'].strip())
        self.assertIsInstance(result['reasons'], list)
        self.assertTrue(result['reasons'], '结果必须给出可复核理由')
        if isinstance(master, dict) and isinstance(master.get('version'), str):
            self.assertEqual(result['snapshot_version'], master['version'])
        if result['match_status'] == 'matched':
            self.assertIsInstance(result['entity_id'], str)
            self.assertTrue(result['entity_id'])
            self.assertIsInstance(result['standard_name'], str)
            self.assertTrue(result['standard_name'])
        else:
            self.assertIsNone(result['entity_id'], '非matched禁止写入标准实体')
            self.assertIsNone(result['standard_name'])
        candidates = result['candidates']
        self.assertIsInstance(candidates, list)
        if type(limit) is int and limit > 0:
            self.assertLessEqual(len(candidates), limit)
        ids = []
        for candidate in candidates:
            self.assertIsInstance(candidate, dict)
            self.assertTrue({'entity_id', 'name', 'score', 'reasons'} <= candidate.keys())
            self.assertIsInstance(candidate['entity_id'], str)
            self.assertTrue(candidate['entity_id'])
            self.assertIsInstance(candidate['name'], str)
            self.assertTrue(candidate['name'])
            self.assertIsInstance(candidate['score'], (int, float))
            self.assertNotIsInstance(candidate['score'], bool)
            self.assertTrue(math.isfinite(candidate['score']))
            self.assertIsInstance(candidate['reasons'], list)
            self.assertTrue(candidate['reasons'])
            # 不以 [0,1] 为概率定义，也不把分数高低当作自动匹配授权。
            self.assertNotIn('probability', candidate)
            ids.append(candidate['entity_id'])
        self.assertEqual(len(ids), len(set(ids)), '同一实体不得重复占候选位')
        return result

    def case(self, case_id):
        case = CASES[case_id]
        master = snapshot(*(record(eid) for eid in case['record_ids']))
        result = self.resolve(case['raw_name'], case['entity_type'], master, case.get('context'))
        self.assertIn(result['match_status'], case['statuses'])
        if 'entity_id' in case:
            self.assertEqual(result['entity_id'], case['entity_id'])
            self.assertEqual(result['standard_name'], RECORDS[case['entity_id']]['name'])
        if 'candidate_ids' in case:
            self.assertEqual({c['entity_id'] for c in result['candidates']}, set(case['candidate_ids']))
        return result

    def assert_invalid(self, master, raw_name='银汀稳享3号A类理财产品',
                       entity_type='account', context=None, limit=5):
        result = self.resolve(raw_name, entity_type, master, context, limit)
        self.assertEqual(result['match_status'], 'invalid_master_data')

    def test_01_unique_reviewed_full_name(self):
        self.case('exact-full')

    def test_02_unique_reviewed_alias(self):
        self.case('exact-alias')

    def test_03_nfkc_preserves_original_and_product_number(self):
        self.case('nfkc')

    def test_04_high_similarity_is_review_only(self):
        self.case('fuzzy-typo')

    def test_05_same_name_is_ambiguous(self):
        self.case('duplicate-full')

    def test_06_shared_abbreviation_is_ambiguous(self):
        self.case('duplicate-alias')

    def test_07_unrelated_name_is_unmatched(self):
        self.case('unrelated')

    def test_08_institution_context_resolves_same_name(self):
        self.case('context-resolves')

    def test_09_context_excludes_wrong_institution(self):
        self.case('context-excludes')

    def test_10_missing_institution_metadata_cannot_cross_filter(self):
        self.case('context-missing-metadata')

    def test_11_product_3_is_not_product_13(self):
        self.case('product-number')

    def test_12_leading_zero_is_identity_bearing(self):
        self.case('leading-zero')

    def test_13_product_classes_are_not_interchangeable(self):
        self.case('product-class')
        for raw_class, other_class in [('A', 'B'), ('B', 'A'), ('C', 'B')]:
            with self.subTest(raw_class=raw_class, other_class=other_class):
                raw = f'银汀稳享3号{raw_class}类理财产品'
                other = record(name=f'银汀稳享3号{other_class}类理财产品', aliases=[])
                result = self.resolve(raw, 'account', snapshot(other))
                self.assertIn(result['match_status'], {'review_required', 'unmatched'})

    def test_14_bond_issue_year_is_identity_bearing(self):
        self.case('bond-year')

    def test_15_bond_code_must_not_be_corrected(self):
        with self.subTest(code='260002'):
            self.case('bond-code')
        with self.subTest(code='0260001'):
            result = self.resolve('0260001', 'bond', snapshot(record('b-26')))
            self.assertIn(result['match_status'], {'review_required', 'unmatched'})
        with self.subTest(code='260001', reviewed_alias=True):
            result = self.resolve('260001', 'bond', snapshot(record('b-26')))
            self.assertEqual(result['match_status'], 'matched')
            self.assertEqual(result['entity_id'], 'b-26')
            self.assertEqual(result['standard_name'], RECORDS['b-26']['name'])

    def test_16_legal_person_suffix_cannot_be_removed(self):
        self.case('legal-person')

    def test_17_inactive_or_unreviewed_exact_name_never_matches(self):
        for updates in ({'reviewed': False}, {'metadata': {'institution_id': 'i-a', 'active': False}}):
            with self.subTest(updates=updates):
                row = record(**updates)
                result = self.resolve(row['name'], 'account', snapshot(row))
                self.assertIn(result['match_status'], {'review_required', 'unmatched'})

    def test_18_latest_unreviewed_blocks_old_reviewed_version(self):
        old = record(aliases=['银汀历史户名'])
        new = record(version=2, reviewed=False, name='银汀更新后户名', aliases=[])
        for rows in ([old, new], [new, old]):
            for raw in (old['name'], '银汀历史户名', new['name']):
                with self.subTest(order=[r['version'] for r in rows], raw=raw):
                    result = self.resolve(raw, 'account', snapshot(*deepcopy(rows)))
                    self.assertIn(result['match_status'], {'review_required', 'unmatched'})

    def test_19_latest_inactive_blocks_old_active_version(self):
        old = record()
        new = record(version=2, metadata={'institution_id': 'i-a', 'active': False})
        for rows in ([old, new], [new, old]):
            with self.subTest(order=[r['version'] for r in rows]):
                result = self.resolve(old['name'], 'account', snapshot(*deepcopy(rows)))
                self.assertIn(result['match_status'], {'review_required', 'unmatched'})

    def test_20_conflicting_same_id_and_version_is_invalid(self):
        first = record()
        conflicts = [record(name='银汀另一户名'), record(aliases=['另一简称']),
                     record(reviewed=False), record(metadata={'institution_id': 'i-b', 'active': True})]
        for second in conflicts:
            for rows in ([first, second], [second, first]):
                with self.subTest(second=second, order=[r['name'] for r in rows]):
                    self.assert_invalid(snapshot(*deepcopy(rows)))
        # 较新版本不能掩盖同一快照中已经存在的历史同版本冲突。
        newest = record(version=3)
        for rows in ([first, newest, conflicts[0]], [newest, first, conflicts[0]]):
            with self.subTest(history_order=[r['version'] for r in rows]):
                self.assert_invalid(snapshot(*deepcopy(rows)))

    def test_21_identical_duplicates_are_one_entity(self):
        row = record()
        result = self.resolve(row['name'], 'account', snapshot(row, deepcopy(row)))
        self.assertEqual(result['match_status'], 'matched')
        self.assertEqual(result['entity_id'], 'a-3')

    def test_22_latest_reviewed_replaces_name_and_aliases(self):
        old = record(aliases=['银汀旧简称'])
        new = record(version=3, name='银汀全新户名', aliases=['银汀新简称'])
        for rows in ([old, new], [new, old]):
            for raw in (new['name'], '银汀新简称'):
                with self.subTest(order=[r['version'] for r in rows], raw=raw):
                    result = self.resolve(raw, 'account', snapshot(*deepcopy(rows)))
                    self.assertEqual(result['match_status'], 'matched')
                    self.assertEqual(result['entity_id'], 'a-3')
                    self.assertEqual(result['standard_name'], new['name'])
            for raw in (old['name'], '银汀旧简称'):
                with self.subTest(old_raw=raw):
                    result = self.resolve(raw, 'account', snapshot(*deepcopy(rows)))
                    self.assertIn(result['match_status'], {'review_required', 'unmatched'})

    def test_23_entity_type_is_a_hard_boundary(self):
        for kind in ('account', 'institution', 'product', 'trader', 'bond'):
            with self.subTest(kind=kind):
                row = record(entity_type=kind)
                result = self.resolve(row['name'], kind, snapshot(row))
                self.assertEqual(result['match_status'], 'matched')
                other_kind = 'account' if kind == 'product' else 'product'
                excluded = self.resolve(row['name'], other_kind, snapshot(row))
                self.assertEqual(excluded['match_status'], 'unmatched')
                self.assertEqual(excluded['candidates'], [])
        for case_id in ('product-full-no-context', 'product-alias-no-context',
                        'product-abbreviation-review', 'product-scope-collision'):
            with self.subTest(case_id=case_id):
                self.case(case_id)
        for raw in ('银汀稳享13号A类理财产品', '银汀稳享03号A类理财产品',
                    '银汀稳享3号B类理财产品', '银汀稳享3号C类理财产品'):
            with self.subTest(product_raw=raw):
                result = self.resolve(raw, 'product', snapshot(record('p-a')))
                self.assertIn(result['match_status'], {'review_required', 'unmatched'})

    def test_24_full_name_colliding_with_other_alias_is_ambiguous(self):
        a = record()
        b = record('a-13', aliases=[a['name']])
        result = self.resolve(a['name'], 'account', snapshot(a, b))
        self.assertEqual(result['match_status'], 'ambiguous')
        self.assertEqual({c['entity_id'] for c in result['candidates']}, {'a-3', 'a-13'})

    def test_25_limit_must_not_hide_identity_ambiguity(self):
        rows = [record('t-a'), record('t-b')]
        for ordered in (rows, list(reversed(rows))):
            result = self.resolve('林小舟', 'trader', snapshot(*deepcopy(ordered)), limit=1)
            self.assertEqual(result['match_status'], 'ambiguous')
            self.assertEqual(len(result['candidates']), 1)

    def test_26_fuzzy_candidates_obey_institution_filter(self):
        allowed = record()
        excluded = record('a-13', name=allowed['name'], metadata={'institution_id': 'i-b', 'active': True})
        unknown = record('a-unknown', name=allowed['name'])
        result = self.resolve('银汀稳享3号A类理财产吕', 'account',
                              snapshot(allowed, excluded, unknown), {'institution_id': 'i-a'})
        self.assertEqual(result['match_status'], 'review_required')
        self.assertEqual({c['entity_id'] for c in result['candidates']}, {'a-3'})

    def test_27_exact_alias_beats_more_similar_wrong_product(self):
        right = record(aliases=['银汀专户3号A'])
        wrong = record('a-13', name='银汀专户13号A', aliases=[])
        result = self.resolve('银汀专户3号A', 'account', snapshot(wrong, right))
        self.assertEqual(result['match_status'], 'matched')
        self.assertEqual(result['entity_id'], 'a-3')
        self.assertEqual(result['standard_name'], right['name'])

    def test_28_context_cannot_resurrect_old_institution_version(self):
        old = record()
        new = record(version=2, metadata={'institution_id': 'i-b', 'active': True})
        for rows in ([old, new], [new, old]):
            result = self.resolve(old['name'], 'account', snapshot(*deepcopy(rows)), {'institution_id': 'i-a'})
            self.assertEqual(result['match_status'], 'unmatched')
            self.assertEqual(result['candidates'], [])

    def test_29_invalid_snapshot_schema_returns_explicit_invalid(self):
        for master in (None, [], 'bad', {}, {'version': 1, 'records': []},
                       {'version': 'v', 'records': {}}, {'version': 'v'},
                       {'version': 'v', 'records': [None]}):
            with self.subTest(master=master):
                self.assert_invalid(master)

    def test_30_invalid_record_schema_returns_explicit_invalid(self):
        changes = [{'entity_id': ''}, {'entity_id': 7}, {'entity_type': 'fund'},
                   {'name': None}, {'name': ''}, {'aliases': 'alias'}, {'aliases': [7]},
                   {'reviewed': 'true'}, {'version': True}, {'version': '2'},
                   {'metadata': []}, {'metadata': {'active': 'false'}}]
        for change in changes:
            with self.subTest(change=change):
                self.assert_invalid(snapshot(record(**change)))

    def test_31_invalid_query_schema_returns_explicit_invalid(self):
        for raw in (None, 3, [], {}):
            with self.subTest(raw=raw):
                self.assert_invalid(snapshot(record()), raw_name=raw)
        for kind in (None, 3, [], 'fund'):
            with self.subTest(kind=kind):
                self.assert_invalid(snapshot(record()), entity_type=kind)

    def test_32_invalid_context_schema_cannot_disable_filter(self):
        for context in ([], 'i-a', {'institution_id': []}, {'institution_id': 7}):
            with self.subTest(context=context):
                self.assert_invalid(snapshot(record()), context=context)

    def test_33_invalid_limit_schema_returns_explicit_invalid(self):
        for limit in (True, '5', 1.5, None, -1):
            with self.subTest(limit=limit):
                self.assert_invalid(snapshot(record()), limit=limit)

    def test_34_empty_valid_snapshot_is_unmatched(self):
        result = self.resolve('银汀稳享3号A类理财产品', 'account', snapshot())
        self.assertEqual(result['match_status'], 'unmatched')
        self.assertEqual(result['candidates'], [])

    def test_35_reviewed_chinese_thirteen_alias_cannot_match_product_three(self):
        raw = '银汀稳享十三号A类理财产品'
        for kind in ('account', 'product'):
            with self.subTest(entity_type=kind):
                row = record(entity_type=kind, aliases=[raw])
                result = self.resolve(raw, kind, snapshot(row))
                self.assertNotEqual(result['match_status'], 'matched')
                self.assertIsNone(result['entity_id'])
                self.assertIsNone(result['standard_name'])

    def test_36_reviewed_bond_code_alias_cannot_override_metadata_code(self):
        row = record('b-26', name='银汀债', aliases=['260001'],
                     metadata={'institution_id': 'i-a', 'active': True, 'bond_code': '260002'})
        result = self.resolve('260001', 'bond', snapshot(row))
        self.assertNotEqual(result['match_status'], 'matched')
        self.assertIsNone(result['entity_id'])
        self.assertIsNone(result['standard_name'])

    def test_37_reviewed_bond_code_alias_cannot_override_canonical_code(self):
        row = record('b-26', name='260002', aliases=['260001'])
        result = self.resolve('260001', 'bond', snapshot(row))
        self.assertNotEqual(result['match_status'], 'matched')
        self.assertIsNone(result['entity_id'])
        self.assertIsNone(result['standard_name'])

    def test_38_reviewed_bond_name_alias_cannot_change_issue_year(self):
        raw = '2026银汀债01'
        row = record('b-25', aliases=[raw])
        result = self.resolve(raw, 'bond', snapshot(row))
        self.assertNotEqual(result['match_status'], 'matched')
        self.assertIsNone(result['entity_id'])
        self.assertIsNone(result['standard_name'])


if __name__ == '__main__':
    unittest.main()
