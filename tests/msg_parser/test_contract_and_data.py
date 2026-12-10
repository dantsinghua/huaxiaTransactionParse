"""契约与测试数据自检（DATA-* / CON-*）。

DATA-* 不依赖 msg_parser，现在就运行：保证夹具与基准集、06 Trace、Schema 对得上，防止测试数据本身出错。
CON-01 在 msg_parser 任一实现模块出现后检查 §13 清单符号是否齐全（HUAXIA_MSG_PARSER_STRICT=1 时缺符号即失败）。
"""
from __future__ import annotations

import json
import re
import unittest

from . import _support as S

SCHEMA_DIR = S.ROOT / 'huaxia' / 'msg_parser' / 'llm' / 'prompts' / 'schemas'


def _load_schema(name: str) -> dict | None:
    p = SCHEMA_DIR / f'{name}.schema.json'
    return json.loads(p.read_text(encoding='utf-8')) if p.is_file() else None


def _check_fa_output(obj: dict) -> list[str]:
    """F-A 输出的最小结构校验（不依赖 jsonschema；与 fa_residual.schema.json 的 output 段一致）。"""
    errs = []
    if set(obj) - {'segment_id', 'events', 'unparsed'}:
        errs.append(f'多余顶层键 {set(obj) - {"segment_id", "events", "unparsed"}}')
    for ev in obj.get('events') or []:
        if set(ev) != {'target_ref', 'speech_act', 'fields', 'confidence'}:
            errs.append(f'event 键 {sorted(ev)}')
        for name, f in (ev.get('fields') or {}).items():
            if not isinstance(f, dict) or 'value' not in f or 'confidence' not in f:
                errs.append(f'{name} 不是 {{value,evidence,confidence}}')
    return errs


class DatasetSelfCheckTests(unittest.TestCase):

    def test_DATA_01_bench_ids_exist(self) -> None:
        """DATA-01 所有夹具引用的基准集回合（bench_id / bench_before / bench）都存在于 231 轮。"""
        ids = {t['id'] for t in S.load_benchmark()['full_231_turns']}
        refs = []
        for c in S.load_json('rule_layer_cases.json')['cases']:
            if c.get('bench_id'):
                refs.append((c['id'], c['bench_id']))
        for name in ('adversarial_llm_outputs.json', 'positive_llm_outputs.json', 'real_model_outputs.json'):
            for c in S.load_json(name)['cases']:
                for ref in ((c.get('setup') or {}).get('bench_before'), (c.get('message') or {}).get('bench') if isinstance(c.get('message'), dict) else None,
                            (c.get('cascade_check') or {}).get('bench')):
                    if ref:
                        refs.append((c['id'], ref))
        missing = [(cid, r) for cid, r in refs if r not in ids]
        self.assertEqual(missing, [])
        self.assertGreater(len(refs), 60)

    def test_DATA_02_segments_match_eval_harness(self) -> None:
        """DATA-02 会话段切分与 eval-harness 一致：R4–R104、R109–R238。"""
        segs = S.benchmark_segments()
        self.assertEqual([(s[0]['id'], s[-1]['id']) for s in segs], [('R4', 'R104'), ('R109', 'R238')])

    def test_DATA_03_rule_expectations_align_with_bench(self) -> None:
        """DATA-03 规则层期望与基准集 field_constraints(set) 不矛盾（冲突项必须登记在 conflicts 中）。"""
        bench = {b['id']: b for b in S.load_benchmark()['bad_cases_136']}
        rl = S.load_json('rule_layer_cases.json')
        conflicts = {(c['bench_id'], f) for c in rl['conflicts'] for f in re.split(r'[/、]', c['field'])}
        problems = []
        for c in rl['cases']:
            bid = c.get('bench_id')
            if not bid or bid not in bench:
                continue
            exp = c['expect']
            items = ([exp['inquiry']] if 'inquiry' in exp else []) + list(exp.get('inquiries', []))
            sets = {f['field']: f.get('value') for f in bench[bid]['expected_structured'].get('field_constraints', []) if f['op'] == 'set'}
            for it in items:
                for k, v in it['fields'].items():
                    if k in sets and (bid, k) not in conflicts and not S.num_eq(sets[k], v):
                        if k == 'bond_code' and str(sets[k]).lstrip('0') == str(v).lstrip('0'):
                            continue
                        problems.append((c['id'], bid, k, v, sets[k]))
        self.assertEqual(problems, [], '期望与基准集 set 约束冲突且未登记')

    def test_DATA_04_trace_keys_and_verbatim_outputs(self) -> None:
        """DATA-04 对抗夹具引用的 06 Trace 回合存在；R124/R172/R175/R214/R230 的旧输出确实含恶化字段（夹具忠实复现）。"""
        trace = S.load_trace()
        adv = S.load_json('adversarial_llm_outputs.json')
        for k in adv['legacy_trace_keys']:
            self.assertIn(k, trace)
        def fields(k):
            return json.loads(trace[k]['textevents_llm_raw'])['events'][0]['fields']
        self.assertEqual(fields('R172').get('volume_wan'), 3000.0)
        self.assertEqual(fields('R175').get('volume_wan'), 80.0)
        self.assertEqual(fields('R214').get('volume_wan'), 1000.0)
        self.assertEqual(fields('R230').get('volume_wan'), 2000.0)
        self.assertEqual(fields('R230').get('settlement_raw'), '12.23+0')
        self.assertEqual(json.loads(trace['R124']['textevents_llm_raw'])['events'][0]['intent'], 'CANCEL')
        self.assertEqual(fields('R198').get('bond_name'), '22中国信达债01')

    def test_DATA_05_mock_outputs_follow_flow_schemas(self) -> None:
        """DATA-05 新协议模拟输出符合 dify-flows 的 output Schema 结构（缺证据的 ADV-10 是故意违规）。"""
        if _load_schema('fa_residual') is None:
            self.skipTest('schemas 未就绪')
        fb_req = set(_load_schema('fb_speech_act')['output']['required'])
        fc_req = set(_load_schema('fc_quote_residual')['output']['properties']['quotes']['items']['required'])
        for name in ('adversarial_llm_outputs.json', 'positive_llm_outputs.json'):
            for c in S.load_json(name)['cases']:
                if c.get('fa_output') and c['id'] != 'ADV-10':
                    self.assertEqual(_check_fa_output(json.loads(S.render_output(c['fa_output']))), [], c['id'])
                if c.get('fb_output'):
                    self.assertEqual(fb_req - set(c['fb_output']), set(), c['id'])
                if c.get('fc_output'):
                    for q in c['fc_output']['quotes']:
                        self.assertEqual(fc_req - set(q), set(), c['id'])
        for f, out in S.DEFAULT_OUTPUTS.items():
            if f == 'F-A':
                self.assertEqual(_check_fa_output(json.loads(S.render_output(out))), [])
            if f == 'F-B':
                self.assertEqual(fb_req - set(out), set())

    def test_DATA_06_formatted_samples_complete(self) -> None:
        """DATA-06 S01–S20 原文齐全（与 04 号台账计数一致）；B01–B29 原文与期望条数齐全。"""
        fmt = S.load_json('formatted_quote_samples.json')
        self.assertEqual([s['id'] for s in fmt['samples']], [f'S{i:02d}' for i in range(1, 21)])
        self.assertTrue(all(s['raw_text'] and s['expected_quote_count'] for s in fmt['samples']))
        self.assertEqual(sum(s['expected_quote_count'] for s in fmt['samples']), 133, '04 台账 §1.1 共 133 只（eval-harness #23 口径）')
        self.assertEqual([b['id'] for b in fmt['batch_corpus']], [f'B{i:02d}' for i in range(1, 30)])
        self.assertTrue(all(b['raw_text'] and b['expected_quote_count'] is not None for b in fmt['batch_corpus']))

    def test_DATA_07_real_model_outputs_verbatim(self) -> None:
        """DATA-07 真模型有害输出与 dify-flows 原始结果文件逐字一致（若文件存在）。"""
        src = S.ROOT / 'outputs' / 'msg_parser_probe' / 'v1' / 'results.jsonl'
        if not src.is_file():
            self.skipTest('outputs/msg_parser_probe/v1/results.jsonl 不存在')
        rows = {(r['case_id'], r['run_id']): r['text'] for r in map(json.loads, src.read_text(encoding='utf-8').splitlines())}
        for c in S.load_json('real_model_outputs.json')['cases']:
            self.assertEqual(rows.get((c['probe_case'], c['run_id'])), c['raw_text'], c['id'])

    def test_DATA_08_case_ids_unique(self) -> None:
        """DATA-08 用例编号唯一。"""
        ids = []
        for name in ('rule_layer_cases.json', 'adversarial_llm_outputs.json', 'positive_llm_outputs.json', 'report_cases.json', 'real_model_outputs.json'):
            ids += [c['id'] for c in S.load_json(name)['cases']]
        ids += [c['id'] for c in S.load_json('api_contract_cases.json')['error_cases']]
        self.assertEqual(len(ids), len(set(ids)), [i for i in ids if ids.count(i) > 1])


class ContractSymbolTests(unittest.TestCase):

    def test_CON_01_contract_symbols_complete(self) -> None:
        """CON-01 §13 接口清单符号齐全（msg_parser 未开工时 skip；STRICT=1 时缺一即失败）。"""
        present, missing = S.missing_contract_symbols()
        if not present:
            self.skipTest('huaxia.msg_parser 尚未实现')
        if missing and not S.STRICT:
            self.skipTest(f'开发中，缺 {len(missing)} 个符号：{missing[:8]}…（设置 HUAXIA_MSG_PARSER_STRICT=1 强制检查）')
        self.assertEqual(missing, [])


if __name__ == '__main__':
    unittest.main()
