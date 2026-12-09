"""Batch 3 回归单测：ES 四文件同步、_bulk 动作单元原子分批、.ok 门控、Alias 无损切换、远端/本地模糊匹配一致性与引擎结果零原地篡改。"""
from __future__ import annotations

import copy
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.parse
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / 'deploy' / 'intranet') not in sys.path:
    sys.path.insert(0, str(ROOT / 'deploy' / 'intranet'))

from huaxia.es_sync_fuzzy import (  # noqa: E402
    EsFuzzyService,
    _edit_within,
    _split_sync_line,
    collapse_fuzzy_hits,
    expand_uploaded_sync_items,
    parse_es_sync_txt_content,
)
from huaxia.msg_receiver_service import build_money_ui_view, build_spot_ui_view  # noqa: E402
from runtime.entity_sync import ElasticIndex, SyncError, main as entity_sync_main, run_file_sync  # noqa: E402
from runtime.es_search import EsCatalog, _collapse, _requested_types, candidate_spans  # noqa: E402
from runtime.feed import ContractError  # noqa: E402


def _wildcard_to_regex(pattern: str) -> re.Pattern[str]:
    out = ['^']
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == '\\' and i + 1 < len(pattern):
            out.append(re.escape(pattern[i + 1]))
            i += 2
            continue
        if ch == '*':
            out.append('.*')
        elif ch == '?':
            out.append('.')
        else:
            out.append(re.escape(ch))
        i += 1
    out.append('$')
    return re.compile(''.join(out), re.IGNORECASE | re.DOTALL)


class _StrictEs717SimState:
    """模拟真实 Elasticsearch 7.17 的 _bulk、_msearch、_alias 与物理索引行为。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.indices: dict[str, dict[str, dict]] = {}
        self.aliases: dict[str, set[str]] = {}
        self.bulk_requests: list[list[str]] = []
        self.msearch_queries: list[dict] = []
        self.alias_ops_history: list[list[dict]] = []
        self.deleted_indices: list[str] = []
        self.fail_on_bulk_call: int | None = None
        self.partial_error_on_bulk_call: int | None = None
        self.bulk_call_count = 0

    def resolve_target_indices(self, name: str) -> list[str]:
        if name in self.indices:
            return [name]
        if name in self.aliases:
            return sorted(idx for idx in self.aliases[name] if idx in self.indices)
        return []


def _start_es717_sim_server(state: _StrictEs717SimState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _reply_json(self, status: int, body: dict) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_HEAD(self):
            path = urllib.parse.urlsplit(self.path).path.strip('/')
            with state.lock:
                exists = bool(state.resolve_target_indices(path))
            self.send_response(200 if exists else 404)
            self.end_headers()

        def do_GET(self):
            path = urllib.parse.urlsplit(self.path).path
            if path in ('', '/'):
                return self._reply_json(200, {'version': {'number': '7.17.18'}})
            if path.startswith('/_alias/'):
                target = path[len('/_alias/') :].strip('/')
                with state.lock:
                    if target in state.aliases:
                        resp = {
                            phys: {'aliases': {target: {}}}
                            for phys in sorted(state.aliases[target])
                            if phys in state.indices
                        }
                        if resp:
                            return self._reply_json(200, resp)
                return self._reply_json(404, {'error': 'alias_not_found', 'status': 404})
            return self._reply_json(404, {'error': 'not_found'})

        def do_PUT(self):
            path = urllib.parse.urlsplit(self.path).path.strip('/')
            length = int(self.headers.get('Content-Length') or '0')
            body = json.loads(self.rfile.read(length).decode('utf-8')) if length > 0 else {}
            with state.lock:
                state.indices.setdefault(path, {})
                for alias_name in (body.get('aliases') or {}):
                    state.aliases.setdefault(alias_name, set()).add(path)
            return self._reply_json(200, {'acknowledged': True, 'index': path})

        def do_DELETE(self):
            path = urllib.parse.urlsplit(self.path).path.strip('/')
            with state.lock:
                if path not in state.indices:
                    return self._reply_json(404, {'error': 'index_not_found'})
                del state.indices[path]
                state.deleted_indices.append(path)
                for aset in state.aliases.values():
                    aset.discard(path)
            return self._reply_json(200, {'acknowledged': True})

        def do_POST(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            length = int(self.headers.get('Content-Length') or '0')
            raw_bytes = self.rfile.read(length) if length > 0 else b''

            if path.endswith('/_refresh'):
                return self._reply_json(200, {'_shards': {'total': 1, 'successful': 1, 'failed': 0}})

            if path == '/_aliases':
                body = json.loads(raw_bytes.decode('utf-8'))
                actions = body.get('actions') or []
                with state.lock:
                    state.alias_ops_history.append(actions)
                    for act in actions:
                        if 'remove' in act:
                            rm = act['remove']
                            state.aliases.get(rm['alias'], set()).discard(rm['index'])
                        if 'add' in act:
                            ad = act['add']
                            if ad['index'] in state.aliases:
                                return self._reply_json(400, {'error': 'invalid_alias_target'})
                            if ad['alias'] in state.indices:
                                return self._reply_json(400, {'error': 'concrete_index_conflict'})
                            state.aliases.setdefault(ad['alias'], set()).add(ad['index'])
                return self._reply_json(200, {'acknowledged': True})

            if path == '/_bulk':
                raw_str = raw_bytes.decode('utf-8')
                if not raw_str.endswith('\n'):
                    return self._reply_json(400, {'error': 'bulk_missing_trailing_newline'})
                lines = raw_str[:-1].split('\n')
                with state.lock:
                    state.bulk_call_count += 1
                    cur_call = state.bulk_call_count
                    state.bulk_requests.append(lines)
                    if state.fail_on_bulk_call == cur_call:
                        return self._reply_json(500, {'error': 'simulated_es_500'})
                    if state.partial_error_on_bulk_call == cur_call:
                        return self._reply_json(200, {'took': 2, 'errors': True, 'items': []})

                    # 严格按 ES 7.17 _bulk 协议逐行校验，绝不允许孤立的 index 元数据行或孤立文档行
                    i = 0
                    items_resp = []
                    staged_ops: list[tuple[str, str, str, dict | None]] = []
                    while i < len(lines):
                        try:
                            meta = json.loads(lines[i])
                        except Exception:
                            return self._reply_json(400, {'error': f'malformed_json_at_line_{i}'})
                        if not isinstance(meta, dict) or len(meta) != 1:
                            return self._reply_json(400, {'error': f'invalid_action_header_at_line_{i}'})
                        if 'delete' in meta:
                            info = meta['delete']
                            if not isinstance(info, dict) or not info.get('_index') or not info.get('_id'):
                                return self._reply_json(400, {'error': f'invalid_delete_meta_at_line_{i}'})
                            staged_ops.append(('delete', info['_index'], info['_id'], None))
                            items_resp.append({'delete': {'_id': info['_id'], 'status': 200}})
                            i += 1
                        elif 'index' in meta:
                            info = meta['index']
                            if not isinstance(info, dict) or not info.get('_index') or not info.get('_id'):
                                return self._reply_json(400, {'error': f'invalid_index_meta_at_line_{i}'})
                            if i + 1 >= len(lines):
                                return self._reply_json(400, {'error': 'orphaned_index_meta_at_end_of_chunk'})
                            try:
                                doc = json.loads(lines[i + 1])
                            except Exception:
                                return self._reply_json(400, {'error': f'malformed_doc_json_at_line_{i + 1}'})
                            if not isinstance(doc, dict) or 'index' in doc or 'delete' in doc:
                                return self._reply_json(400, {'error': f'action_split_corruption_at_line_{i + 1}'})
                            staged_ops.append(('index', info['_index'], info['_id'], doc))
                            items_resp.append({'index': {'_id': info['_id'], 'status': 201}})
                            i += 2
                        else:
                            return self._reply_json(400, {'error': f'unexpected_action_at_line_{i}'})

                    for op, target_name, doc_id, doc in staged_ops:
                        phys_list = state.resolve_target_indices(target_name)
                        if not phys_list:
                            state.indices.setdefault(target_name, {})
                            phys_list = [target_name]
                        phys = phys_list[0]
                        if op == 'delete':
                            state.indices[phys].pop(doc_id, None)
                        else:
                            state.indices[phys][doc_id] = doc
                return self._reply_json(200, {'took': 1, 'errors': False, 'items': items_resp})

            if path == '/_msearch':
                lines = raw_bytes.decode('utf-8').splitlines()
                responses = []
                with state.lock:
                    for idx in range(0, len(lines), 2):
                        hdr = json.loads(lines[idx])
                        qbody = json.loads(lines[idx + 1])
                        state.msearch_queries.append(qbody)
                        target_name = hdr.get('index', '')
                        phys_list = state.resolve_target_indices(target_name)
                        docs = [d for p in phys_list for d in state.indices.get(p, {}).values()]
                        matched = _eval_es717_query(docs, qbody.get('query') or {}, qbody.get('size', 10))
                        responses.append({
                            'took': 1,
                            'timed_out': False,
                            '_shards': {'total': 1, 'successful': 1, 'failed': 0},
                            'hits': {'hits': [{'_score': 3.0, '_source': d} for d in matched]},
                        })
                return self._reply_json(200, {'responses': responses})

            return self._reply_json(404, {'error': 'unknown_endpoint'})

    srv = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    host, port = srv.server_address
    return srv, f'http://{host}:{port}'


def _get_doc_field_values(doc: dict, field: str, *, analyzed_lowercase: bool = False) -> list[str]:
    base_field = field[:-len('.keyword')] if field.endswith('.keyword') else field
    if base_field.startswith('metadata.'):
        sub_k = base_field.split('.', 1)[1]
        val = (doc.get('metadata') or {}).get(sub_k)
    else:
        val = doc.get(base_field)
    vals: list[str] = []
    if isinstance(val, str) and val:
        vals.append(val)
    elif isinstance(val, list):
        vals.extend(str(x) for x in val if isinstance(x, str) and x)
    if analyzed_lowercase:
        return [v.lower() for v in vals]
    return vals


def _eval_es717_query(docs: list[dict], query: dict, size: int) -> list[dict]:
    bclause = query.get('bool') or {}
    filters = bclause.get('filter') or []
    shoulds = bclause.get('should') or []
    out: list[dict] = []
    for doc in docs:
        ok_filter = True
        for flt in filters:
            if 'term' in flt:
                fk, fv = next(iter(flt['term'].items()))
                if doc.get(fk) != fv:
                    ok_filter = False
                    break
        if not ok_filter:
            continue

        hit_should = not shoulds
        for sh in shoulds:
            if 'term' in sh:
                fk, fv = next(iter(sh['term'].items()))
                # ES 7.17 keyword term 严格区分大小写与全半角
                if fv in _get_doc_field_values(doc, fk, analyzed_lowercase=False):
                    hit_should = True
                    break
            elif 'wildcard' in sh:
                fk, wspec = next(iter(sh['wildcard'].items()))
                pat = wspec['value'] if isinstance(wspec, dict) else str(wspec)
                rx = _wildcard_to_regex(pat)
                if any(rx.match(v) for v in _get_doc_field_values(doc, fk, analyzed_lowercase=False)):
                    hit_should = True
                    break
            elif 'multi_match' in sh:
                mm = sh['multi_match']
                q_str = str(mm.get('query') or '').lower()
                fuzz = int(mm.get('fuzziness') or 0)
                for fspec in (mm.get('fields') or []):
                    fname = fspec.split('^', 1)[0]
                    # hx_name analyzer: keyword tokenizer + lowercase filter (不做 NFKC 转换)
                    for v_low in _get_doc_field_values(doc, fname, analyzed_lowercase=True):
                        if _edit_within(q_str, v_low, fuzz) is not None:
                            hit_should = True
                            break
                    if hit_should:
                        break
        if hit_should:
            out.append(doc)
            if len(out) >= size:
                break
    return out


class ReviewBatch3EsSyncFuzzyTests(unittest.TestCase):
    # =========================================================================
    # 1. P0-5: _bulk 动作单元原子分批与远端优先事务顺序
    # =========================================================================
    def test_p0_5_odd_deletes_plus_over_1000_docs_bulk_atomic_units_no_split(self):
        """奇数条 delete + >1000 条文档替换同步时，每批按 1000 个完整动作单元切块，绝不劈裂 index 元数据行与文档行。"""
        sim = _StrictEs717SimState()
        srv_http, es_url = _start_es717_sim_server(sim)
        self.addCleanup(srv_http.server_close)
        self.addCleanup(srv_http.shutdown)

        es_srv = EsFuzzyService(es_base_url=es_url, es_index='hx_bulk_test')
        # 第 1 次同步写入 4 条债券（其中 3 条将在下一轮被删除，制造奇数 3 条 delete_ids）
        init_txt = '\n'.join([
            '旧债券一号,旧债01,900001,IB',
            '旧债券二号,旧债02,900002,IB',
            '旧债券三号,旧债03,900003,IB',
            '保留债券零号,保留00,100000,IB',
        ])
        r1 = es_srv.sync_files_payload([{'filename': 'hx_yingmi_bond_es_sync_20261208.txt', 'content': init_txt}])
        self.assertTrue(r1['ok'])
        self.assertEqual(es_srv.counts_by_type()['bond'], 4)

        sim.bulk_requests.clear()
        # 第 2 次替换同步写入 1050 条债券（保留 100000.IB -> 产生 3 条奇数 delete + 1050 条 index = 1053 个动作单元）
        lines_1050 = ['保留债券零号,保留00,100000,IB'] + [
            f'批量压测债券{i:04d},压测债{i:04d},{200000 + i},IB' for i in range(1, 1050)
        ]
        r2 = es_srv.sync_files_payload([
            {'filename': 'hx_yingmi_bond_es_sync_20261209.txt', 'content': '\n'.join(lines_1050)},
        ])
        self.assertTrue(r2['ok'])
        self.assertEqual(r2['remote_es']['bulk_deleted'], 3)
        self.assertEqual(r2['remote_es']['bulk_indexed'], 1050)
        self.assertEqual(r2['remote_es']['bulk_actions'], 1053)
        self.assertEqual(len(sim.bulk_requests), 2)
        # 第 1 批：3 条 1 行 delete + 997 条 2 行 index = 1997 行（1000 个完整动作单元）
        self.assertEqual(len(sim.bulk_requests[0]), 3 + 997 * 2)
        # 第 2 批：53 条 2 行 index = 106 行（53 个完整动作单元）
        self.assertEqual(len(sim.bulk_requests[1]), 53 * 2)
        self.assertEqual(len(sim.indices['hx_bulk_test']), 1050)

    def test_p0_5_remote_es_failure_keeps_local_memory_inverted_index_and_snapshot_unpolluted(self):
        """远端 ES 推送抛异常（HTTP 500 或 partial errors）时，本地内存 _docs、倒排索引、同步历史与磁盘快照必须零污染。"""
        sim = _StrictEs717SimState()
        srv_http, es_url = _start_es717_sim_server(sim)
        self.addCleanup(srv_http.server_close)
        self.addCleanup(srv_http.shutdown)

        with tempfile.TemporaryDirectory() as tmp:
            snap_path = Path(tmp) / 'es_snapshot.json'
            es_srv = EsFuzzyService(es_base_url=es_url, es_index='hx_tx_test', storage_path=snap_path)
            es_srv.sync_files_payload([
                {'filename': 'hx_yingmi_bond_es_sync_20261208.txt', 'content': '1999年度上海市城市建设债券,99上海城建债,110066,IB\n'},
                {'filename': 'hx_yingmi_org_es_sync_20261208.txt', 'content': '中信证券股份有限公司,中信证券,ORG100002\n'},
            ])
            docs_before = copy.deepcopy(es_srv._docs)
            hist_before = copy.deepcopy(es_srv._sync_history)
            snap_bytes_before = snap_path.read_bytes()

            # 模拟下一轮远端 _bulk HTTP 500 失败
            sim.fail_on_bulk_call = sim.bulk_call_count + 1
            with self.assertRaises(Exception):
                es_srv.sync_files_payload([
                    {'filename': 'hx_yingmi_bond_es_sync_20261209.txt', 'content': '脏替换债券,脏债01,999999,SH\n'},
                ])

            self.assertEqual(es_srv._docs, docs_before)
            self.assertEqual(es_srv._sync_history, hist_before)
            self.assertEqual(snap_path.read_bytes(), snap_bytes_before)
            self.assertEqual(es_srv.fuzzy_match({'text': '999999.SH'})['matches'], [])
            hit_old = es_srv.fuzzy_match({'text': '110066.IB'})['matches']
            self.assertEqual(len(hit_old), 1)
            self.assertEqual(hit_old[0]['code'], '110066.IB')

            # 模拟远端 _bulk 返回 errors=true 部分失败
            sim.fail_on_bulk_call = None
            sim.partial_error_on_bulk_call = sim.bulk_call_count + 1
            with self.assertRaises(RuntimeError):
                es_srv.sync_files_payload([
                    {'filename': 'hx_yingmi_org_es_sync_20261209.txt', 'content': '某失败机构,失败机构,ORG999999\n'},
                ])
            self.assertEqual(es_srv._docs, docs_before)
            self.assertEqual(snap_path.read_bytes(), snap_bytes_before)

    # =========================================================================
    # 2. P1-1: 远端 ES 模式归一化精确命中召回与 short_name wildcard 补齐
    # =========================================================================
    def test_p1_1_remote_and_local_normalized_exact_recall_fullwidth_parens_and_lowercase(self):
        """远端 ES 与本地索引对全角括号 25农行二级资本债01A（BC）及小写 24首旅mtn011b 均以 exact(1.0) 一致召回。"""
        sim = _StrictEs717SimState()
        srv_http, es_url = _start_es717_sim_server(sim)
        self.addCleanup(srv_http.server_close)
        self.addCleanup(srv_http.shutdown)

        bond_txt = (
            '2025年中国农业银行股份有限公司二级资本债券(第一期)(品种一)(债券通),25农行二级资本债01A(BC),232580016,IB\n'
            '北京首旅酒店(集团)股份有限公司2024年度第十一期中期票据(品种二),24首旅MTN011B,102400866,IB\n'
        )
        remote_srv = EsFuzzyService(es_base_url=es_url, es_index='hx_p1_1')
        local_srv = EsFuzzyService(es_index='hx_p1_1')
        for s in (remote_srv, local_srv):
            s.sync_files_payload([{'filename': 'hx_yingmi_bond_es_sync_20261208.txt', 'content': bond_txt}])

        # 额外插入一条仅有 short_name（aliases 为空）的文档到远端 ES，验证 short_name wildcard + eff_stage='exact' 提级
        with sim.lock:
            sim.indices['hx_p1_1']['bond-short-only'] = {
                'entity_id': 'bond-short-only',
                'entity_type': 'bond',
                'name': '2025年国开科创专项债券',
                'short_name': '25国开科创01A(BC)',
                'code': '250288.IB',
                'aliases': [],
                'codes': ['250288.IB'],
                'version': 1,
                'reviewed': True,
                'status': 'active',
                'active': True,
                'metadata': {'active': True, 'bond_code': '250288.IB'},
            }

        for query_text, expected_code in (
            ('25农行二级资本债01A（BC）', '232580016.IB'),
            ('询一下25农行二级资本债01A（BC）能做吗', '232580016.IB'),
            ('24首旅mtn011b', '102400866.IB'),
            ('102400866.ib', '102400866.IB'),
        ):
            r_rem = remote_srv.fuzzy_match({'text': query_text, 'entity_types': ['bond']})
            r_loc = local_srv.fuzzy_match({'text': query_text, 'entity_types': ['bond']})
            self.assertGreaterEqual(len(r_rem['matches']), 1, query_text)
            self.assertEqual(r_rem['matches'][0]['code'], expected_code)
            self.assertEqual(r_rem['matches'][0]['match_stage'], 'exact')
            self.assertEqual(r_rem['matches'][0]['score'], 1.0)
            self.assertEqual(
                (r_rem['matches'][0]['code'], r_rem['matches'][0]['match_stage'], r_rem['matches'][0]['score']),
                (r_loc['matches'][0]['code'], r_loc['matches'][0]['match_stage'], r_loc['matches'][0]['score']),
            )

        # 验证仅含 short_name 的文档在全角括号+小写混合查询下通过 Stage 3 short_name wildcard 召回并提级为 exact
        r_short_only = remote_srv.fuzzy_match({'text': '25国开科创01a（bc）', 'entity_types': ['bond']})
        self.assertEqual(len(r_short_only['matches']), 1)
        self.assertEqual(r_short_only['matches'][0]['entity_id'], 'bond-short-only')
        self.assertEqual(r_short_only['matches'][0]['match_stage'], 'exact')
        self.assertEqual(r_short_only['matches'][0]['score'], 1.0)

        # 同步验证 deploy/intranet/runtime/es_search.py (EsCatalog) 表现一致
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        catalog = EsCatalog(
            opener,
            es_url,
            'hx_p1_1',
            None,
            5,
            10,
            {'bond': ('name', 'alias', 'code')},
        )
        for q_cat, exp_id in (
            ('25农行二级资本债01A（BC）', 'bond-232580016.IB'),
            ('24首旅mtn011b', 'bond-102400866.IB'),
            ('25国开科创01a（bc）', 'bond-short-only'),
        ):
            c_out = catalog.match({'entity_types': 'bond', 'text': q_cat})
            self.assertEqual(c_out['matches'][0]['entity_id'], exp_id)
            self.assertEqual(c_out['matches'][0]['match_stage'], 'exact')
            self.assertEqual(c_out['matches'][0]['score'], 1.0)

    # =========================================================================
    # 3. P1-2: 长句纯券码防截断、_collapse 长区间优先及重叠合并、两套接口契约对齐
    # =========================================================================
    def test_p1_2_long_clause_trailing_plain_codes_collapse_multi_overlap_and_contract_alignment(self):
        """首句超 35 字无标点长句不再挤占后文纯数字代码/带连字符代码与后续分句；_collapse 合并多重叠旧区间。"""
        long_prefix = '这是一段完全没有标点也没有连接词的超长三十八字前置交易背景说明描述文本内容一二三四五'
        query = f'{long_prefix}，然后再核验1105001、ZX-001以及海岳信托锦程8号'
        spans, _ = candidate_spans(query)
        span_by_text = {s['text']: s for s in spans}
        self.assertIn('1105001', span_by_text)
        self.assertTrue(span_by_text['1105001'].get('code_token'))
        self.assertIn('ZX-001', span_by_text)
        self.assertTrue(span_by_text['ZX-001'].get('code_token'))
        self.assertIn('海岳信托锦程8号', span_by_text)

        # 验证 _collapse：长区间优先 + 优于多个不互叠短区间时替换首个并删除其余重叠旧区间
        raw_hits = [
            {'entity_type': 'institution', 'entity_id': 'org-1', 'start': 0, 'end': 4, 'score': 0.85, 'text': '中信证券'},
            {'entity_type': 'institution', 'entity_id': 'org-1', 'start': 6, 'end': 10, 'score': 0.85, 'text': '有限公司'},
            {'entity_type': 'institution', 'entity_id': 'org-1', 'start': 0, 'end': 10, 'score': 1.0, 'text': '中信证券股份有限公司'},
        ]
        collapsed_rt = _collapse(raw_hits, ['institution'])
        self.assertEqual(len(collapsed_rt), 1)
        self.assertEqual((collapsed_rt[0]['start'], collapsed_rt[0]['end']), (0, 10))

        # 即使刻意构造非标准输入使两个短区间先入 kept、长更优区间后处理，也绝不残留第二个重叠旧区间
        collapsed_fz = collapse_fuzzy_hits(raw_hits, ['institution'])
        self.assertEqual(len(collapsed_fz), 1)
        self.assertEqual((collapsed_fz[0]['start'], collapsed_fz[0]['end']), (0, 10))

        # 同分同起点不同长度时，长区间优先胜出
        tie_hits = [
            {'entity_type': 'bond', 'entity_id': 'b-1', 'start': 0, 'end': 4, 'score': 1.0, 'text': '短名'},
            {'entity_type': 'bond', 'entity_id': 'b-1', 'start': 0, 'end': 10, 'score': 1.0, 'text': '完整长债券简称'},
        ]
        self.assertEqual(_collapse(tie_hits, ['bond'])[0]['end'], 10)

        # 验证 _requested_types 兼容逗号分隔字符串、空字符串默认全开、空列表/非法类型/超长列表抛 ContractError
        enabled = {'institution': ('name',), 'bond': ('code',), 'plan': ('name',), 'product': ('name',)}
        self.assertEqual(_requested_types('bond,institution', enabled), ['bond', 'institution'])
        self.assertEqual(_requested_types('', enabled), ['institution', 'bond', 'plan', 'product'])
        with self.assertRaises(ContractError) as e_empty_list:
            _requested_types([], enabled)
        self.assertEqual(str(e_empty_list.exception), 'MATCH_TYPES_INVALID')
        with self.assertRaises(ContractError) as e_empty_csv:
            _requested_types(' , , ', enabled)
        self.assertEqual(str(e_empty_csv.exception), 'MATCH_TYPES_INVALID')
        with self.assertRaises(ContractError) as e_overlong:
            _requested_types(['bond', 'institution', 'plan', 'product', 'bond', 'plan', 'org'], enabled)
        self.assertEqual(str(e_overlong.exception), 'MATCH_TYPES_INVALID')
        with self.assertRaises(ContractError) as e_bad_type:
            _requested_types('bond,unknown_type', enabled)
        self.assertEqual(str(e_bad_type.exception), 'MATCH_TYPE_INVALID')

        # 验证 EsFuzzyService.fuzzy_match 的 size 正整数校验与 top_k 裁剪
        srv = EsFuzzyService(sync_dir=ROOT / 'datasets' / 'es_sync_samples')
        multi_text = '请问中信证券的华泰鸿利3号用华夏纯债30天A买110066.IB能做2000万吗'
        full_res = srv.fuzzy_match({'text': multi_text})
        self.assertGreaterEqual(full_res['match_count'], 4)
        sliced_res = srv.fuzzy_match({'text': multi_text, 'size': 2})
        self.assertEqual(len(sliced_res['matches']), 2)
        self.assertEqual(sliced_res['match_count'], 2)
        self.assertEqual(sum(g['count'] for g in sliced_res['grouped_matches'].values()), 2)
        for bad_size in (0, -3, True, 'abc'):
            with self.assertRaises(ValueError):
                srv.fuzzy_match({'text': multi_text, 'size': bad_size})

    # =========================================================================
    # 4. P1-3: .ok 门控、逐类落盘、全量 Alias 切换、TSV 内嵌逗号、超列拒绝、Zip 炸弹、补跑窗口
    # =========================================================================
    def test_p1_3_ok_gating_per_kind_atomic_state_and_env_template(self):
        """验证 entity_sync .ok 门控（函数默认 False、CLI main 默认 True）、逐类立即写盘防幽灵文档及配置模板。"""
        env_example = (ROOT / 'deploy' / 'intranet' / 'packaging' / 'entity-sync.env.example').read_text(encoding='utf-8')
        self.assertIn('SYNC_REQUIRE_OK=true', env_example)

        sim = _StrictEs717SimState()
        srv_http, es_url = _start_es717_sim_server(sim)
        self.addCleanup(srv_http.server_close)
        self.addCleanup(srv_http.shutdown)

        with tempfile.TemporaryDirectory() as folder:
            sync_dir = Path(folder) / 'sync_files'
            sync_dir.mkdir()
            state_path = Path(folder) / 'state.json'
            (sync_dir / 'hx_yingmi_bond_es_sync_20261208.txt').write_text(
                '债一,债1,110066,IB\n债二,债2,110067,IB\n',
                encoding='utf-8',
            )
            (sync_dir / 'hx_yingmi_org_es_sync_20261208.txt').write_text(
                '机构一,机1,ORG001\n',
                encoding='utf-8',
            )

            # 1) CLI main() 默认强制要求 .ok：无 .ok 文件时返回码为 1 且绝不提前入库
            env_vars = {
                'ES_BASE_URL': es_url,
                'ES_INDEX': 'hx_cli_ok_test',
                'SYNC_STATE_FILE': str(state_path),
                'LOG_DIR': str(Path(folder) / 'logs'),
            }
            with patch.dict(os.environ, env_vars, clear=False):
                os.environ.pop('SYNC_REQUIRE_OK', None)
                os.environ.pop('ES_SYNC_REQUIRE_OK', None)
                rc_no_ok = entity_sync_main(['sync', '--sync-dir', str(sync_dir)])
            self.assertEqual(rc_no_ok, 1)
            self.assertEqual(sim.indices.get('hx_cli_ok_test', {}), {})

            # 2) 验证逐类原子落盘：第 1 类 bond 成功、第 2 类 org 失败时，state_path 已持久化 bond 的 entity_ids
            class _FailOnSecondBulk:
                def __init__(self):
                    self.calls = []

                def bulk(self, actions):
                    self.calls.append(actions)
                    if len(self.calls) == 2:
                        raise SyncError('ELASTICSEARCH_BULK_REJECTED')

            partial_es = _FailOnSecondBulk()
            with self.assertRaises(SyncError):
                run_file_sync(sync_dir, partial_es, state_path, batch=10, full=False)

            self.assertTrue(state_path.is_file())
            saved_partial = json.loads(state_path.read_text(encoding='utf-8'))
            self.assertIn('bond', saved_partial['files'])
            self.assertEqual(saved_partial['files']['bond']['entity_ids'], ['bond-110066.IB', 'bond-110067.IB'])
            self.assertNotIn('org', saved_partial['files'])

            # 下一轮 bond 删除了 110067.IB，因上一轮已落盘 bond 状态，必须准确生成 delete('bond-110067.IB') 杜绝幽灵文档
            (sync_dir / 'hx_yingmi_bond_es_sync_20261209.txt').write_text('债一,债1,110066,IB\n', encoding='utf-8')
            ok_es = _FailOnSecondBulk()
            ok_es.bulk = lambda actions: ok_es.calls.append(actions)  # type: ignore[method-assign]
            summary_recover = run_file_sync(sync_dir, ok_es, state_path, batch=10, full=False)
            self.assertEqual(summary_recover['deleted'], 1)
            deleted_ids = [a['entity_id'] for batch_acts in ok_es.calls for a in batch_acts if a['op'] == 'delete']
            self.assertEqual(deleted_ids, ['bond-110067.IB'])

    def test_p1_3_zero_downtime_alias_atomic_swap_and_legacy_concrete_fallback(self):
        """验证 ElasticIndex 全量同步创建 ${index}_${ts} -> 写入 -> /_aliases 原子切换并删旧物理索引，且兼容遗留物理索引。"""
        sim = _StrictEs717SimState()
        srv_http, es_url = _start_es717_sim_server(sim)
        self.addCleanup(srv_http.server_close)
        self.addCleanup(srv_http.shutdown)

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        elastic = ElasticIndex(opener, es_url, 'hx_master_alias', None, 10)

        with tempfile.TemporaryDirectory() as folder:
            sync_dir = Path(folder) / 'sync'
            sync_dir.mkdir()
            state_path = Path(folder) / 'state.json'
            (sync_dir / 'hx_yingmi_bond_es_sync_20261208.txt').write_text(
                '首版债券一,首债1,110001,IB\n首版债券二,首债2,110002,IB\n',
                encoding='utf-8',
            )
            (sync_dir / 'hx_yingmi_bond_es_sync_20261208.ok').write_text('', encoding='utf-8')

            # 首次 full：尚不存在物理索引 -> 创建带时间戳物理索引并绑定 alias
            s1 = run_file_sync(sync_dir, elastic, state_path, batch=10, full=True, require_ok_file=True)
            self.assertTrue(s1['alias_swapped'])
            phys1 = s1['physical_index']
            self.assertTrue(phys1.startswith('hx_master_alias_'))
            self.assertEqual(sim.aliases['hx_master_alias'], {phys1})
            self.assertEqual(set(sim.indices[phys1].keys()), {'bond-110001.IB', 'bond-110002.IB'})

            # 第二次 full：构建新物理索引 phys2 -> /_aliases 原子移除 phys1 并挂载 phys2 -> 删除旧索引 phys1
            (sync_dir / 'hx_yingmi_bond_es_sync_20261209.txt').write_text(
                '新版债券三,新债3,220003,SH\n',
                encoding='utf-8',
            )
            (sync_dir / 'hx_yingmi_bond_es_sync_20261209.ok').write_text('', encoding='utf-8')
            s2 = run_file_sync(sync_dir, elastic, state_path, batch=10, full=True, require_ok_file=True)
            self.assertTrue(s2['alias_swapped'])
            phys2 = s2['physical_index']
            self.assertNotEqual(phys1, phys2)
            self.assertEqual(s2['removed_indices'], [phys1])
            self.assertEqual(sim.aliases['hx_master_alias'], {phys2})
            self.assertNotIn(phys1, sim.indices)
            self.assertEqual(set(sim.indices[phys2].keys()), {'bond-220003.SH'})

            # 验证重建中途异常时自动清理未切换的新临时物理索引，线上别名仍无损指向 phys2
            sim.fail_on_bulk_call = sim.bulk_call_count + 1
            with self.assertRaises(SyncError):
                elastic.full_rebuild_with_alias(
                    [{'op': 'index', 'entity_id': 'bond-fail', 'document': {'entity_id': 'bond-fail'}}],
                    batch=10,
                )
            sim.fail_on_bulk_call = None
            self.assertEqual(sim.aliases['hx_master_alias'], {phys2})
            self.assertEqual([k for k in sim.indices if k.startswith('hx_master_alias_')], [phys2])

            # 验证直接调用 full_rebuild_with_alias 成功切换至 phys3 并清理 phys2
            direct_swap = elastic.full_rebuild_with_alias(
                [{'op': 'index', 'entity_id': 'bond-direct', 'document': {'entity_id': 'bond-direct'}}],
                batch=10,
            )
            self.assertTrue(direct_swap['alias_swapped'])
            phys3 = direct_swap['physical_index']
            self.assertEqual(direct_swap['removed_indices'], [phys2])
            self.assertEqual(sim.aliases['hx_master_alias'], {phys3})
            self.assertNotIn(phys2, sim.indices)

            # 验证历史遗留具体物理索引平滑兼容（无别名冲突报错，且清理过期文档）
            with sim.lock:
                sim.indices['hx_legacy_concrete'] = {'bond-stale': {'entity_id': 'bond-stale'}}
            legacy_es = ElasticIndex(opener, es_url, 'hx_legacy_concrete', None, 10)
            legacy_state = Path(folder) / 'legacy_state.json'
            legacy_state.write_text(
                json.dumps({'mode': 'file', 'files': {'bond': {'entity_ids': ['bond-stale']}}}),
                encoding='utf-8',
            )
            s_leg = run_file_sync(sync_dir, legacy_es, legacy_state, batch=10, full=True, require_ok_file=True)
            self.assertNotIn('alias_swapped', s_leg)
            self.assertEqual(s_leg['deleted'], 1)
            self.assertEqual(set(sim.indices['hx_legacy_concrete'].keys()), {'bond-220003.SH'})

    def test_p1_3_delimiter_priority_excess_columns_zip_bomb_ok_enforce_and_daily_grace_window(self):
        """验证 TSV/竖线内嵌逗号优先切分、超列拒绝、Zip 炸弹三重限流、上传 .ok 校验与 15 分钟每日补跑窗口。"""
        # 1) 分隔符优先级：\t > | > , > ，
        self.assertEqual(
            _split_sync_line('BlackRock, Inc.\t贝莱德\tORG200099'),
            ['BlackRock, Inc.', '贝莱德', 'ORG200099'],
        )
        self.assertEqual(
            _split_sync_line('Vanguard Group, Inc.|先锋领航|ORG200100'),
            ['Vanguard Group, Inc.', '先锋领航', 'ORG200100'],
        )
        parsed_org = parse_es_sync_txt_content(
            'BlackRock, Inc.\t贝莱德\tORG200099\n'
            'Bad, Unquoted,贝莱德错误行,ORG200999\n',
            filename='hx_yingmi_org_es_sync_20261208.txt',
        )
        self.assertEqual(parsed_org['indexed_count'], 1)
        self.assertEqual(parsed_org['documents'][0]['name'], 'BlackRock, Inc.')
        self.assertEqual(parsed_org['documents'][0]['code'], 'ORG200099')
        self.assertEqual(parsed_org['rejected_count'], 1)
        self.assertEqual(parsed_org['rejected_rows'][0]['reason'], 'ORG_COLUMNS_EXCEED_LIMIT')

        parsed_bond = parse_es_sync_txt_content(
            '正常债券,正常简称,110066,IB\n'
            '超列债券,超列简称,110067,IB,EXTRA_COL\n',
            filename='hx_yingmi_bond_es_sync_20261208.txt',
        )
        self.assertEqual(parsed_bond['indexed_count'], 1)
        self.assertEqual(parsed_bond['rejected_count'], 1)
        self.assertEqual(parsed_bond['rejected_rows'][0]['reason'], 'BOND_COLUMNS_EXCEED_LIMIT')

        # 2) Zip 炸弹防护：条目数 > 64、单文件解压超限、累计解压超限均抛 SYNC_ZIP_SIZE_LIMIT_EXCEEDED
        z_many = io.BytesIO()
        with zipfile.ZipFile(z_many, 'w', zipfile.ZIP_DEFLATED) as zf:
            for idx in range(65):
                zf.writestr(f'f_{idx}.ok', b'')
        with self.assertRaises(ValueError) as e_entries:
            expand_uploaded_sync_items([{'filename': 'bomb_entries.zip', 'content': z_many.getvalue()}])
        self.assertEqual(str(e_entries.exception), 'SYNC_ZIP_SIZE_LIMIT_EXCEEDED')

        z_large = io.BytesIO()
        with zipfile.ZipFile(z_large, 'w', zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('hx_yingmi_org_es_sync_20261208.txt', b'A' * 8192)
            zf.writestr('hx_yingmi_plan_es_sync_20261208.txt', b'B' * 8192)
        with patch('huaxia.es_sync_fuzzy.MAX_SYNC_ZIP_SINGLE_BYTES', 4096):
            with self.assertRaises(ValueError) as e_single:
                expand_uploaded_sync_items([{'filename': 'bomb_single.zip', 'content': z_large.getvalue()}])
            self.assertEqual(str(e_single.exception), 'SYNC_ZIP_SIZE_LIMIT_EXCEEDED')

        with patch('huaxia.es_sync_fuzzy.MAX_SYNC_ZIP_SINGLE_BYTES', 10000), patch(
            'huaxia.es_sync_fuzzy.MAX_SYNC_ZIP_TOTAL_BYTES', 12000
        ):
            with self.assertRaises(ValueError) as e_total:
                expand_uploaded_sync_items([{'filename': 'bomb_total.zip', 'content': z_large.getvalue()}])
            self.assertEqual(str(e_total.exception), 'SYNC_ZIP_SIZE_LIMIT_EXCEEDED')

        # 3) sync_files_payload enforce_ok_file=True 缺少 .ok 抛 SYNC_OK_FILE_MISSING
        srv = EsFuzzyService()
        with self.assertRaises(ValueError) as e_ok_missing:
            srv.sync_files_payload(
                [{'filename': 'hx_yingmi_org_es_sync_20261208.txt', 'content': '中信证券股份有限公司,中信证券,ORG100002\n'}],
                enforce_ok_file=True,
            )
        self.assertIn('SYNC_OK_FILE_MISSING:', str(e_ok_missing.exception))

        # 4) 每日定点 15 分钟宽限补跑窗口 [HH:MM, HH:MM + 15min)
        with tempfile.TemporaryDirectory() as sdir_str:
            sdir = Path(sdir_str)
            (sdir / 'hx_yingmi_org_es_sync_20261208.txt').write_text('中信证券股份有限公司,中信证券,ORG100002\n', encoding='utf-8')
            (sdir / 'hx_yingmi_org_es_sync_20261208.ok').write_text('', encoding='utf-8')
            sched_srv = EsFuzzyService(sync_dir=sdir, sync_schedule='06:30,18:00', require_ok_file=True, auto_start_scheduler=False)
            # 清空构造时初始加载的数据，专门验证 06:30 定点迟到补跑
            sched_srv._docs['institution'].clear()
            sched_srv._last_dir_fingerprint.clear()

            # 06:29 尚未到点 -> 不触发
            self.assertFalse(sched_srv._poll_daily_schedule_once(datetime(2026, 12, 8, 6, 29, 50)))
            self.assertEqual(sched_srv.counts_by_type()['institution'], 0)

            # 06:39（因短时阻塞跨过 06:30 整分，仍在 15 分钟补跑窗口内）-> 立即触发补跑
            self.assertTrue(sched_srv._poll_daily_schedule_once(datetime(2026, 12, 8, 6, 39, 20)))
            self.assertEqual(sched_srv.counts_by_type()['institution'], 1)

            # 同一窗口内 06:43 再次轮询 -> 已记录当日 (2026, 12, 8, 6, 30) 槽位，绝不重复触发
            self.assertFalse(sched_srv._poll_daily_schedule_once(datetime(2026, 12, 8, 6, 43, 0)))

            # 超出 15 分钟窗口（06:45:01）的新实例 -> 不误触发
            late_srv = EsFuzzyService(sync_dir=sdir, sync_schedule='06:30', require_ok_file=True, auto_start_scheduler=False)
            self.assertFalse(late_srv._poll_daily_schedule_once(datetime(2026, 12, 8, 6, 45, 1)))

    # =========================================================================
    # 5. P1-4: lookup_best_entity 复核状态标记与 resolve_corpus_entities 引擎零篡改
    # =========================================================================
    def test_p1_4_lookup_match_status_and_zero_inplace_mutation_on_engine_out(self):
        """验证 lookup_best_entity 的 matched/ambiguous/review_required 状态，且 resolve_corpus_entities 绝不原地修改 engine_out。"""
        srv = EsFuzzyService(sync_dir=ROOT / 'datasets' / 'es_sync_samples')
        # 注入一对同简称不同代码的债券以验证同最高分多精确命中标记为 ambiguous
        srv.sync_files_payload(
            [
                {
                    'filename': 'hx_yingmi_bond_es_sync_20261209.txt',
                    'content': (
                        '2025年重名测试债券甲,25重名测试债,880001,IB\n'
                        '2025年重名测试债券乙,25重名测试债,880002,SH\n'
                    ),
                }
            ],
            replace_type=False,
        )

        # 1) 唯一精确命中 -> matched, review_required=False
        exact_hit = srv.lookup_best_entity('汇盈2号', ('product', 'plan', 'institution'))
        self.assertIsNotNone(exact_hit)
        self.assertEqual(exact_hit['match_status'], 'matched')
        self.assertFalse(exact_hit['review_required'])

        # 2) 多条同分精确命中 -> ambiguous, review_required=True
        ambig_hit = srv.lookup_best_entity('25重名测试债', ('bond',))
        self.assertIsNotNone(ambig_hit)
        self.assertEqual(ambig_hit['match_stage'], 'exact')
        self.assertEqual(ambig_hit['match_status'], 'ambiguous')
        self.assertTrue(ambig_hit['review_required'])

        # 3) contains 命中（纯数字代码 1105001 -> 1105001.IB）与 fuzzy 命中（中讯证券 -> 中信证券）-> review_required=True
        contains_hit = srv.lookup_best_entity('1105001', ('bond',))
        self.assertIsNotNone(contains_hit)
        self.assertEqual(contains_hit['match_stage'], 'contains')
        self.assertEqual(contains_hit['match_status'], 'review_required')
        self.assertTrue(contains_hit['review_required'])
        self.assertEqual(contains_hit['code'], '1105001.IB')

        fuzzy_hit = srv.lookup_best_entity('中讯证券', ('institution',))
        self.assertIsNotNone(fuzzy_hit)
        self.assertEqual(fuzzy_hit['match_stage'], 'fuzzy')
        self.assertEqual(fuzzy_hit['match_status'], 'review_required')
        self.assertTrue(fuzzy_hit['review_required'])
        self.assertEqual(fuzzy_hit['short_name'], '中信证券')

        # 4) 验证资金场景 resolve_corpus_entities 对 engine_out / state 100% 零原地篡改，且 UI 视图正常展示
        money_msg = {
            'message_id': 'mm-clean-1',
            'conversation_id': 'sess-mm-1',
            'message_direction': 'sent',
            'raw_text': '汇盈2号借7D 5000万 1.52%，押1105001',
        }
        money_engine_out = {
            'processing_status': 'ok',
            'message_intents': ['OPEN', 'COLLATERAL'],
            'current_results': [
                {
                    'inquiry_id': 'i-001',
                    'status': 'confirmed',
                    'version': 1,
                    'fields': {
                        'our_account_raw': '汇盈2号',
                        'counterparty_account_raw': '海岳信托锦程8号',
                        'funding_direction': '借',
                        'tenor': '7D',
                        'amount_wan': 5000.0,
                        'rate_pct': 1.52,
                    },
                }
            ],
            'collateral_results': [
                {
                    'kind': 'BOND_LIST',
                    'bond_items': [
                        {'bond_code': '1105001', 'market': '', 'bond_name_raw': '', 'eligibility': '可押'},
                    ],
                }
            ],
            'state': {
                'inquiries': [],
                'collateral_snapshot': [{'bond_code': '1105001', 'market': '', 'bond_name_raw': ''}],
            },
        }
        money_before = copy.deepcopy(money_engine_out)
        es_mm = srv.resolve_corpus_entities('money_market', money_msg, money_engine_out)
        self.assertEqual(money_engine_out, money_before, '严禁原地修改资金 engine_out 中任何嵌套字典')
        self.assertNotIn('es_entity', money_engine_out['collateral_results'][0]['bond_items'][0])

        mm_ui = build_money_ui_view(money_msg, money_engine_out, 5.0, es_entities=es_mm)
        self.assertEqual(money_engine_out, money_before)
        ui_bond = mm_ui['money_collaterals'][0]['bond_items'][0]
        self.assertEqual(ui_bond['es_entity']['code'], '1105001.IB')
        self.assertEqual(ui_bond['market'], 'IB')
        self.assertEqual(ui_bond['bond_name_raw'], '11工行01')

        # 5) 验证现券场景 resolve_corpus_entities 对 quote_results 等 100% 零原地篡改，且 UI 视图正常展示
        spot_msg = {
            'message_id': 'sp-clean-1',
            'conversation_id': 'sess-sp-1',
            'message_direction': 'received',
            'raw_text': '242580011.IB 25工行永续债01BC --/2.60 --/2000',
        }
        spot_engine_out = {
            'processing_status': 'ok',
            'message_intents': ['NEW_QUOTE'],
            'current_results': [],
            'final_results': [],
            'deal_results': [],
            'quote_results': [
                {
                    'quote_id': 'sq-001',
                    'fields': {
                        'bond_code': '242580011',
                        'market': 'IB',
                        'bond_name': '25工行永续债01BC',
                        'quote_side': 'ofr',
                        'ofr_yield_pct': 2.60,
                        'ofr_volume_wan': 2000.0,
                    },
                }
            ],
            'state': {'quotes_seen': 1},
        }
        spot_before = copy.deepcopy(spot_engine_out)
        es_sp = srv.resolve_corpus_entities('spot_bond', spot_msg, spot_engine_out)
        self.assertEqual(spot_engine_out, spot_before, '严禁原地修改现券 engine_out 中 quote_results 字典')
        self.assertNotIn('es_entity', spot_engine_out['quote_results'][0])

        sp_ui = build_spot_ui_view(spot_msg, spot_engine_out, 4.0, es_entities=es_sp)
        self.assertEqual(spot_engine_out, spot_before)
        self.assertEqual(sp_ui['batch_quotes'][0]['es_entity']['code'], '242580011.IB')
        self.assertEqual(sp_ui['batch_quotes'][0]['es_entity']['match_status'], 'matched')
        self.assertFalse(sp_ui['batch_quotes'][0]['es_entity']['review_required'])


if __name__ == '__main__':
    unittest.main()
