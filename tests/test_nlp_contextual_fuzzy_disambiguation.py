"""金融口语 NLP 切分、实体本征语义类型消歧与单句多指向性/从属省略关联匹配专项测试。

验证四大泛化能力（同时覆盖本地内存倒排、远端 Elasticsearch 7.17 `_msearch` 与内网 `runtime.es_search.EsCatalog`）：
1. 本征实体语义类型归属（防 ES 跨类泛召回）：如 `"国泰海通"`、`"招银"`、`"海通证券"`、`"国君"` 在全类型混合检索时仅归属【机构】，不泄漏名下产品/资管/债券；
2. `<机构> 的/家的/旗下的 <产品>` 句法从属关联 + 同音异写 + 省略策略词/前缀联合匹配：
   如 `"国泰海通的君德利A、"` -> 前段命中机构 `国泰海通证券股份有限公司`，后段跨同音（`德`->`得`）与策略词省略唯一命中 `国泰海通君得利短债债券型集合资产管理计划A`（简称 `国泰海通君得利短债A`）；
3. 单句多指向性与口语谓词/转向边界解析：
   如 `"刚招银谈得共建02优不给福临广盈了，出给海通证券的优得利短债"` -> 精准解析出 5 个不同指向与类别的实体（`招银`->招银理财有限责任公司、`共建02优`->债券、`福临广盈`->中信证券-福临广盈集合资产计划、`海通证券`->海通证券股份有限公司、`优得利短债`->海通证券-优得利短债A），不受前文无关机构或同库竞争机构干扰；
4. 与多形态破折号、方头括号期号、英文期限简写、机构历史合并谱系等既有能力的复合组合匹配。
"""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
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
from scripts.build_public_fuzzy_benchmark import BENCH_DIR, build_dataset_files  # noqa: E402
from tests.test_review_batch3_es_sync_fuzzy import _StrictEs717SimState, _start_es717_sim_server  # noqa: E402


EXTRA_NLP_ORGS = [
    ('招商资管有限公司_占位', '', ''),  # 仅复用基准集已有 180 家机构，无需虚构机构
]

EXTRA_NLP_PLANS = [
    # 用户指定无期号母计划 + 多机构同名/近名短债竞争项 + 多机构同名子品牌竞争项
    ('中信证券-福临广盈集合资产计划', '中信证券-福临广盈集合资产计划', 'ZXFL_MAIN'),
    ('海通证券-优得利短债A', '海通证券-优得利短债A', 'HT_YDL_A'),
    ('广发资管-优得利短债A', '广发资管-优得利短债A', 'GF_YDL_A'),
    ('中信证券-安享稳健1号集合资产管理计划', '中信安享稳健1号', 'ZX_AX01'),
    ('五矿信托-安享稳健1号集合资金信托计划', '五矿安享稳健1号', 'WK_AX01'),
]

EXTRA_NLP_BONDS = [
    # ABS 优先级/次级同系列多档位证券 + 国泰海通发行公司债（检验“国泰海通”纯机构检索不串入债券，“共建02优”精准锁死 02 优档）
    ('中金-共建资产支持专项计划01优先级资产支持证券', '共建01优', '183901', 'SH'),
    ('中金-共建资产支持专项计划02优先级资产支持证券', '共建02优', '183902', 'SH'),
    ('中金-共建资产支持专项计划02次级资产支持证券', '共建02次', '183903', 'SH'),
    ('国泰海通证券股份有限公司2025年面向专业投资者公开发行公司债券(第一期)', '25国泰海通G1', '242501', 'SH'),
]


class NlpContextualFuzzyDisambiguationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        base_paths = build_dataset_files()
        cls._tmp_dir = tempfile.TemporaryDirectory(prefix='hx-nlp-fuzzy-')
        sync_dir = Path(cls._tmp_dir.name)

        # 在 423 真实公开金融实体基准集基础上叠加多指向冲突测试实体
        org_txt = base_paths['org'].read_text(encoding='utf-8')
        plan_txt = base_paths['plan'].read_text(encoding='utf-8').rstrip('\n') + '\n' + '\n'.join(
            f'{a}\t{b}\t{c}' for a, b, c in EXTRA_NLP_PLANS
        ) + '\n'
        prod_txt = base_paths['prod'].read_text(encoding='utf-8')
        bond_txt = base_paths['bond'].read_text(encoding='utf-8').rstrip('\n') + '\n' + '\n'.join(
            f'{a}\t{b}\t{c}\t{d}' for a, b, c, d in EXTRA_NLP_BONDS
        ) + '\n'

        files = {
            'hx_yingmi_org_es_sync_20261210.txt': org_txt,
            'hx_yingmi_plan_es_sync_20261210.txt': plan_txt,
            'hx_yingmi_prod_es_sync_20261210.txt': prod_txt,
            'hx_yingmi_bond_es_sync_20261210.txt': bond_txt,
        }
        for fname, content in files.items():
            fpath = sync_dir / fname
            fpath.write_text(content, encoding='utf-8')
            fpath.with_suffix('.ok').write_text('', encoding='utf-8')

        cls.local_srv = EsFuzzyService(sync_dir=sync_dir, require_ok_file=True)
        cls.local_srv.sync_from_directory(sync_dir, push_remote=False, require_ok_file=True)

        cls.sim = _StrictEs717SimState()
        cls.es_http, cls.es_url = _start_es717_sim_server(cls.sim)
        cls.remote_srv = EsFuzzyService(
            es_base_url=cls.es_url,
            es_index='hx_nlp_bench_ut',
            sync_dir=sync_dir,
            require_ok_file=True,
        )
        cls.remote_srv.sync_from_directory(sync_dir, push_remote=True, require_ok_file=True)

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        cls.catalog = EsCatalog(
            opener,
            cls.es_url,
            'hx_nlp_bench_ut',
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
        cls._tmp_dir.cleanup()

    def _iter_engines(self):
        return (
            ('local', lambda p: self.local_srv.fuzzy_match(p)),
            ('remote_es', lambda p: self.remote_srv.fuzzy_match(p)),
            ('intranet_catalog', lambda p: self.catalog.match(p)),
        )

    def test_1_intrinsic_institution_ownership_prevents_product_and_bond_leakage(self) -> None:
        """全类型开放检索（entity_types=None）时，本征纯机构词仅返回唯一对应机构，不混入名下产品/资管/公司债。"""
        pure_inst_cases = [
            ('国泰海通', '601211.SH', '国泰海通证券股份有限公司'),
            ('招银', 'ORG_CMBWM', '招银理财有限责任公司'),
            ('信银', 'ORG_CITICWM', '信银理财有限责任公司'),
            ('南银', 'ORG_NJWM', '南银理财有限责任公司'),
            ('海通证券', '600837.SH', '海通证券股份有限公司'),
            ('国泰证券', 'ORG_GTJA', '国泰君安证券股份有限公司'),
            ('国君', 'ORG_GTJA', '国泰君安证券股份有限公司'),
            ('中信证券', '600030.SH', '中信证券股份有限公司'),
            ('易方达', '80000229', '易方达基金管理有限公司'),
        ]
        for query, exp_code, exp_full in pure_inst_cases:
            for label, fn in self._iter_engines():
                res = fn({'text': query})
                matches = res['matches']
                self.assertEqual(
                    len(matches),
                    1,
                    f'[{label}] {query!r} expected unique institution {exp_code}, got {[(m["entity_type"], m["code"], m["full_name"], m["score"]) for m in matches]}',
                )
                self.assertEqual(matches[0]['entity_type'], 'institution')
                self.assertEqual(matches[0]['code'], exp_code)
                self.assertEqual(matches[0]['full_name'], exp_full)

    def test_2_possessive_institution_to_product_homophone_and_omission_binding(self) -> None:
        """验证 `<机构> 的 <同音/省略策略词/省略前缀产品>` 双实体关联识别（如“国泰海通的君德利A、”）。"""
        for label, fn in self._iter_engines():
            res = fn({'text': '国泰海通的君德利A、'})
            got = [(m['entity_type'], m['text'], m['code'], m['short_name'] or m['full_name']) for m in res['matches']]
            self.assertEqual(
                got,
                [
                    ('institution', '国泰海通', '601211.SH', '国泰海通证券'),
                    ('plan', '君德利A', '952001', '国泰海通君得利短债A'),
                ],
                f'[{label}] unexpected matches for "国泰海通的君德利A、": {res["matches"]}',
            )

        # 泛化组合：历史谱系简称 + 破折号 + 英文期限 + 跨子品牌归属（如 华泰证券 -> 华泰紫金）
        generalized_pairs = [
            (
                '国君的君享--8',
                [('institution', '国君', 'ORG_GTJA'), ('plan', '君享--8', 'GTJAJX08')],
            ),
            (
                '国泰证券旗下的君享精选9',
                [('institution', '国泰证券', 'ORG_GTJA'), ('plan', '君享精选9', 'GTJAJX09')],
            ),
            (
                '招银家的金葵18M-1号',
                [('institution', '招银', 'ORG_CMBWM'), ('product', '金葵18M-1号', 'Z7001620000128')],
            ),
            (
                '信银的安盈象稳利14D-1号B',
                [('institution', '信银', 'ORG_CITICWM'), ('product', '安盈象稳利14D-1号B', 'Z7002626002298')],
            ),
            (
                '华泰证券管理的中融宝-1',
                [('institution', '华泰证券', '601688.SH'), ('plan', '中融宝-1', 'HTZJZR01')],
            ),
        ]
        for sentence, exp_triples in generalized_pairs:
            for label, fn in self._iter_engines():
                res = fn({'text': sentence})
                got_triples = [(m['entity_type'], m['text'], m['code']) for m in res['matches']]
                self.assertEqual(
                    got_triples,
                    exp_triples,
                    f'[{label}] {sentence!r} got {[(m["entity_type"], m["text"], m["code"], m["full_name"], m["score"]) for m in res["matches"]]}',
                )

    def test_3_multi_directional_spoken_sentence_and_competing_institution_disambiguation(self) -> None:
        """严格验证单句多指向性口语示例与同子品牌跨机构上下文消歧。"""
        sentence = '刚招银谈得共建02优不给福临广盈了，出给海通证券的优得利短债'
        expected = [
            ('institution', '招银', 'ORG_CMBWM', '招银理财有限责任公司'),
            ('bond', '共建02优', '183902.SH', '共建02优'),
            ('plan', '福临广盈', 'ZXFL_MAIN', '中信证券-福临广盈集合资产计划'),
            ('institution', '海通证券', '600837.SH', '海通证券股份有限公司'),
            ('plan', '优得利短债', 'HT_YDL_A', '海通证券-优得利短债A'),
        ]
        for label, fn in self._iter_engines():
            res = fn({'text': sentence})
            got = [
                (
                    m['entity_type'],
                    m['text'],
                    m['code'],
                    m['short_name'] if m['entity_type'] == 'bond' else m['full_name'],
                )
                for m in res['matches']
            ]
            self.assertEqual(
                got,
                expected,
                f'[{label}] unexpected multi-directional parse: {res["matches"]}',
            )

        # 同一库内同时存在 海通证券-优得利短债A 与 广发资管-优得利短债A 时，按前文支配机构动态切换唯一目标（含同音“优德利短债”）
        switch_cases = [
            (
                '出给海通证券的优得利短债',
                [('institution', '海通证券', '600837.SH'), ('plan', '优得利短债', 'HT_YDL_A')],
            ),
            (
                '出给海通证券的优德利短债',
                [('institution', '海通证券', '600837.SH'), ('plan', '优德利短债', 'HT_YDL_A')],
            ),
            (
                '出给广发资管的优得利短债',
                [('institution', '广发资管', '80357951'), ('plan', '优得利短债', 'GF_YDL_A')],
            ),
            (
                '刚才中信证券家的安享稳健1不给五矿信托的安享稳健1了，改给外贸信托的邮盈【11】号',
                [
                    ('institution', '中信证券', '600030.SH'),
                    ('plan', '安享稳健1', 'ZX_AX01'),
                    ('institution', '五矿信托', 'ORG_MINTR'),
                    ('plan', '安享稳健1', 'WK_AX01'),
                    ('institution', '外贸信托', 'ORG_FOTIC'),
                    ('plan', '邮盈【11】号', 'FOTIC_YY11'),
                ],
            ),
        ]
        for text, exp in switch_cases:
            for label, fn in self._iter_engines():
                res = fn({'text': text})
                got = [(m['entity_type'], m['text'], m['code']) for m in res['matches']]
                self.assertEqual(
                    got,
                    exp,
                    f'[{label}] {text!r} got {[(m["entity_type"], m["text"], m["code"], m["full_name"], m["score"]) for m in res["matches"]]}',
                )

    def test_4_abs_tranche_serial_and_seniority_strict_alignment(self) -> None:
        """验证 ABS 资产支持证券档位期次（01 vs 02）与优先/次级（优 vs 次）严格门控对齐。"""
        abs_cases = [
            ('共建02优', ['183902.SH']),
            ('共建2优', ['183902.SH']),
            ('共建02优先', ['183902.SH']),
            ('共建02次', ['183903.SH']),
            ('共建01优', ['183901.SH']),
            ('共建05优', []),
        ]
        for q, exp_codes in abs_cases:
            for label, fn in self._iter_engines():
                res = fn({'text': q, 'entity_types': ['bond']})
                got_codes = [m['code'] for m in res['matches']]
                self.assertEqual(got_codes, exp_codes, f'[{label}] ABS {q!r} got {res["matches"]}')


if __name__ == '__main__':
    unittest.main()
