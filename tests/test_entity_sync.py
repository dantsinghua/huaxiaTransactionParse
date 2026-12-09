"""主数据同步只依赖来源行和索引定义，不连接真实数据库或 Elasticsearch。"""
import json
import sys
import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'deploy' / 'intranet'))

from runtime.entity_sync import (CODE_KEYS, METADATA_KEYS, SyncError, bulk_body, index_definition,  # noqa: E402
                                  page_sql, run_file_sync, run_sync, to_action)
from runtime.es_search import CODE_KEYS as SEARCH_CODE_KEYS  # noqa: E402


def row(entity_id, updated_at, **extra):
    value = {
        'entity_id': entity_id, 'entity_type': 'bond', 'name': '中信转债',
        'aliases_json': '["中信"]', 'codes_json': '["010203"]', 'metadata_json': '{}',
        'version_no': 3, 'reviewed': 1, 'status': 'active', 'active': 1, 'updated_at': updated_at,
    }
    value.update(extra)
    return value


class MemorySource:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def fetch(self, cursor, batch):
        self.calls.append((cursor, batch))
        return self.pages.pop(0) if self.pages else []


class MemoryIndex:
    def __init__(self):
        self.batches = []

    def bulk(self, actions):
        self.batches.append(actions)


class EntitySyncTests(unittest.TestCase):
    def test_index_fields_match_the_fuzzy_query(self):
        body = index_definition()
        properties = body['mappings']['properties']
        metadata = properties['metadata']['properties']
        self.assertEqual(body['settings']['index']['analysis']['analyzer']['hx_name']['tokenizer'], 'keyword')
        self.assertEqual(properties['name']['analyzer'], 'hx_name')
        self.assertEqual(properties['aliases']['analyzer'], 'hx_name')
        self.assertEqual(properties['codes']['type'], 'keyword')
        self.assertEqual(properties['entity_type']['type'], 'keyword')
        for keys in SEARCH_CODE_KEYS.values():
            for key in keys:
                self.assertEqual(metadata[key]['type'], 'keyword')
        self.assertEqual(set(metadata), METADATA_KEYS)

    def test_bond_row_fills_code_and_tombstone_deletes(self):
        action = to_action(row('bond-1', datetime(2026, 12, 3, 9, 0, 0),
                               metadata_json='{"extra":"忽略","bond_code":"010203"}', codes_json='[]'))
        document = action['document']
        self.assertEqual(action['op'], 'index')
        self.assertEqual(document['aliases'], ['中信'])
        self.assertEqual(document['codes'], ['010203'])
        self.assertEqual(document['metadata']['bond_code'], '010203')
        self.assertNotIn('extra', document['metadata'])
        self.assertEqual(document['updated_at'], '2026-12-03 09:00:00.000000')
        numbered = to_action(row('bond-2', '2026-12-03 09:00:00.1', version_no=Decimal('4')))
        self.assertEqual(numbered['document']['version'], 4)
        self.assertEqual(numbered['document']['updated_at'], '2026-12-03 09:00:00.100000')
        removed = to_action(row('bond-1', '2026-12-03 10:00:00', status='deleted'))
        self.assertEqual(removed, {'op': 'delete', 'entity_id': 'bond-1', 'updated_at': '2026-12-03 10:00:00.000000'})
        with self.assertRaises(SyncError):
            to_action(row('bond-1', '2026-12-03 10:00:00', aliases_json='{'))

    def test_sql_is_bound_and_rejects_a_decorated_table_name(self):
        mysql = page_sql('mysql', 'hx_entity_source', True)
        oceanbase = page_sql('oceanbase', 'mdm.hx_entity_source', False)
        dameng = page_sql('dameng', 'hx_entity_source', True)
        gauss = page_sql('gaussdb', 'hx_entity_source', True)
        self.assertEqual(mysql.count('%s'), 4)
        self.assertIn('LIMIT %s', mysql)
        self.assertNotIn('WHERE', oceanbase)
        self.assertIn('FETCH FIRST ? ROWS ONLY', dameng)
        self.assertEqual(dameng.count('?'), 4)
        self.assertIn('LIMIT %s', gauss)
        for dialect in ('mysql', 'dameng'):
            with self.assertRaises(SyncError):
                page_sql(dialect, 'hx_entity_source;drop', False)
        self.assertEqual(set(CODE_KEYS), {'account', 'bond', 'institution', 'plan', 'product', 'trader'})

    def test_pages_advance_the_cursor_and_keep_both_operations(self):
        source = MemorySource([
            [row('a', '2026-12-03 09:00:00'), row('b', '2026-12-03 09:00:01', status='deleted')],
            [row('c', '2026-12-03 09:00:02')],
        ])
        elastic = MemoryIndex()
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / 'state.json'
            summary = run_sync(source, elastic, state, 2, False)
            saved = json.loads(state.read_text(encoding='utf-8'))
        self.assertEqual(source.calls[0][0], None)
        self.assertEqual(source.calls[1][0], ('2026-12-03 09:00:01.000000', 'b'))
        self.assertEqual(summary['indexed'], 2)
        self.assertEqual(summary['deleted'], 1)
        self.assertEqual(saved, {'updated_at': '2026-12-03 09:00:02.000000', 'entity_id': 'c'})
        body = bulk_body('huaxia-master', elastic.batches[0]).decode('utf-8').splitlines()
        self.assertEqual(json.loads(body[0])['index']['_id'], 'a')
        self.assertEqual(json.loads(body[2])['delete']['_id'], 'b')

    def test_bad_payload_still_moves_the_cursor(self):
        source = MemorySource([[
            row('a', '2026-12-03 09:00:00'),
            row('b', '2026-12-03 09:00:01', aliases_json='{'),
        ]])
        elastic = MemoryIndex()
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / 'state.json'
            summary = run_sync(source, elastic, state, 10, False)
            saved = json.loads(state.read_text(encoding='utf-8'))
        self.assertEqual(summary['indexed'], 1)
        self.assertEqual(summary['rejected'], 1)
        self.assertEqual(saved, {'updated_at': '2026-12-03 09:00:01.000000', 'entity_id': 'b'})

    def test_four_txt_files_es_sync_combines_bond_code_market_and_handles_empty_short_name(self):
        elastic = MemoryIndex()
        with tempfile.TemporaryDirectory() as folder:
            sync_dir = Path(folder) / 'sync_data'
            sync_dir.mkdir()
            (sync_dir / 'hx_yingmi_bond_es_sync_20261208.txt').write_text(
                '1999年度上海市城市建设债券,99上海城建债,110066,IB\n'
                '99年上海宝钢公司债券,99宝钢债券,7082,IB\n'
                '2000年国家开发银行(一期)金融债券,00国开01,000201,IB\n',
                encoding='utf-8',
            )
            (sync_dir / 'hx_yingmi_org_es_sync_20261208.txt').write_text(
                '日照经济技术开发区书法家协会,,82456017\n'
                '中国建设银行股份有限公司咸阳人民路支行,建行咸阳人民路支行,80272309\n',
                encoding='utf-8',
            )
            (sync_dir / 'hx_yingmi_plan_es_sync_20261208.txt').write_text(
                '海岳国际信托锦程8号集合资金资产管理计划,海岳信托锦程8号,PLAN202600\n',
                encoding='utf-8',
            )
            (sync_dir / 'hx_yingmi_prod_es_sync_20261208.txt').write_text(
                '华夏理财固收纯债汇盈2号理财产品,汇盈2号,PROD800000\n',
                encoding='utf-8',
            )
            state_path = Path(folder) / 'file_sync_state.json'
            summary1 = run_file_sync(sync_dir, elastic, state_path, batch=10, full=False, target_date='20261208')
            self.assertEqual(set(summary1['files'].keys()), {'bond', 'org', 'plan', 'prod'})
            self.assertEqual(summary1['indexed'], 7)
            self.assertEqual(summary1['rejected'], 0)

            all_docs = {a['entity_id']: a['document'] for b in elastic.batches for a in b if a['op'] == 'index'}
            self.assertEqual(all_docs['bond-110066.IB']['code'], '110066.IB')
            self.assertEqual(all_docs['bond-110066.IB']['codes'], ['110066.IB'])
            self.assertEqual(all_docs['bond-110066.IB']['metadata']['bond_code'], '110066.IB')
            self.assertEqual(all_docs['bond-7082.IB']['code'], '7082.IB')
            self.assertEqual(all_docs['bond-000201.IB']['code'], '000201.IB')

            self.assertEqual(all_docs['institution-82456017']['name'], '日照经济技术开发区书法家协会')
            self.assertEqual(all_docs['institution-82456017']['short_name'], '')
            self.assertEqual(all_docs['institution-82456017']['aliases'], [])
            self.assertEqual(all_docs['institution-82456017']['code'], '82456017')

            self.assertEqual(all_docs['plan-PLAN202600']['entity_type'], 'plan')
            self.assertEqual(all_docs['product-PROD800000']['entity_type'], 'product')

            batches_before = len(elastic.batches)
            summary2 = run_file_sync(sync_dir, elastic, state_path, batch=10, full=False, target_date='20261208')
            self.assertEqual(summary2['indexed'], 0)
            self.assertEqual(len(elastic.batches), batches_before)
