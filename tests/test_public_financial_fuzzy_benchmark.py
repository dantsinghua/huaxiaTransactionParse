"""公开金融机构与金融产品模糊匹配基准测试集（423 真实实体 / 107 评测用例 + 多实体混合对话回归）。

覆盖重点：
1. 特殊字符与连接符归一化：`"-"`、`"--"`、中文破折号 `"—"`/`"——"`/`"―"`、中圆点 `"·"`、方头括号 `"【11】号"`、`"#7"`、星标装饰符 `"★"`、零宽字符与空格桥接 `"中信 - 福临广盈 - 7"`；
2. 机构简称、关键字与多关键字/历史谱系唯一消歧：
   - `"国泰海通"` -> 唯一匹配 `国泰海通证券股份有限公司`（不误配资管子公司）；
   - `"海通证券"` -> 唯一匹配 `海通证券股份有限公司`（不误配 `国泰海通证券` / `海通期货` / `海通资管`）；
   - `"国泰证券"`、`"国君"` -> 唯一匹配 `国泰君安证券股份有限公司`（不误配 `国泰海通证券` / `国泰基金` / 近音一字差券商）；
3. 产品/资管计划缺失机构前缀、局部品牌核与编号+期限+份额严格对齐：
   - `"中信-福临广盈7"`、`"福临7"`、`"广盈-7"`、`"福临广盈7"` 等全部唯一匹配 `中信证券-福临广盈7号集合资产管理计划`；
   - 同编号不同持有期（`28天` / `120天(120D)` / `540天`）、中文/英文期限（`十八月`=`18个月`=`18M`、`半年`=`6个月`=`6M`、`双月`=`2个月`、`一年`=`1年`=`1Y`、`1-3年`）与末尾份额字母（`A/B/C/D/M`）严格对齐；
   - 编号或期限冲突负例（如库内仅有 `30天/60天` 时查询 `90天`，仅有 `1~7号` 时查询 `8号/9号`）零误配。
"""
from __future__ import annotations

from pathlib import Path
import sys
import unittest
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
INTRANET_DIR = ROOT / 'deploy' / 'intranet'
if str(INTRANET_DIR) not in sys.path:
    sys.path.insert(0, str(INTRANET_DIR))

from huaxia.es_sync_fuzzy import EsFuzzyService  # noqa: E402
from runtime.es_search import EsCatalog  # noqa: E402
from scripts.build_public_fuzzy_benchmark import BENCH_DIR, build_dataset_files, evaluate_benchmark  # noqa: E402
from tests.test_review_batch3_es_sync_fuzzy import _StrictEs717SimState, _start_es717_sim_server  # noqa: E402


class PublicFinancialFuzzyBenchmarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        build_dataset_files()
        cls.local_srv = EsFuzzyService(sync_dir=BENCH_DIR, require_ok_file=True)
        cls.local_srv.sync_from_directory(BENCH_DIR, push_remote=False, require_ok_file=True)

        cls.sim = _StrictEs717SimState()
        cls.es_http, cls.es_url = _start_es717_sim_server(cls.sim)
        cls.remote_srv = EsFuzzyService(
            es_base_url=cls.es_url,
            es_index='hx_pub_bench_ut',
            sync_dir=BENCH_DIR,
            require_ok_file=True,
        )
        cls.remote_srv.sync_from_directory(BENCH_DIR, push_remote=True, require_ok_file=True)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        cls.catalog = EsCatalog(
            opener,
            cls.es_url,
            'hx_pub_bench_ut',
            None,
            5,
            10,
            {
                'institution': ('name', 'alias', 'code'),
                'bond': ('name', 'alias', 'code'),
                'plan': ('name', 'alias', 'code'),
                'product': ('name', 'alias', 'code'),
            },
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.es_http.shutdown()
        cls.es_http.server_close()

    def test_1_user_mandated_institution_disambiguation_and_product_missing_prefix_cases(self) -> None:
        """逐条核验用户明确指定的国泰海通/海通证券/国泰证券/国君机构唯一消歧，以及福临广盈7号全形态唯一匹配。"""
        mandated_inst = [
            ('国泰海通', '601211.SH', '国泰海通证券股份有限公司'),
            ('国泰--海通', '601211.SH', '国泰海通证券股份有限公司'),
            ('国泰——海通', '601211.SH', '国泰海通证券股份有限公司'),
            ('海通证券', '600837.SH', '海通证券股份有限公司'),
            ('国泰证券', 'ORG_GTJA', '国泰君安证券股份有限公司'),
            ('国君', 'ORG_GTJA', '国泰君安证券股份有限公司'),
            ('国君证券', 'ORG_GTJA', '国泰君安证券股份有限公司'),
            ('国君资管', 'ORG_GTJAZG', '上海国泰君安证券资产管理有限公司'),
        ]
        for q, exp_code, exp_full in mandated_inst:
            for label, fn in (
                ('local', lambda p: self.local_srv.fuzzy_match(p)),
                ('remote_es', lambda p: self.remote_srv.fuzzy_match(p)),
                ('intranet_catalog', lambda p: self.catalog.match(p)),
            ):
                res = fn({'text': q, 'entity_types': ['institution']})
                matches = res['matches']
                self.assertEqual(
                    len(matches),
                    1,
                    f'[{label}] {q!r} expected unique {exp_code}, got {[(m["code"], m["full_name"], m["score"]) for m in matches]}',
                )
                self.assertEqual(matches[0]['code'], exp_code)
                self.assertEqual(matches[0]['full_name'], exp_full)
                self.assertEqual((matches[0]['start'], matches[0]['end']), (0, len(q)))

        mandated_prod = [
            '中信-福临广盈7',
            '中信--福临广盈7',
            '中信——福临广盈7',
            '中信 - 福临广盈 - 7',
            '★中信——福临广盈7号★',
            '福临7',
            '福临-7',
            '福临--7',
            '福临——7',
            '广盈-7',
            '广盈--7',
            '广盈——7',
            '广盈#7',
            '福临广盈7',
            '福临广盈07',
        ]
        for q in mandated_prod:
            for label, fn in (
                ('local', lambda p: self.local_srv.fuzzy_match(p)),
                ('remote_es', lambda p: self.remote_srv.fuzzy_match(p)),
                ('intranet_catalog', lambda p: self.catalog.match(p)),
            ):
                res = fn({'text': q})
                matches = res['matches']
                self.assertEqual(
                    len(matches),
                    1,
                    f'[{label}] {q!r} expected unique ZXFL07, got {[(m["entity_type"], m["code"], m["full_name"], m["score"]) for m in matches]}',
                )
                self.assertEqual(matches[0]['entity_type'], 'plan')
                self.assertEqual(matches[0]['code'], 'ZXFL07')
                self.assertEqual(matches[0]['full_name'], '中信证券-福临广盈7号集合资产管理计划')
                self.assertEqual((matches[0]['start'], matches[0]['end']), (0, len(q)))

    def test_2_full_107_public_financial_benchmark_cases_zero_failures(self) -> None:
        """在 423 个公开金融实体主数据上运行全部 107 条基准评测用例，验证本地索引与远端 ES 7.17 均 0 失败。"""
        report = evaluate_benchmark(test_remote_sim=True, test_catalog_sim=False)
        self.assertGreaterEqual(report['counts_by_type']['institution'], 130)
        self.assertGreaterEqual(report['counts_by_type']['plan'], 54)
        self.assertGreaterEqual(report['counts_by_type']['product'], 180)
        self.assertEqual(report['total_cases'], 107)
        self.assertEqual(report['failure_count'], 0, f"Benchmark failures: {report['failures']}")

    def test_3_mixed_otc_chat_multi_entity_disambiguation(self) -> None:
        """验证真实场外询价混合对话中同时包含机构简称、无前缀产品、特殊破折号与债券简称时的精准多实体联合识别。"""
        chat_1 = '请问国君和海通证券，福临-7借7D 5000万押24国君G1可以做吗？'
        for label, srv in (('local', self.local_srv), ('remote_es', self.remote_srv)):
            res = srv.fuzzy_match({'text': chat_1})
            codes = [m['code'] for m in res['matches']]
            self.assertEqual(
                codes,
                ['ORG_GTJA', '600837.SH', 'ZXFL07', '240611.SH'],
                f'[{label}] unexpected chat_1 codes: {[(m["text"], m["code"], m["full_name"]) for m in res["matches"]]}',
            )

        chat_2 = '国泰海通询一下广盈--7、邮盈【11】号以及财富牛-120D-1号'
        for label, srv in (('local', self.local_srv), ('remote_es', self.remote_srv)):
            res = srv.fuzzy_match({'text': chat_2})
            codes = [m['code'] for m in res['matches']]
            self.assertEqual(
                codes,
                ['601211.SH', 'ZXFL07', 'FOTIC_YY11', 'Z7003224000203'],
                f'[{label}] unexpected chat_2 codes: {[(m["text"], m["code"], m["full_name"]) for m in res["matches"]]}',
            )


if __name__ == '__main__':
    unittest.main()
