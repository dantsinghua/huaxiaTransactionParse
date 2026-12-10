#!/usr/bin/env python3
"""华夏理财（现券 + 资金）独立纯后端消息接收、会话级实时 Dify/DSL 解析与现券三路下游推送服务 (msg_receiver)。

核心职责（行内纯后端生产版）：
1. 接收现券（spot_bond）与资金（money_market）实时对话消息与同会话批量顺序消息流。
2. 严格执行「跨会话并行（a1-b1 ∥ a1-b2 ∥ a1-b3）、同一会话内逐消息严格串行（m1 -> m2 -> m3）」并发控制。
3. 支持按场景灵活独立配置 Dify 工作流（通过 `.env` 或 `/v1/workflows/config`）：
   - `dify`：实时请求行内已发布的 Dify 1.18 工作流 HTTP API（`/v1/workflows/run`），现券与资金可配置不同 Dify 实例与不同 API Key；
   - `dsl`（或 `auto` 未配置对应 Dify API Key 时）：纯标准库实时加载并编译执行 Dify 1.18 YAML DSL 文件
     （默认现券 `dify/huaxia-spot-bond-context.yml`、资金 `dify/huaxia-context.yml`）中的 Python3 工作流节点，零预置 Mock 数据。
4. 【仅现券场景 (spot_bond)】解析结果实时分流推送至对方 3 个独立下游接口（资金场景不触发此三路接口）：
   - ① 询价接口（`DOWNSTREAM_INQUIRY_URL`）：实时推送现券对话阶段新建询价、模糊询盘、对峙报价、改价改量与拍板意向；
   - ② 成交接口（`DOWNSTREAM_DEAL_URL`）：识别 `done` 与正式成交回执单，推送含「剩余期限、是否行权、我方交易方向、对手方、清算时间」五要素的成交报文；
   - ③ 批量报价接口（`DOWNSTREAM_BATCH_QUOTE_URL`）：识别单条或批量格式化私域行情（1~50+ 条），批量推送结构化双边盘口清单。
"""
from __future__ import annotations

import argparse
import base64
from collections import Counter, OrderedDict, deque
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import http.server
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import signal
import socketserver
import ssl
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from huaxia.bond_parser import BondPipeline, format_epoch_ms
from huaxia.bond_parser.extractors import parse_message_datetime
from huaxia.context_client import DifyContextClient
from huaxia.context_engine import _instant, _scope_date
from huaxia.corpus_io import (
    build_preset_catalog,
    build_presets,
    build_template_csv_bytes,
    build_template_xlsx_bytes,
    decode_uploaded_messages,
    parse_four_column_text,
    read_es_sample_bytes,
)
from huaxia.es_sync_fuzzy import (
    EsFuzzyService,
    NoRedirectHandler,
    _url_origin_tuple,
    validate_es_sync_dir,
    validate_outbound_http_url,
)
from huaxia.integrations import (
    BackgroundIntegrationCoordinator,
    SourceAuthRegistry,
    sign_webhook_payload,
    verify_webhook_signature,
)
from huaxia.master_db_source import MasterDataDbSource
from huaxia.mq_publisher import MqQueuePublisher
from huaxia.persistence import (
    BatchIdConflictError,
    MessageIdConflictError,
    StorageConflictError,
    UnifiedRelationalStore,
    build_relational_store_from_env,
    epoch_ms_now,
)
from huaxia.repo_parser import RepoPipeline, build_repo_raw_message_mq_item
from huaxia.session_dispatcher import SessionParallelDispatcher, build_session_pair_id
from huaxia.spot_bond_context import SPOT_INTENT_LABELS_CN
from huaxia.ws_hub import MqWebSocketStreamHub

CST_TZ = timezone(timedelta(hours=8))

_FORBIDDEN_DSL_PREFIXES: tuple[str, ...] = ('/etc', '/proc', '/sys', '/dev', '/boot', '/root', '/var/spool')
_INITIAL_ENV_DSL_DIRS: set[Path] = set()


def _is_forbidden_sensitive_path(candidate: Path, resolved: Path, *, raw_is_abs: bool) -> bool:
    if '.ssh' in candidate.parts or '.ssh' in resolved.parts:
        return True
    for pref in _FORBIDDEN_DSL_PREFIXES:
        fp = Path(pref)
        for target_p in ((candidate, resolved) if raw_is_abs else (resolved,)):
            if target_p == fp or fp in target_p.parents:
                return True
        fp_res = fp.resolve()
        if resolved == fp_res or fp_res in resolved.parents:
            return True
    return False


def _allowed_dsl_root_dirs(extra_dirs: set[Path] | None = None) -> list[Path]:
    roots: list[Path] = [
        ROOT.resolve(),
        Path(tempfile.gettempdir()).resolve(),
        Path('/tmp').resolve(),
    ]
    raw_env_dirs = os.environ.get('DIFY_ALLOWED_DSL_DIRS') or ''
    for part in re.split(r'[,:]' if os.pathsep == ':' else r'[;,]', raw_env_dirs):
        s = part.strip()
        if s and not any(ch in s for ch in ('\x00', '\r', '\n')):
            p = Path(s)
            res = (p if p.is_absolute() else (ROOT / p)).resolve()
            if not _is_forbidden_sensitive_path(p, res, raw_is_abs=p.is_absolute()):
                roots.append(res)
    for d in _INITIAL_ENV_DSL_DIRS:
        roots.append(d)
    if extra_dirs:
        for d in extra_dirs:
            roots.append(d)
    return roots


def validate_dsl_path(raw_path: str | Path, *, extra_allowed_dirs: set[Path] | None = None) -> Path:
    """校验 Dify Workflow YAML DSL 路径边界：禁止控制字符、敏感目录、.. 越界及非 .yml/.yaml 文件。"""
    s_raw = str(raw_path)
    if not s_raw.strip() or any(ch in s_raw for ch in ('\x00', '\r', '\n')):
        raise ValueError('DIFY_DSL_PATH_FORBIDDEN')
    p = Path(s_raw.strip())
    candidate = p if p.is_absolute() else (ROOT / p)
    resolved = candidate.resolve()
    if _is_forbidden_sensitive_path(p, resolved, raw_is_abs=p.is_absolute()):
        raise ValueError('DIFY_DSL_PATH_FORBIDDEN')
    root_resolved = ROOT.resolve()
    if not p.is_absolute():
        if not (resolved == root_resolved or root_resolved in resolved.parents):
            raise ValueError('DIFY_DSL_PATH_FORBIDDEN')
    else:
        allowed_roots = _allowed_dsl_root_dirs(extra_allowed_dirs)
        if not any(resolved == ar or ar in resolved.parents for ar in allowed_roots):
            raise ValueError('DIFY_DSL_PATH_FORBIDDEN')
    if p.suffix.lower() not in ('.yml', '.yaml') or resolved.suffix.lower() not in ('.yml', '.yaml'):
        raise ValueError('DIFY_DSL_PATH_FORBIDDEN')
    if not resolved.exists():
        raise FileNotFoundError(f'DIFY_DSL_NOT_FOUND:{resolved}')
    try:
        st = resolved.stat()
    except OSError as exc:
        raise FileNotFoundError(f'DIFY_DSL_NOT_FOUND:{resolved}') from exc
    if not resolved.is_file() or not stat.S_ISREG(st.st_mode):
        raise ValueError('DIFY_DSL_PATH_FORBIDDEN')
    return resolved


class LiveDify118Client(DifyContextClient):
    """纯标准库线程安全 Dify 1.18 Workflow HTTP 客户端（零第三方依赖）。"""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        workflow_name: str | None = None,
        timeout: int = 120,
        ca_file: str | None = None,
    ) -> None:
        self.base_url = validate_outbound_http_url(base_url, allow_empty=False).rstrip('/')
        self.key = api_key.strip()
        if not self.key:
            raise ValueError('DIFY_API_KEY_EMPTY')
        self.workflow_name = (workflow_name or '').strip() or None
        self.timeout = int(timeout)
        self.ca_file = (ca_file or '').strip() or None
        self._local = threading.local()

    def _opener(self):
        op = getattr(self._local, 'opener', None)
        if op is None:
            ctx = ssl.create_default_context(cafile=self.ca_file)
            op = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                NoRedirectHandler(),
                urllib.request.HTTPSHandler(context=ctx),
            )
            self._local.opener = op
        return op

    def _request(self, route: str, data: bytes | None, content_type: str = 'application/json') -> dict:
        headers = {'Authorization': 'Bearer ' + self.key, 'Accept': 'application/json'}
        if data is not None:
            headers['Content-Type'] = content_type
        req = urllib.request.Request(
            self.base_url + route,
            data=data,
            headers=headers,
            method='POST' if data is not None else 'GET',
        )
        with self._opener().open(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode('utf-8'))

    def probe_info(self) -> dict:
        info = self._request('/info', None)
        actual_name = info.get('name') or ''
        name_matched = True if not self.workflow_name else (actual_name == self.workflow_name)
        return {
            'ok': True,
            'base_url': self.base_url,
            'expected_workflow_name': self.workflow_name,
            'actual_workflow_name': actual_name,
            'name_matched': name_matched,
            'info': info,
        }


def _decode_yaml_double_quoted(raw: str) -> str:
    """纯标准库解码 YAML 双引号多行标量（支持行尾反斜杠续行、转义序列与流式换行折叠）。"""
    out: list[str] = []
    i = 0
    n = len(raw)
    esc_map = {
        'n': '\n',
        'r': '\r',
        't': '\t',
        '0': '\0',
        'a': '\a',
        'b': '\b',
        'f': '\f',
        'v': '\v',
        'e': '\x1b',
        '"': '"',
        '\\': '\\',
        '/': '/',
        ' ': ' ',
        '_': '\xa0',
        'N': '\x85',
        'L': '\u2028',
        'P': '\u2029',
    }
    while i < n:
        ch = raw[i]
        if ch == '\\':
            if i + 1 < n and raw[i + 1] == '\n':
                i += 2
                while i < n and raw[i] in (' ', '\t'):
                    i += 1
                continue
            if i + 1 < n and raw[i + 1] == '\r':
                i += 3 if (i + 2 < n and raw[i + 2] == '\n') else 2
                while i < n and raw[i] in (' ', '\t'):
                    i += 1
                continue
            if i + 1 < n:
                nxt = raw[i + 1]
                if nxt in esc_map:
                    out.append(esc_map[nxt])
                    i += 2
                    continue
                if nxt == 'x' and i + 4 <= n:
                    out.append(chr(int(raw[i + 2 : i + 4], 16)))
                    i += 4
                    continue
                if nxt == 'u' and i + 6 <= n:
                    out.append(chr(int(raw[i + 2 : i + 6], 16)))
                    i += 6
                    continue
                if nxt == 'U' and i + 10 <= n:
                    out.append(chr(int(raw[i + 2 : i + 10], 16)))
                    i += 10
                    continue
            out.append(ch)
            i += 1
        elif ch in (' ', '\t', '\r', '\n'):
            j = i
            while j < n and raw[j] in (' ', '\t'):
                j += 1
            if j < n and raw[j] in ('\r', '\n'):
                nl_count = 0
                i = j
                while i < n and raw[i] in ('\r', '\n', ' ', '\t'):
                    if raw[i] == '\n':
                        nl_count += 1
                    elif raw[i] == '\r' and (i + 1 >= n or raw[i + 1] != '\n'):
                        nl_count += 1
                    i += 1
                out.append(' ' if nl_count == 1 else '\n' * (nl_count - 1))
            else:
                out.append(raw[i:j])
                i = j
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def _decode_yaml_single_quoted(raw: str) -> str:
    """纯标准库解码 YAML 单引号多行标量（支持续行缩进剥离、单换行折叠为空格、空行转换行及 '' -> ' 转义）。"""
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "'" and i + 1 < n and raw[i + 1] == "'":
            out.append("'")
            i += 2
        elif ch in (' ', '\t', '\r', '\n'):
            j = i
            while j < n and raw[j] in (' ', '\t'):
                j += 1
            if j < n and raw[j] in ('\r', '\n'):
                nl_count = 0
                i = j
                while i < n and raw[i] in ('\r', '\n', ' ', '\t'):
                    if raw[i] == '\n':
                        nl_count += 1
                    elif raw[i] == '\r' and (i + 1 >= n or raw[i + 1] != '\n'):
                        nl_count += 1
                    i += 1
                out.append(' ' if nl_count == 1 else '\n' * (nl_count - 1))
            else:
                out.append(raw[i:j])
                i = j
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def _fold_yaml_block_lines(block_lines: list[str]) -> str:
    """按 YAML 1.2 Section 8.1.3 折叠 '>' 块标量行（保留额外缩进行的换行，折叠普通相邻行单换行为空格）。"""
    if not block_lines:
        return ''
    out_parts: list[str] = []
    idx = 0
    total = len(block_lines)
    while idx < total and block_lines[idx] == '':
        out_parts.append('\n')
        idx += 1
    if idx >= total:
        return ''.join(out_parts)

    prev = block_lines[idx]
    out_parts.append(prev)
    idx += 1
    while idx < total:
        empty_cnt = 0
        while idx < total and block_lines[idx] == '':
            empty_cnt += 1
            idx += 1
        if idx >= total:
            break
        curr = block_lines[idx]
        prev_more = bool(prev) and prev[0] in (' ', '\t')
        curr_more = bool(curr) and curr[0] in (' ', '\t')
        if not prev_more and not curr_more:
            out_parts.append(' ' if empty_cnt == 0 else '\n' * empty_cnt)
        else:
            out_parts.append('\n' * (empty_cnt + 1))
        out_parts.append(curr)
        prev = curr
        idx += 1
    return ''.join(out_parts)


def parse_dify_dsl_code_nodes_stdlib(yaml_text: str) -> dict:
    """纯标准库（零 PyYAML 依赖）解析 Dify 1.18 YAML DSL 中的全部 Python3 Code 节点源码。

    兼容手写顺序（`- id: pre` 在前）与 Dify 1.18 Web 控制台重导出顺序（PyYAML `sort_keys=True` 导致 `- data:` 在前、`id: pre` 在后），
    严格仅在 `workflow:` -> `graph:` -> `nodes:` 的顶层节点块内提取 `data.type == 'code'` 的节点，绝不误匹配 `prompt_template` 内嵌 `- id:`。
    """
    ver_m = re.search(r'^version:\s*[\'"]?([^\'"\r\n#]+)[\'"]?', yaml_text, re.M)
    lines = yaml_text.splitlines(keepends=True)
    total = len(lines)

    def _line_indent_and_stripped(ln: str) -> tuple[int, str]:
        raw_no_nl = ln.rstrip('\r\n')
        stripped = raw_no_nl.lstrip(' ')
        if not stripped or stripped.startswith('#'):
            return -1, ''
        return len(raw_no_nl) - len(stripped), stripped

    def _find_closing_dquote(s: str) -> int:
        j = 0
        while j < len(s):
            if s[j] == '\\':
                j += 2
                continue
            if s[j] == '"':
                return j
            j += 1
        return -1

    def _find_closing_squote(s: str) -> int:
        j = 0
        while j < len(s):
            if s[j] == "'":
                if j + 1 < len(s) and s[j + 1] == "'":
                    j += 2
                    continue
                return j
            j += 1
        return -1

    def _parse_scalar(start_idx: int, key_indent: int, rest_raw: str) -> tuple[str, int]:
        rest = rest_raw.strip()
        ln = lines[start_idx]
        m_blk = re.match(r'^([|>])([+-]|\d+[+-]?|[+-]\d+)?(?:\s+#.*)?$', rest)
        if m_blk:
            style = m_blk.group(1)
            indic = m_blk.group(2) or ''
            chomp = '-' if '-' in indic else ('+' if '+' in indic else 'clip')
            m_dig = re.search(r'\d+', indic)
            explicit_ind = int(m_dig.group(0)) if m_dig else None
            raw_entries: list[tuple[int, str]] = []
            block_indent: int | None = (key_indent + explicit_ind) if explicit_ind is not None else None
            idx = start_idx + 1
            while idx < total:
                bl = lines[idx].rstrip('\r\n')
                stripped = bl.lstrip(' ')
                ind = len(bl) - len(stripped)
                if stripped == '':
                    raw_entries.append((ind, bl))
                    idx += 1
                    continue
                if ind <= key_indent:
                    break
                if block_indent is None:
                    block_indent = ind
                if ind < block_indent:
                    break
                raw_entries.append((ind, bl))
                idx += 1
            eff_indent = block_indent if block_indent is not None else (key_indent + 2)
            block_lines = [txt[eff_indent:] if len(txt) >= eff_indent else '' for _, txt in raw_entries]
            trailing_empties = 0
            while block_lines and block_lines[-1] == '':
                block_lines.pop()
                trailing_empties += 1
            if not block_lines:
                return ('\n' * trailing_empties if chomp == '+' else ''), idx
            core = '\n'.join(block_lines) if style == '|' else _fold_yaml_block_lines(block_lines)
            if chomp == '-':
                return core, idx
            if chomp == '+':
                return core + ('\n' * (1 + trailing_empties)), idx
            return core + '\n', idx

        if rest.startswith('"'):
            q_open = ln.find('"', key_indent)
            first_chunk = ln[q_open + 1 :]
            qpos = _find_closing_dquote(first_chunk)
            if qpos >= 0:
                return _decode_yaml_double_quoted(first_chunk[:qpos]), start_idx + 1
            buf = [first_chunk]
            idx = start_idx + 1
            while idx < total:
                part = lines[idx]
                qpos = _find_closing_dquote(part)
                if qpos >= 0:
                    buf.append(part[:qpos])
                    idx += 1
                    break
                buf.append(part)
                idx += 1
            return _decode_yaml_double_quoted(''.join(buf)), idx

        if rest.startswith("'"):
            q_open = ln.find("'", key_indent)
            first_chunk = ln[q_open + 1 :]
            qpos = _find_closing_squote(first_chunk)
            if qpos >= 0:
                return _decode_yaml_single_quoted(first_chunk[:qpos]), start_idx + 1
            buf = [first_chunk]
            idx = start_idx + 1
            while idx < total:
                part = lines[idx]
                qpos = _find_closing_squote(part)
                if qpos >= 0:
                    buf.append(part[:qpos])
                    idx += 1
                    break
                buf.append(part)
                idx += 1
            return _decode_yaml_single_quoted(''.join(buf)), idx

        m_cmt = re.search(r'\s+#', rest_raw)
        plain = (rest_raw[: m_cmt.start()] if m_cmt else rest_raw).strip()
        return plain, start_idx + 1

    # 1. 提取 app.name（优先从顶层 app: 块提取）
    app_name = ''
    idx = 0
    while idx < total:
        ind, st = _line_indent_and_stripped(lines[idx])
        if ind == 0 and re.match(r'^app:\s*(?:#.*)?$', st):
            idx += 1
            while idx < total:
                sub_ind, sub_st = _line_indent_and_stripped(lines[idx])
                if sub_ind == -1:
                    idx += 1
                    continue
                if sub_ind == 0:
                    break
                m_nm = re.match(r'^name:\s*(.+)$', sub_st)
                if m_nm:
                    app_name, idx = _parse_scalar(idx, sub_ind, m_nm.group(1))
                    break
                idx += 1
            break
        idx += 1
    if not app_name:
        name_m = re.search(r'^\s*name:\s*[\'"]?([^\'"\r\n]+)[\'"]?', yaml_text, re.M)
        if name_m:
            app_name = name_m.group(1).strip()

    # 2. 定位顶层 workflow: -> graph: -> nodes:
    nodes: dict[str, str] = {}
    valid_workflow_dsl = False
    i = 0
    while i < total:
        ind, st = _line_indent_and_stripped(lines[i])
        if ind == 0 and re.match(r'^workflow:\s*(?:#.*)?$', st):
            wf_indent = ind
            i += 1
            graph_indent: int | None = None
            while i < total:
                g_ind, g_st = _line_indent_and_stripped(lines[i])
                if g_ind == -1:
                    i += 1
                    continue
                if g_ind <= wf_indent:
                    break
                if graph_indent is None:
                    graph_indent = g_ind
                if g_ind == graph_indent and re.match(r'^graph:\s*(?:#.*)?$', g_st):
                    i += 1
                    nodes_indent: int | None = None
                    while i < total:
                        n_ind, n_st = _line_indent_and_stripped(lines[i])
                        if n_ind == -1:
                            i += 1
                            continue
                        if n_ind <= graph_indent:
                            break
                        if nodes_indent is None and not n_st.startswith('-'):
                            nodes_indent = n_ind
                        if nodes_indent is not None and n_ind == nodes_indent and re.match(r'^nodes:\s*(\[\s*\])?\s*(?:#.*)?$', n_st):
                            valid_workflow_dsl = True
                            m_inline_empty = re.match(r'^nodes:\s*(\[\s*\])', n_st)
                            i += 1
                            if m_inline_empty:
                                break
                            # 定位 nodes 列表的首个顶层 "- " 节点项缩进
                            while i < total and _line_indent_and_stripped(lines[i])[0] == -1:
                                i += 1
                            if i >= total:
                                break
                            first_ind, first_st = _line_indent_and_stripped(lines[i])
                            if first_ind < nodes_indent or (first_ind == nodes_indent and not (first_st == '-' or first_st.startswith('- '))):
                                break
                            node_item_indent = first_ind

                            # 逐个顶层节点块无序提取 id / data.type / data.code
                            while i < total:
                                while i < total and _line_indent_and_stripped(lines[i])[0] == -1:
                                    i += 1
                                if i >= total:
                                    break
                                cur_ind, cur_st = _line_indent_and_stripped(lines[i])
                                if cur_ind < node_item_indent or (cur_ind == node_item_indent and not (cur_st == '-' or cur_st.startswith('- '))):
                                    break

                                node_id: str | None = None
                                data_type: str | None = None
                                code_src: str | None = None
                                raw_item_ln = lines[i].rstrip('\r\n')
                                m_item = re.match(r'^(\s*-\s+)(.*)$', raw_item_ln)
                                node_key_indent: int | None = None
                                pending_first_kv: str | None = None
                                if m_item and m_item.group(2).strip() and not m_item.group(2).strip().startswith('#'):
                                    node_key_indent = len(m_item.group(1))
                                    pending_first_kv = m_item.group(2).strip()
                                else:
                                    i += 1

                                while i < total:
                                    if pending_first_kv is not None:
                                        k_ind = node_key_indent if node_key_indent is not None else (node_item_indent + 2)
                                        k_st = pending_first_kv
                                        pending_first_kv = None
                                    else:
                                        k_ind, k_st = _line_indent_and_stripped(lines[i])
                                        if k_ind == -1:
                                            i += 1
                                            continue
                                        if k_ind < (node_key_indent if node_key_indent is not None else (node_item_indent + 1)):
                                            break
                                        if k_ind == node_item_indent and (k_st == '-' or k_st.startswith('- ')):
                                            break
                                        if node_key_indent is None:
                                            node_key_indent = k_ind

                                    if k_ind == node_key_indent:
                                        m_nid = re.match(r'^id:\s*(.+)$', k_st)
                                        if m_nid:
                                            val, i = _parse_scalar(i, k_ind, m_nid.group(1))
                                            node_id = val.strip()
                                            continue
                                        if re.match(r'^data:\s*(?:#.*)?$', k_st):
                                            i += 1
                                            data_key_indent: int | None = None
                                            while i < total:
                                                d_ind, d_st = _line_indent_and_stripped(lines[i])
                                                if d_ind == -1:
                                                    i += 1
                                                    continue
                                                if d_ind <= node_key_indent:
                                                    break
                                                if data_key_indent is None and not d_st.startswith('-'):
                                                    data_key_indent = d_ind
                                                if data_key_indent is not None and d_ind == data_key_indent:
                                                    m_dk = re.match(r'^([A-Za-z0-9_-]+):\s*(.*)$', d_st)
                                                    if m_dk:
                                                        d_key, d_rest = m_dk.group(1), m_dk.group(2)
                                                        if d_key == 'type' and d_rest and not d_rest.startswith('#'):
                                                            val, i = _parse_scalar(i, d_ind, d_rest)
                                                            data_type = val.strip()
                                                            continue
                                                        if d_key == 'code' and d_rest and not d_rest.startswith('#'):
                                                            code_src, i = _parse_scalar(i, d_ind, d_rest)
                                                            continue
                                                        if d_rest and not d_rest.startswith('#') and d_rest[0] in ('|', '>', '"', "'"):
                                                            _, i = _parse_scalar(i, d_ind, d_rest)
                                                            continue
                                                i += 1
                                            continue
                                        m_other = re.match(r'^[A-Za-z0-9_-]+:\s*(.+)$', k_st)
                                        if m_other and not m_other.group(1).startswith('#') and m_other.group(1)[0] in ('|', '>', '"', "'"):
                                            _, i = _parse_scalar(i, k_ind, m_other.group(1))
                                            continue
                                    i += 1

                                if node_id and data_type == 'code' and code_src is not None:
                                    nodes[node_id] = code_src
                            break
                        i += 1
                    break
                i += 1
            break
        i += 1

    return {
        'version': ver_m.group(1).strip() if ver_m else '',
        'app_name': app_name,
        'valid_workflow_dsl': valid_workflow_dsl,
        'code_nodes': nodes,
    }


def _build_grounded_money_dsl_events(message: dict, state: dict, *, collateral_mode: bool = False) -> dict:
    """在本地直接编译执行 Dify 资金 DSL 时，为非 fast-path 自然语言语句构建严格符合证据溯源契约的事件输入。"""
    from huaxia import context_engine as ce
    from huaxia.collateral_rules import parse_collateral

    mid = message['message_id']
    raw = (message.get('raw_text') or '').strip()
    inquiries = state.get('inquiries') or []
    active = [i for i in inquiries if i.get('status') != 'cancelled']

    col_parsed = parse_collateral(raw)
    col_items = copy.deepcopy(col_parsed['items']) if col_parsed and col_parsed.get('items') else []
    has_col_keyword = bool(re.search(r'验券|对券|兑券|看(?:一?下)?券|券清单', raw))

    def _resolve_target(hint_text: str) -> dict | None:
        m_ord = re.search(r'第([0-9]+|[一二三四五六七八九十]+)笔', hint_text)
        if m_ord:
            words = ['一', '二', '三', '四', '五', '六', '七', '八', '九', '十']
            tok = m_ord.group(1)
            num = int(tok) if tok.isascii() and tok.isdigit() else (words.index(tok) + 1 if tok in words else 0)
            if 1 <= num <= len(inquiries) and inquiries[num - 1].get('status') != 'cancelled':
                return inquiries[num - 1]
        acct_hits = [
            i
            for i in active
            if (i['fields'].get('our_account_raw') and i['fields']['our_account_raw'] in hint_text)
            or (i['fields'].get('counterparty_account_raw') and i['fields']['counterparty_account_raw'] in hint_text)
        ]
        if len(acct_hits) == 1:
            return acct_hits[0]
        t_toks = re.findall(r'隔夜|O/N|[1-9]\d*\s*(?:个月|[dDmM天日月])', hint_text, re.I)
        if t_toks:
            t_norm = ce._tenor(t_toks[0])
            t_hits = [i for i in active if i['fields'].get('tenor') == t_norm]
            if len(t_hits) == 1:
                return t_hits[0]
        if len(active) == 1:
            return active[0]
        fid = state.get('focus_id')
        if fid:
            f_hit = next((i for i in active if i.get('inquiry_id') == fid), None)
            if f_hit is not None:
                return f_hit
        return active[-1] if active else None

    # 1. 明确撤单 / 取消某笔（支持 "第一笔隔夜取消，第二笔7天保持"）
    if active and re.search(r'取消|撤单|作废|不用了', raw):
        clauses = [c.strip() for c in re.split(r'[，,；;\n]+', raw) if c.strip()]
        cancel_events = []
        for cl in clauses:
            if re.search(r'取消|撤单|作废|不用了', cl) and not re.search(r'不取消|保持|保留', cl):
                tgt = _resolve_target(cl)
                if tgt is not None:
                    cancel_events.append({
                        'event_type': 'cancel',
                        'target_id': tgt['inquiry_id'],
                        'source_message_ids': [mid],
                    })
        if cancel_events:
            return {'events': cancel_events, 'collateral_items': col_items} if collateral_mode else {'events': cancel_events}

    # 2. 明确要素追问（如 "这笔要多少万？" / "这笔年利率多少？" / "发哪个户？"）
    if re.search(r'[?？]|多少|啥价|什么价|发哪', raw) and not re.search(r'可以吗|行吗|合适|出吗|出不|借吗', raw):
        q_field = None
        if re.search(r'多少\s*(?:万|亿|钱|量)?|金额|体量|要多少', raw):
            q_field = 'amount_wan'
        elif re.search(r'利率|价格|啥价|什么价|年化', raw):
            q_field = 'rate_pct'
        elif re.search(r'期限|几天|多久', raw):
            q_field = 'tenor'
        elif re.search(r'发哪|哪个户|账户|户名', raw):
            tgt0 = _resolve_target(raw)
            is_borrow = (tgt0 and tgt0['fields'].get('funding_direction') == '借')
            q_field = 'counterparty_account_raw' if is_borrow else 'our_account_raw'
        if q_field:
            ev: dict = {'event_type': 'question', 'question_field': q_field}
            tgt = _resolve_target(raw)
            if tgt is not None:
                ev['target_id'] = tgt['inquiry_id']
            return {'events': [ev], 'collateral_items': col_items} if collateral_mode else {'events': [ev]}

    # 3. 回答上一轮 pending_question 的裸数值或简短回复（如 "7300" / "1.463%"）
    pq = state.get('pending_question') or {}
    if pq and active:
        q_tid = pq.get('target_id')
        tgt = next((i for i in active if i['inquiry_id'] == q_tid), None) or _resolve_target(raw)
        if tgt is not None:
            qf = pq.get('question_field')
            if qf == 'amount_wan' and re.fullmatch(r'\s*\d+(?:\.\d+)?\s*[?？]?\s*', raw):
                val = float(re.search(r'\d+(?:\.\d+)?', raw)[0])
                ev = {
                    'event_type': 'update',
                    'target_id': tgt['inquiry_id'],
                    'fields': {'amount_wan': val},
                    'field_sources': {'amount_wan': [mid]},
                }
                return {'events': [ev], 'collateral_items': col_items} if collateral_mode else {'events': [ev]}
            if qf == 'rate_pct':
                rates = ce._rates(raw)
                if len(rates) == 1:
                    ev = {
                        'event_type': 'update',
                        'target_id': tgt['inquiry_id'],
                        'fields': {'rate_pct': rates[0]},
                        'field_sources': {'rate_pct': [mid]},
                    }
                    return {'events': [ev], 'collateral_items': col_items} if collateral_mode else {'events': [ev]}

    # 4. 纯验券/对券/债券清单消息（不携带新回购量价）
    is_new_inquiry_marker = bool(re.search(r'另起|再来一笔|第二笔\s*[:：]?\s*\S*(?:借|出)', raw))
    has_repo_verb = bool(re.search(r'借|出|融入|融出|正回购|逆回购', raw))
    if (col_items or (collateral_mode and has_col_keyword)) and not has_repo_verb:
        if not col_items and has_col_keyword:
            col_items = [{'kind': 'COLLATERAL_REQUEST', 'request_kind': 'request', 'bond_items': [], 'evidence_text': raw}]
        return {'events': [{'event_type': 'collateral'}], 'collateral_items': col_items}

    # 提取通用有据要素
    ACCT_PAT = r'([A-Za-z0-9\u4e00-\u9fff()（）-]{2,40}?(?:[0-9一二三四五六七八九十]+号|专户|产品|计划|基金|理财))'
    dir_val = ce._direction_from_source(message, 'sender')
    tenor_tokens = re.findall(r'隔夜|O/N|[1-9]\d*\s*(?:个月|[dDmM天日月])', raw, re.I)
    tenor_set = {ce._tenor(t) for t in tenor_tokens}
    tenor_val = next(iter(tenor_set)) if len(tenor_set) == 1 else None
    rates_all = ce._rates(raw)
    amts_all = ce._amounts(raw)

    # 5. 针对已有询价的修改 / 补充发单户（如 "上面这笔利率改成1.543%"、"还是这笔，再增加650万，总计5450万"、"更正这笔本方户为..."、"发海岳信托锦程8号"）
    is_update_phrasing = bool(
        re.search(
            r'这笔|上面|刚才|其余沿用|其他不动|改成|改为|改到|更正|调整|减到|减至|再?增加|再?减少|总计|合计|^好[，,\s].*发',
            raw,
        )
        or (active and not is_new_inquiry_marker and not has_repo_verb and re.search(r'发(?:给)?' + ACCT_PAT, raw))
    )
    if active and is_update_phrasing and not is_new_inquiry_marker:
        tgt = _resolve_target(raw)
        if tgt is not None:
            upd_fields: dict = {}
            amount_delta: float | None = None

            m_our_fix = re.search(r'(?:本方户|我方户|本方账户|账户)(?:更正|修改|改)?(?:为|成|用)\s*' + ACCT_PAT, raw)
            if not m_our_fix:
                m_our_fix = re.search(r'(?:更正|修改|改)(?:这笔|该笔)?(?:本方户|我方户|本方账户)?(?:为|成|用)\s*' + ACCT_PAT, raw)
            if m_our_fix:
                upd_fields['our_account_raw'] = m_our_fix.group(1)

            m_fa = re.search(r'发(?:给)?\s*' + ACCT_PAT, raw)
            if m_fa:
                fa_acct = m_fa.group(1)
                t_dir = tgt['fields'].get('funding_direction') or dir_val
                if t_dir == '借':
                    upd_fields['counterparty_account_raw'] = fa_acct
                elif message.get('message_direction') == 'sent':
                    upd_fields['our_account_raw'] = fa_acct
                else:
                    upd_fields['counterparty_account_raw'] = fa_acct

            if rates_all and (re.search(r'利率|价格|改|更正|调', raw) or (tgt['fields'].get('rate_pct') is None and len(rates_all) == 1)):
                upd_fields['rate_pct'] = rates_all[-1]

            m_tot = re.search(
                r'(?:总计|合计|金额\s*(?:改成|改为|改到|更正为)|(?:改成|改为|改到|更正为|减到|减至))\s*([0-9]+(?:\.[0-9]+)?\s*(?:kw|k|w|e|亿元|万元|亿|万|元))',
                raw,
                re.I,
            )
            if m_tot:
                tot_vals = ce._amounts('金额 ' + m_tot.group(1))
                if tot_vals and tot_vals[0] in amts_all:
                    upd_fields['amount_wan'] = tot_vals[0]
            elif tgt['fields'].get('amount_wan') is None and len(amts_all) == 1:
                upd_fields['amount_wan'] = amts_all[0]
            else:
                m_del = re.search(
                    r'(加|增加|多发|减|减少|少发|少借)\s*([0-9]+(?:\.[0-9]+)?\s*(?:kw|k|w|e|亿元|万元|亿|万|元))',
                    raw,
                    re.I,
                )
                if m_del and tgt['fields'].get('amount_wan'):
                    d_vals = ce._amounts('金额 ' + m_del.group(2))
                    if d_vals:
                        sign = -1.0 if m_del.group(1) in ('减', '减少', '少发', '少借') else 1.0
                        amount_delta = sign * d_vals[0]

            if tenor_val and re.search(r'期限.*(?:改|更正)', raw):
                upd_fields['tenor'] = tenor_val

            if upd_fields or amount_delta is not None:
                ev = {
                    'event_type': 'update',
                    'target_id': tgt['inquiry_id'],
                    'fields': upd_fields,
                    'field_sources': {k: [mid] for k in upd_fields},
                    'source_message_ids': [mid],
                }
                if amount_delta is not None:
                    ev['amount_delta_wan'] = amount_delta
                return {'events': [ev], 'collateral_items': col_items} if collateral_mode else {'events': [ev]}

    # 6. 新建具体资金询价单 (`open`) vs 市场库存广播 (`quote`)
    clean_lead = re.sub(r'^(?:另起)?第[0-9一二三四五六七八九十]+笔\s*[:：，,\s]*', '', raw)
    m_init_acct = re.match(r'^' + ACCT_PAT + r'\s*(?=借|出|融入|融出)', clean_lead)
    m_send_acct = re.search(r'发(?:给)?\s*' + ACCT_PAT, raw)

    is_inventory_broadcast = bool(
        not m_init_acct
        and not m_send_acct
        and (
            re.search(r'继续出|还剩|单笔\s*\d|押券宽松|压券松|压券宽松|早~', raw)
            or (message.get('message_direction') == 'received' and '\n' in raw and has_repo_verb)
        )
    )
    if is_inventory_broadcast:
        q_fields: dict = {}
        if dir_val:
            q_fields['funding_direction'] = dir_val
        if tenor_val:
            q_fields['tenor'] = tenor_val
        if len(amts_all) == 1:
            q_fields['amount_wan'] = amts_all[0]
        if len(rates_all) == 1:
            q_fields['rate_pct'] = rates_all[0]
        ev = (
            {'event_type': 'quote', 'fields': q_fields, 'field_sources': {k: [mid] for k in q_fields}}
            if q_fields
            else {'event_type': 'noop'}
        )
        return {'events': [ev], 'collateral_items': col_items} if collateral_mode else {'events': [ev]}

    open_fields: dict = {}
    if m_init_acct:
        acct_name = m_init_acct.group(1)
        if not re.search(r'存单|利率|信用|AAA|AA', acct_name, re.I):
            if message.get('message_direction') == 'sent':
                open_fields['our_account_raw'] = acct_name
            else:
                open_fields['counterparty_account_raw'] = acct_name
    if dir_val:
        open_fields['funding_direction'] = dir_val
    if tenor_val:
        open_fields['tenor'] = tenor_val
    if len(amts_all) == 1:
        open_fields['amount_wan'] = amts_all[0]
    if len(rates_all) == 1:
        open_fields['rate_pct'] = rates_all[0]
    if m_send_acct:
        fa_name = m_send_acct.group(1)
        if (dir_val or '借') == '借':
            open_fields['counterparty_account_raw'] = fa_name
        elif message.get('message_direction') == 'sent':
            open_fields.setdefault('our_account_raw', fa_name)

    m_chugei = re.search(r'(?<!不)(?<!没)(?<!未)出给\s*([A-Za-z0-9\u4e00-\u9fff()（）-]+)(?:/([A-Za-z0-9\u4e00-\u9fff()（）-]+))?', raw)
    if m_chugei:
        cg_p1, cg_p2 = m_chugei.group(1), m_chugei.group(2)
        if message.get('message_direction') == 'sent' or '华夏' not in (cg_p1 or ''):
            if cg_p2:
                open_fields.setdefault('counterparty_institution_raw', cg_p1)
                open_fields.setdefault('counterparty_account_raw', cg_p2)
            elif re.search(r'(?:[0-9一二三四五六七八九十]+号|专户|产品|计划|基金)$', cg_p1):
                open_fields.setdefault('counterparty_account_raw', cg_p1)
            else:
                open_fields.setdefault('counterparty_institution_raw', cg_p1)
        elif cg_p2:
            open_fields.setdefault('our_account_raw', cg_p2)

    if open_fields:
        events_list: list[dict] = [
            {
                'event_type': 'open',
                'fields': open_fields,
                'field_sources': {k: [mid] for k in open_fields},
            }
        ]
        if collateral_mode and (col_items or has_col_keyword):
            events_list.append({'event_type': 'collateral'})
            if not col_items:
                col_items = [{'kind': 'COLLATERAL_REQUEST', 'request_kind': 'request', 'bond_items': [], 'evidence_text': raw}]
            return {'events': events_list, 'collateral_items': col_items}
        return {'events': events_list}

    if (
        active
        and re.search(r'^\s*(?:好|好的|可以|行|收到|ok|done|成交)(?:$|[!！。.~～，,\s])', raw, re.I)
        and not re.search(r'[?？]|不|但|不过|改|等一下|等下|问下|问一下', raw)
    ):
        ev = {'event_type': 'ack', 'target_id': active[-1]['inquiry_id']}
        return {'events': [ev], 'collateral_items': col_items} if collateral_mode else {'events': [ev]}

    return {'events': [{'event_type': 'noop'}], 'collateral_items': col_items} if collateral_mode else {'events': [{'event_type': 'noop'}]}


_DSL_STAT_CACHE: OrderedDict[tuple[str, str, int, int], DifyDslNodeExecutor] = OrderedDict()
_DSL_EXECUTOR_CACHE: OrderedDict[tuple[str, str, str], DifyDslNodeExecutor] = OrderedDict()
_DSL_CACHE_LOCK = threading.Lock()


def get_or_compile_dsl_executor(dsl_path: Path | str, *, domain: str, extra_allowed_dirs: set[Path] | None = None) -> DifyDslNodeExecutor:
    resolved = validate_dsl_path(dsl_path, extra_allowed_dirs=extra_allowed_dirs)
    st = resolved.stat()
    stat_key = (domain, str(resolved), st.st_mtime_ns, st.st_size)
    with _DSL_CACHE_LOCK:
        cached_stat = _DSL_STAT_CACHE.get(stat_key)
        if cached_stat is not None:
            _DSL_STAT_CACHE.move_to_end(stat_key)
            return cached_stat
    raw_bytes = resolved.read_bytes()
    sha = hashlib.sha256(raw_bytes).hexdigest()
    sha_key = (domain, str(resolved), sha)
    with _DSL_CACHE_LOCK:
        cached_sha = _DSL_EXECUTOR_CACHE.get(sha_key)
        if cached_sha is not None:
            _DSL_EXECUTOR_CACHE.move_to_end(sha_key)
            _DSL_STAT_CACHE[stat_key] = cached_sha
            while len(_DSL_STAT_CACHE) > 32:
                _DSL_STAT_CACHE.popitem(last=False)
            return cached_sha
    built = DifyDslNodeExecutor(resolved, domain=domain, raw_bytes=raw_bytes, extra_allowed_dirs=extra_allowed_dirs)
    with _DSL_CACHE_LOCK:
        _DSL_EXECUTOR_CACHE[sha_key] = built
        while len(_DSL_EXECUTOR_CACHE) > 32:
            _DSL_EXECUTOR_CACHE.popitem(last=False)
        _DSL_STAT_CACHE[stat_key] = built
        while len(_DSL_STAT_CACHE) > 32:
            _DSL_STAT_CACHE.popitem(last=False)
    return built


class DifyDslNodeExecutor:
    """纯标准库实时加载并编译执行 Dify 1.18 YAML DSL 工作流中的 Python3 Code 节点（零预置 Mock 数据）。"""

    def __init__(
        self,
        dsl_path: Path | str,
        *,
        domain: str,
        raw_bytes: bytes | None = None,
        extra_allowed_dirs: set[Path] | None = None,
    ) -> None:
        self.domain = domain
        self.dsl_path = validate_dsl_path(dsl_path, extra_allowed_dirs=extra_allowed_dirs)
        content_bytes = raw_bytes if raw_bytes is not None else self.dsl_path.read_bytes()
        self.sha256 = hashlib.sha256(content_bytes).hexdigest()
        self.dsl_name = self.dsl_path.name
        parsed = parse_dify_dsl_code_nodes_stdlib(content_bytes.decode('utf-8'))
        if not parsed.get('valid_workflow_dsl') or not parsed.get('code_nodes'):
            raise ValueError(f'INVALID_DIFY_WORKFLOW_DSL:{self.dsl_path}')
        self.dsl_version = parsed['version']
        self.app_name = parsed['app_name']
        self._mains: dict[str, object] = {}
        for node_id, code_src in parsed['code_nodes'].items():
            ns: dict = {}
            exec(compile(code_src, f'{self.dsl_path}#{node_id}', 'exec'), ns)
            if 'main' in ns and callable(ns['main']):
                self._mains[node_id] = ns['main']
        if 'pre' not in self._mains:
            raise ValueError(f'DIFY_DSL_MISSING_PRE_NODE:{self.dsl_path}')

    @property
    def compiled_nodes(self) -> list[str]:
        return list(self._mains.keys())

    def metadata(self) -> dict:
        try:
            rel = str(self.dsl_path.relative_to(ROOT))
        except ValueError:
            rel = str(self.dsl_path)
        return {
            'domain': self.domain,
            'dsl_path': rel,
            'dsl_name': self.dsl_name,
            'dsl_version': self.dsl_version,
            'app_name': self.app_name,
            'sha256': self.sha256,
            'compiled_nodes': self.compiled_nodes,
        }

    def _call_node(self, node_id: str, **kwargs) -> dict:
        fn = self._mains.get(node_id)
        if fn is None:
            raise KeyError(f'DSL_NODE_NOT_FOUND:{node_id}')
        return fn(**kwargs)

    def execute_spot_bond(
        self,
        message: dict,
        prev_state: dict | None,
        history: list[dict],
        master_data_json: str = '[]',
        *,
        images_present: bool | None = None,
        ocr_output: str = '',
    ) -> tuple[dict, str]:
        msg_json = json.dumps(message, ensure_ascii=False)
        st_json = json.dumps(prev_state or {}, ensure_ascii=False)
        hist_json = json.dumps(history[-16:], ensure_ascii=False)
        raw_img_flag = bool(message.get('images_present', False)) if images_present is None else bool(images_present)
        eff_ocr = str(ocr_output or message.get('ocr_output') or '').strip()
        # 本地纯标准库 DSL 无内嵌 Vision 模型：当无 OCR 文本时以 images_present=False 进入 pre 安全落为 needs_clarification / IMAGE_ORIGINAL_MISSING
        can_run_vision = bool(raw_img_flag and eff_ocr)
        prep = self._call_node(
            'pre',
            message_json=msg_json,
            state_json=st_json,
            history_json=hist_json,
            images_present=can_run_vision,
            master_data_json=master_data_json,
        )
        if prep.get('fast') == 'yes' or 'textprompt' not in self._mains:
            res = json.loads(prep['result_json'])
            res['state'] = json.loads(prep['state_json'])
            return res, f'dify-dsl:{self.dsl_name}#pre@{self.sha256[:8]}'

        prompt_node = 'imageprompt' if (prep.get('image_mode') == 'yes' and 'imageprompt' in self._mains) else 'textprompt'
        p_out = self._call_node(
            prompt_node,
            message_json=prep.get('message_json') or msg_json,
            state_json=prep['state_json'],
            history_json=prep.get('history_json') or hist_json,
            ocr_output=eff_ocr,
            security_base_state_json=prep.get('security_base_state_json', ''),
        )
        if p_out.get('security_blocked') == 'yes':
            res = json.loads(p_out['result_json'])
            res['state'] = json.loads(p_out['state_json'])
            return res, f'dify-dsl:{self.dsl_name}#{prompt_node}@{self.sha256[:8]}'

        merge_node = 'imagemerge' if (prompt_node == 'imageprompt' and 'imagemerge' in self._mains) else 'textmerge'
        fin = self._call_node(
            merge_node,
            model_output='{"events":[]}',
            message_json=p_out.get('message_json') or msg_json,
            state_json=prep['state_json'],
            master_data_json=prep.get('master_data_json', master_data_json),
            security_base_state_json=prep.get('security_base_state_json', ''),
        )
        res = json.loads(fin['result_json'])
        res['state'] = json.loads(fin['state_json'])
        return res, f'dify-dsl:{self.dsl_name}#{merge_node}@{self.sha256[:8]}'

    def execute_money_market(
        self,
        message: dict,
        prev_state: dict | None,
        history: list[dict],
        master_data_json: str = '[]',
        *,
        images_present: bool | None = None,
        ocr_output: str = '',
    ) -> tuple[dict, str]:
        msg_json = json.dumps(message, ensure_ascii=False)
        st_json = json.dumps(prev_state or {}, ensure_ascii=False)
        hist_json = json.dumps(history[-16:], ensure_ascii=False)
        raw_img_flag = bool(message.get('images_present', False)) if images_present is None else bool(images_present)
        eff_ocr = str(ocr_output or message.get('ocr_output') or '').strip()
        can_run_vision = bool(raw_img_flag and eff_ocr)
        prep = self._call_node(
            'pre',
            message_json=msg_json,
            state_json=st_json,
            history_json=hist_json,
            images_present=can_run_vision,
            master_data_json=master_data_json,
        )
        if prep.get('fast') == 'yes':
            res = json.loads(prep['result_json'])
            res['state'] = json.loads(prep['state_json'])
            ma = res.get('message_analysis') if isinstance(res.get('message_analysis'), dict) else {}
            if (
                res.get('processing_status') == 'ok'
                and message.get('message_direction') == 'sent'
                and ma.get('intent') == 'OTHER'
                and ma.get('target_quote_id')
                and not res.get('amendment_results')
                and not res.get('changes')
                and not res.get('quote_results')
                and not res.get('collateral_results')
                and 'textmerge' in self._mains
            ):
                base_st_json = prep.get('security_base_state_json') or st_json
                base_st = json.loads(base_st_json) if base_st_json else {}
                tgt_qid = str(ma.get('target_quote_id') or '')
                quoted_peer = any(
                    q.get('business_quote_id') == tgt_qid or q.get('quote_id') == tgt_qid
                    for q in (base_st.get('quotes') or [])
                    if isinstance(q, dict) and q.get('message_direction') == 'received'
                )
                if quoted_peer:
                    msg_no_ref = {
                        k: v
                        for k, v in message.items()
                        if k not in ('reply_to_message_id', 'reply_reference', 'target_quote_id')
                    }
                    gp_cross = _build_grounded_money_dsl_events(msg_no_ref, base_st, collateral_mode=False)
                    ev0 = (gp_cross.get('events') or [{}])[0]
                    if ev0.get('event_type') == 'open' and (ev0.get('fields') or {}).get('funding_direction'):
                        try:
                            fin_cross = self._call_node(
                                'textmerge',
                                model_output=json.dumps(gp_cross, ensure_ascii=False),
                                message_json=json.dumps(msg_no_ref, ensure_ascii=False),
                                state_json=base_st_json,
                                master_data_json=prep.get('master_data_json', master_data_json),
                                security_base_state_json=base_st_json,
                            )
                            res_cross = json.loads(fin_cross['result_json'])
                            if res_cross.get('processing_status') == 'ok' and res_cross.get('current_results'):
                                res_cross['state'] = json.loads(fin_cross['state_json'])
                                return res_cross, f'dify-dsl:{self.dsl_name}#textmerge@{self.sha256[:8]}'
                        except Exception:
                            pass
            return res, f'dify-dsl:{self.dsl_name}#pre@{self.sha256[:8]}'

        eff_msg_json = prep['message_json'] if prep.get('message_json') and prep['message_json'] != '{}' else msg_json
        prompt_node = 'imageprompt' if (prep.get('image_mode') == 'yes' and 'imageprompt' in self._mains) else 'textprompt'
        p_out = self._call_node(
            prompt_node,
            message_json=eff_msg_json,
            state_json=prep['state_json'],
            history_json=prep.get('history_json') or hist_json,
            ocr_output=eff_ocr,
            security_base_state_json=prep.get('security_base_state_json', ''),
        )
        if p_out.get('security_blocked') == 'yes':
            res = json.loads(p_out['result_json'])
            res['state'] = json.loads(p_out['state_json'])
            return res, f'dify-dsl:{self.dsl_name}#{prompt_node}@{self.sha256[:8]}'

        col_mode = p_out.get('collateral_mode') == 'yes'
        if prompt_node == 'imageprompt':
            merge_node = 'imagecollateralmerge' if (col_mode and 'imagecollateralmerge' in self._mains) else ('imagemerge' if 'imagemerge' in self._mains else 'textmerge')
        else:
            merge_node = 'textcollateralmerge' if (col_mode and 'textcollateralmerge' in self._mains) else 'textmerge'
        cur_state = json.loads(prep['state_json'])
        grounded_payload = _build_grounded_money_dsl_events(
            json.loads(p_out.get('message_json') or eff_msg_json),
            cur_state,
            collateral_mode=col_mode,
        )
        try:
            fin = self._call_node(
                merge_node,
                model_output=json.dumps(grounded_payload, ensure_ascii=False),
                message_json=p_out.get('message_json') or eff_msg_json,
                state_json=prep['state_json'],
                master_data_json=prep.get('master_data_json', master_data_json),
                security_base_state_json=prep.get('security_base_state_json', ''),
            )
        except Exception:
            safe_noop = {'events': [{'event_type': 'noop'}], 'collateral_items': []} if col_mode else {'events': [{'event_type': 'noop'}]}
            fin = self._call_node(
                merge_node,
                model_output=json.dumps(safe_noop, ensure_ascii=False),
                message_json=p_out.get('message_json') or eff_msg_json,
                state_json=prep['state_json'],
                master_data_json=prep.get('master_data_json', master_data_json),
                security_base_state_json=prep.get('security_base_state_json', ''),
            )
        res = json.loads(fin['result_json'])
        res['state'] = json.loads(fin['state_json'])
        return res, f'dify-dsl:{self.dsl_name}#{merge_node}@{self.sha256[:8]}'


MONEY_INTENT_LABELS_CN = {
    'OPEN': '新建资金询价',
    'NEW_INQUIRY': '新建资金询价',
    'NEW_QUOTE': '回购市场报价',
    'MODIFY': '修改询价要素',
    'UPDATE': '修改询价要素',
    'AMENDMENT': '修改询价要素',
    'QUOTE': '回购市场报价',
    'REPO_QUOTE': '回购市场报价',
    'REPO_ELEMENTS': '回购询价要素',
    'SUPPLEMENT': '补充询价要素',
    'OTHER': '业务辅助沟通',
    'COLLATERAL': '押券/验券协商',
    'COLLATERAL_REQUEST': '验券/对券请求',
    'COLLATERAL_RESULT': '验券/对券结果',
    'BOND_LIST': '质押债券清单',
    'QUESTION': '要素追问',
    'CLARIFICATION': '要素追问/澄清',
    'ACK': '收到确认',
    'NOOP': '日常沟通',
    'CHAT': '日常沟通',
    'CANCEL': '撤单作废',
    'REMINDER': '催办提醒',
    'SECURITY_BLOCKED': '安全策略拦截',
}

MONEY_STATUS_LABELS_CN = {
    'confirmed': '要素已齐备确认',
    'draft': '询价草稿（待补要素）',
    'needs_clarification': '待人工澄清/确认修改',
    'cancelled': '已撤单作废',
    'ok': '已解析',
    'quote_only': '市场行情记录',
    'collateral_only': '验券/押券记录',
    'security_blocked': '安全策略拦截',
}

MONEY_FIELD_LABELS_CN = {
    'our_account_raw': '本方产品账户',
    'counterparty_account_raw': '对手产品账户',
    'counterparty_institution_raw': '对手机构名称',
    'funding_direction': '本方借/出方向',
    'huaxia_repo_direction': '华夏回购方向',
    'tenor': '期限',
    'amount_wan': '金额(万元)',
    'rate_pct': '年利率(%)',
    'our_trader_raw': '本方交易员',
    'counterparty_trader_raw': '对手交易员',
}

DEAL_STAGE_LABELS_CN = {
    'broker_ticket': '经纪商正式成交单',
    'oral_done': '口头Done成交确认',
    'first_confirm': '机器人首次成交确认',
    'double_confirm': '机器人二次成交确认',
    'robot_confirm': '机器人成交确认',
    'summary_ticket': '单券成交汇总单',
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def cst_now_iso() -> str:
    return datetime.now(CST_TZ).isoformat(timespec='seconds')


def mask_api_key(key: str | None) -> str:
    s = (key or '').strip()
    if not s:
        return ''
    if len(s) <= 8:
        return s[:2] + '***'
    return f'{s[:6]}...{s[-4:]}'


def _parse_env_value(raw_val: str) -> str:
    """解析 `.env` 单行值：支持双引号内 `\\\"` / `\\\\` 转义还原、单引号包裹及未加引号值的行内 ` #` 注释剥离。"""
    v_lstrip = raw_val.lstrip()
    if v_lstrip.startswith('"'):
        buf: list[str] = []
        i = 1
        closed = False
        while i < len(v_lstrip):
            ch = v_lstrip[i]
            if ch == '\\' and i + 1 < len(v_lstrip):
                nxt = v_lstrip[i + 1]
                if nxt == '"':
                    buf.append('"')
                elif nxt == '\\':
                    buf.append('\\')
                elif nxt == 'n':
                    buf.append('\n')
                elif nxt == 'r':
                    buf.append('\r')
                elif nxt == 't':
                    buf.append('\t')
                else:
                    buf.append('\\')
                    buf.append(nxt)
                i += 2
                continue
            if ch == '"':
                closed = True
                break
            buf.append(ch)
            i += 1
        if closed:
            return ''.join(buf)
        return v_lstrip.strip()
    if v_lstrip.startswith("'"):
        end_idx = v_lstrip.find("'", 1)
        if end_idx >= 1 and (not v_lstrip[end_idx + 1 :].strip() or v_lstrip[end_idx + 1 :].lstrip().startswith('#')):
            return v_lstrip[1:end_idx]
        return v_lstrip.strip()
    m_cmt = re.search(r'\s+#', raw_val)
    if m_cmt:
        raw_val = raw_val[: m_cmt.start()]
    return raw_val.strip()


def _format_env_value(raw_val: str) -> str:
    if any(ch in raw_val for ch in ('\r', '\n', '\x00')):
        raise ValueError('ENV_VALUE_NEWLINE_FORBIDDEN')
    needs_quote = (
        (bool(raw_val) and (raw_val[0].isspace() or raw_val[-1].isspace()))
        or ('#' in raw_val)
        or ('"' in raw_val)
        or ("'" in raw_val)
    )
    if needs_quote:
        escaped = raw_val.replace('\\', '\\\\').replace('"', '\\"')
        return f'"{escaped}"'
    return raw_val


def load_env_file(path: Path | None, *, override: bool = False) -> Path | None:
    if path is None:
        return None
    resolved = path if path.is_file() else (ROOT / path if not path.is_absolute() and (ROOT / path).is_file() else path)
    if not resolved.is_file():
        return resolved
    for raw in resolved.read_text(encoding='utf-8-sig').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, raw_v = raw.split('=', 1)
        k = k.strip()
        if k.startswith('export '):
            k = k[7:].strip()
        v = _parse_env_value(raw_v)
        if k and (override or k not in os.environ):
            os.environ[k] = v
    return resolved


def persist_env_updates(env_path: Path, updates: dict[str, str]) -> None:
    """将工作流配置变更无损写回 `.env` 文件（保留原有注释与顺序，严格拦截键名非法与换行注入）。"""
    formatted_updates: dict[str, str] = {}
    for k, raw_v in updates.items():
        if not isinstance(k, str) or any(ch in k for ch in ('\r', '\n', '\x00')):
            raise ValueError('ENV_VALUE_NEWLINE_FORBIDDEN')
        if not re.fullmatch(r'^[A-Za-z_][A-Za-z0-9_]*$', k):
            raise ValueError(f'ENV_KEY_INVALID:{k}')
        val_str = '' if raw_v is None else str(raw_v)
        formatted_updates[k] = _format_env_value(val_str)

    lines = env_path.read_text(encoding='utf-8').splitlines() if env_path.is_file() else []
    remaining = dict(formatted_updates)
    out_lines: list[str] = []
    for ln in lines:
        stripped = ln.strip()
        if stripped and not stripped.startswith('#') and '=' in stripped:
            k = stripped.split('=', 1)[0].strip()
            if k.startswith('export '):
                k = k[7:].strip()
            if k in remaining:
                out_lines.append(f'{k}={remaining.pop(k)}')
                continue
        out_lines.append(ln)
    for k, fv in remaining.items():
        out_lines.append(f'{k}={fv}')
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text('\n'.join(out_lines) + '\n', encoding='utf-8')


def setup_receiver_logger(log_dir: Path) -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger('huaxia.msg_receiver')
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.propagate = False
    fmt = logging.Formatter(
        fmt='%(asctime)s.%(msecs)03d [%(levelname)s] [%(threadName)s] %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
    )
    all_handler = RotatingFileHandler(
        log_dir / 'msg-receiver.log', maxBytes=25 * 1024 * 1024, backupCount=5, encoding='utf-8'
    )
    all_handler.setFormatter(fmt)
    deliver_handler = RotatingFileHandler(
        log_dir / 'msg-receiver-deliver.log', maxBytes=15 * 1024 * 1024, backupCount=4, encoding='utf-8'
    )
    deliver_handler.setFormatter(fmt)
    deliver_handler.addFilter(lambda rec: '[DELIVER]' in rec.getMessage())
    err_handler = RotatingFileHandler(
        log_dir / 'msg-receiver-error.log', maxBytes=10 * 1024 * 1024, backupCount=3, encoding='utf-8'
    )
    err_handler.setLevel(logging.WARNING)
    err_handler.setFormatter(fmt)
    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(fmt)
    logger.addHandler(all_handler)
    logger.addHandler(deliver_handler)
    logger.addHandler(err_handler)
    logger.addHandler(console)
    return logger


def _format_spot_inquiry_summary(inq_obj: dict) -> dict:
    ff = inq_obj.get('fields') if isinstance(inq_obj.get('fields'), dict) else {}
    our_dir = ff.get('our_direction') or 'bid'
    our_dir_cn = '我方买入 (收券 / Bid)' if our_dir == 'bid' else '我方卖出 (出券 / Ofr)'
    bid_y = ff.get('bid_yield_pct')
    bid_v = ff.get('bid_volume_wan')
    ofr_y = ff.get('ofr_yield_pct')
    ofr_v = ff.get('ofr_volume_wan')
    highlight_side = ff.get('highlighted_target_side') or ('ofr' if our_dir == 'bid' else 'bid')
    highlight_yield = ff.get('highlighted_target_yield_pct')
    highlight_note = ''
    if our_dir == 'bid':
        if ofr_y is not None and bid_y is not None and bid_y != ofr_y:
            highlight_note = f'我方收券（实际 Bid {bid_y}%），重点标识所询对手 Ofr {ofr_y}%'
        elif ofr_y is not None:
            highlight_note = f'我方收券，重点标识所询目标 Ofr {ofr_y}%'
        elif bid_y is not None:
            highlight_note = f'我方收券（意向 Bid {bid_y}%），等待对手报出目标 Ofr'
    else:
        if bid_y is not None and ofr_y is not None and bid_y != ofr_y:
            highlight_note = f'我方出券（实际 Ofr {ofr_y}%），重点标识所询对手 Bid {bid_y}%'
        elif bid_y is not None:
            highlight_note = f'我方出券，重点标识所询目标 Bid {bid_y}%'
        elif ofr_y is not None:
            highlight_note = f'我方出券（意向 Ofr {ofr_y}%），等待对手报出目标 Bid'
    return {
        'inquiry_id': inq_obj.get('inquiry_id') or '',
        'parent_fuzzy_inquiry_id': inq_obj.get('parent_fuzzy_inquiry_id') or ff.get('parent_fuzzy_inquiry_id') or '',
        'inquiry_status': inq_obj.get('status') or '',
        'bond_code': ff.get('bond_code') or '',
        'market': ff.get('market') or '',
        'bond_name': ff.get('bond_name') or '',
        'our_direction': our_dir,
        'our_direction_cn': our_dir_cn,
        'bid_yield_pct': bid_y,
        'bid_volume_wan': bid_v,
        'ofr_yield_pct': ofr_y,
        'ofr_volume_wan': ofr_v,
        'highlighted_target_side': highlight_side,
        'highlighted_target_yield_pct': highlight_yield,
        'highlighted_note_cn': highlight_note,
        'our_account_raw': ff.get('our_account_raw') or '',
        'settlement_raw': ff.get('settlement_raw') or '',
        'exercise_flag': ff.get('exercise_flag') or '',
        'delivery_date': ff.get('delivery_date') or '',
        'delivery_date_cn': ff.get('delivery_date_cn') or '',
        'delivery_date_full_cn': ff.get('delivery_date_full_cn') or '',
    }


def _format_spot_deal_info(
    deal_obj: dict,
    message: dict,
    *,
    fallback_inquiry_id: str = '',
    fallback_code: str = '',
    fallback_market: str = '',
    fallback_name: str = '',
    fallback_dir: str = '',
    es_entities: dict | None = None,
) -> dict:
    df = deal_obj.get('fields') if isinstance(deal_obj.get('fields'), dict) else {}
    stage_code = deal_obj.get('confirmation_stage') or df.get('confirmation_stage') or 'broker_ticket'
    ex_flag = df.get('exercise_flag')
    eff_dir = df.get('our_direction') or fallback_dir or 'bid'
    b_code = df.get('bond_code') or fallback_code
    b_mkt = df.get('market') or fallback_market
    sec_id = df.get('security_id') or (f'{b_code}.{b_mkt}' if (b_code and b_mkt and '.' not in str(b_code)) else b_code)
    p_type = str(df.get('price_type') or ('1' if (df.get('net_price') is not None and df.get('yield_pct') is None) else '3'))
    y_pct = df.get('yield_pct')
    n_prc = df.get('net_price')
    f_prc = df.get('full_price')
    if p_type == '1' and (n_prc is not None or df.get('price_str')):
        price_display = f"{df.get('price_str') or n_prc}净价"
    elif p_type == '2' and (f_prc is not None or df.get('price_str')):
        price_display = f"{df.get('price_str') or f_prc}全价"
    elif p_type == '4' and df.get('price_str'):
        price_display = f"{df.get('price_str')}利差"
    elif y_pct is not None or df.get('price_str'):
        price_display = f"{df.get('price_str') or y_pct}%"
    elif n_prc is not None:
        price_display = f'{n_prc}净价'
    else:
        price_display = '—'

    y_type = df.get('yield_type') or ('EXERCISE' if (ex_flag == '行权' or df.get('is_exercise') is True) else 'MATURITY')
    is_ex = True if y_type == 'EXERCISE' else (df.get('is_exercise') if df.get('is_exercise') is not None else False)
    cp_raw = df.get('counter_party_name') or df.get('counterparty_name') or message.get('counterparty_name') or '待成交单确认'

    cp_ent = None
    for it in ((es_entities or {}).get('items') or []):
        if isinstance(it, dict) and it.get('entity_type') == 'institution':
            if cp_raw and (cp_raw in (it.get('short_name') or '') or cp_raw in (it.get('full_name') or '') or (it.get('text') or '') in cp_raw):
                cp_ent = it
                break

    return {
        'deal_id': deal_obj.get('deal_id') or '',
        'inquiry_id': deal_obj.get('inquiry_id') or fallback_inquiry_id,
        'confirmation_stage': stage_code,
        'confirmation_stage_cn': DEAL_STAGE_LABELS_CN.get(stage_code, stage_code),
        'security_id': sec_id or '',
        'bond_code': b_code,
        'market': b_mkt,
        'bond_name': df.get('symbol') or df.get('bond_name') or fallback_name,
        'yield_pct': y_pct,
        'net_price': n_prc,
        'full_price': f_prc,
        'price_type': p_type,
        'price_display': price_display,
        'yield_type': y_type,
        'volume_wan': df.get('volume_wan'),
        'broker_raw': df.get('broker_raw') or '',
        'remaining_tenor': df.get('tenor_raw') or '未注明',
        'exercise_flag': ex_flag or ('行权' if is_ex else '未注明(非行权/到期)'),
        'is_exercise': is_ex,
        'is_exercise_cn': '行权 (EXERCISE)' if is_ex else '到期 (MATURITY)',
        'our_direction': eff_dir,
        'our_direction_cn': '我方买入 (收券 / Bid)' if eff_dir == 'bid' else '我方卖出 (出券 / Ofr)',
        'side_code': df.get('side_code') or ('1' if eff_dir == 'bid' else '2'),
        'party_name': df.get('party_name') or '',
        'counterparty': cp_raw,
        'counterparty_entity': cp_ent,
        'clearing_time': df.get('clearing_time') or df.get('settlement_raw') or '待确认(默认T+0/T+1)',
        'settl_type': df.get('settl_type') or '',
        'settl_date': df.get('settl_date') or '',
        'trade_date': df.get('trade_date') or '',
        'delivery_date': df.get('delivery_date') or '',
        'delivery_date_cn': df.get('delivery_date_cn') or '',
        'delivery_date_full_cn': df.get('delivery_date_full_cn') or '',
    }


def build_spot_ui_view(message: dict, result: dict, elapsed_ms: float, *, es_entities: dict | None = None) -> dict:
    """构建现券统一结构化展示视图（覆盖询价ID、中文意图、双边价量与我方询价方向目标高亮、成交五要素、批量报价明细）。"""
    analysis = result.get('message_analysis') if isinstance(result.get('message_analysis'), dict) else {}
    intents = result.get('message_intents') or ['CHAT']
    intents_cn = analysis.get('intents_cn') or [SPOT_INTENT_LABELS_CN.get(it, it) for it in intents]
    q_list = [q for q in (result.get('quote_results') or []) if isinstance(q, dict)]
    fz_list = [f for f in (result.get('fuzzy_inquiry_results') or []) if isinstance(f, dict)]
    dl_list = [d for d in (result.get('deal_results') or []) if isinstance(d, dict)]
    cur_inqs = [x for x in (result.get('current_results') or []) if isinstance(x, dict)]
    final_inqs = [x for x in (result.get('final_results') or []) if isinstance(x, dict)]
    all_inqs = {x.get('inquiry_id'): x for x in [*cur_inqs, *final_inqs] if x.get('inquiry_id')}

    primary_intent_cn = analysis.get('primary_intent_cn') or (intents_cn[0] if intents_cn else '日常沟通')
    if len(q_list) >= 2 and 'NEW_QUOTE' in intents:
        primary_intent_cn = f'批量报价 ({len(q_list)}条)'

    focus_inq = None
    for tid in (analysis.get('target_inquiry_ids') or []):
        if tid in all_inqs:
            focus_inq = all_inqs[tid]
            break
    focus_fz = fz_list[0] if fz_list else None
    if focus_fz is None and analysis.get('target_fuzzy_inquiry_ids'):
        fid0 = analysis['target_fuzzy_inquiry_ids'][0]
        state_obj = result.get('state') if isinstance(result.get('state'), dict) else {}
        focus_fz = next((f for f in (state_obj.get('fuzzy_inquiries') or []) if isinstance(f, dict) and f.get('fuzzy_inquiry_id') == fid0), None)

    focus_deal = dl_list[-1] if dl_list else None

    inquiry_id = ''
    parent_fuzzy_id = ''
    bond_code = ''
    market = ''
    bond_name = ''
    our_dir = ''
    our_dir_cn = ''
    bid_y, bid_v = None, None
    ofr_y, ofr_v = None, None
    highlight_side = ''
    highlight_yield = None
    highlight_note = ''
    inquiry_status = ''
    our_account = ''
    settlement_raw = ''
    exercise_flag = ''
    delivery_date = ''
    delivery_date_cn = ''
    delivery_date_full_cn = ''

    if focus_inq is not None:
        inq_sum = _format_spot_inquiry_summary(focus_inq)
        inquiry_id = inq_sum['inquiry_id']
        parent_fuzzy_id = inq_sum['parent_fuzzy_inquiry_id']
        bond_code = inq_sum['bond_code']
        market = inq_sum['market']
        bond_name = inq_sum['bond_name']
        our_dir = inq_sum['our_direction']
        our_dir_cn = inq_sum['our_direction_cn']
        bid_y = inq_sum['bid_yield_pct']
        bid_v = inq_sum['bid_volume_wan']
        ofr_y = inq_sum['ofr_yield_pct']
        ofr_v = inq_sum['ofr_volume_wan']
        highlight_side = inq_sum['highlighted_target_side']
        highlight_yield = inq_sum['highlighted_target_yield_pct']
        highlight_note = inq_sum['highlighted_note_cn']
        inquiry_status = inq_sum['inquiry_status']
        our_account = inq_sum['our_account_raw']
        settlement_raw = inq_sum['settlement_raw']
        exercise_flag = inq_sum['exercise_flag']
        delivery_date = inq_sum['delivery_date']
        delivery_date_cn = inq_sum['delivery_date_cn']
        delivery_date_full_cn = inq_sum['delivery_date_full_cn']
    elif focus_fz is not None and not q_list:
        ff = focus_fz.get('fields') if isinstance(focus_fz.get('fields'), dict) else {}
        inquiry_id = focus_fz.get('fuzzy_inquiry_id') or ''
        bond_name = f"[模糊询盘] 品种: {ff.get('category')}" + (f" ({ff.get('tenor_filter')})" if ff.get('tenor_filter') else '')
        our_dir = ff.get('our_direction') or 'bid'
        our_dir_cn = '我方买入 (寻Ofr卖盘)' if our_dir == 'bid' else '我方卖出 (寻Bid买盘)'
        highlight_side = ff.get('seeking_side') or ('ofr' if our_dir == 'bid' else 'bid')
        highlight_note = f"品种级模糊询盘：正在寻 {ff.get('category')} 类别 {highlight_side.upper()} 候选盘口"
        inquiry_status = focus_fz.get('status') or 'open'
    elif q_list:
        q0 = q_list[0]
        qf = q0.get('fields') if isinstance(q0.get('fields'), dict) else {}
        parent_fuzzy_id = q0.get('parent_fuzzy_inquiry_id') or qf.get('parent_fuzzy_inquiry_id') or ''
        q0_id = q0.get('quote_id') or 'sq-1'
        qn_id = q_list[-1].get('quote_id') or f'sq-{len(q_list)}'
        inquiry_id = q0_id if len(q_list) == 1 else f'{q0_id}..{qn_id} (共{len(q_list)}条)'
        bond_code = qf.get('bond_code') or ''
        market = qf.get('market') or ''
        bond_name = (qf.get('bond_name') or '') if len(q_list) == 1 else f"{qf.get('bond_name') or qf.get('bond_code') or ''} 等 {len(q_list)} 只现券"
        bid_y = qf.get('bid_yield_pct')
        bid_v = qf.get('bid_volume_wan')
        ofr_y = qf.get('ofr_yield_pct')
        ofr_v = qf.get('ofr_volume_wan')
        settlement_raw = qf.get('settlement_raw') or ''
        exercise_flag = qf.get('exercise_flag') or ''
        delivery_date = qf.get('delivery_date') or ''
        delivery_date_cn = qf.get('delivery_date_cn') or ''
        delivery_date_full_cn = qf.get('delivery_date_full_cn') or ''
        q_side = qf.get('quote_side') or ''
        if parent_fuzzy_id and focus_fz:
            fzf = focus_fz.get('fields') if isinstance(focus_fz.get('fields'), dict) else {}
            our_dir = fzf.get('our_direction') or 'bid'
            our_dir_cn = '候选卖盘 (响应我方收券询盘)' if our_dir == 'bid' else '候选买盘 (响应我方出券询盘)'
            highlight_side = 'ofr' if our_dir == 'bid' else 'bid'
            highlight_yield = ofr_y if highlight_side == 'ofr' else bid_y
            highlight_note = f'响应模糊询盘 {parent_fuzzy_id} 的候选报价'
        else:
            our_dir_cn = '对手双边盘口' if q_side == 'bilateral' else (f'对手单边 {q_side.upper()} 盘口' if q_side else '私域行情报价')
        inquiry_status = 'candidate_quote' if parent_fuzzy_id else 'quote_only'
    elif focus_deal is not None:
        df = focus_deal.get('fields') if isinstance(focus_deal.get('fields'), dict) else {}
        inquiry_id = focus_deal.get('inquiry_id') or focus_deal.get('deal_id') or ''
        bond_code = df.get('bond_code') or ''
        market = df.get('market') or ''
        bond_name = df.get('bond_name') or ''
        our_dir = df.get('our_direction') or 'bid'
        our_dir_cn = '我方买入 (收券 / Bid)' if our_dir == 'bid' else '我方卖出 (出券 / Ofr)'
        if our_dir == 'bid':
            bid_y, bid_v = df.get('yield_pct'), df.get('volume_wan')
            ofr_y, ofr_v = df.get('yield_pct'), df.get('volume_wan')
            highlight_side = 'ofr'
        else:
            ofr_y, ofr_v = df.get('yield_pct'), df.get('volume_wan')
            bid_y, bid_v = df.get('yield_pct'), df.get('volume_wan')
            highlight_side = 'bid'
        highlight_yield = df.get('yield_pct')
        inquiry_status = 'filled'
        settlement_raw = df.get('settlement_raw') or df.get('clearing_time') or ''
        exercise_flag = df.get('exercise_flag') or ''
        delivery_date = df.get('delivery_date') or ''
        delivery_date_cn = df.get('delivery_date_cn') or ''
        delivery_date_full_cn = df.get('delivery_date_full_cn') or ''

    is_deal = bool(dl_list) or inquiry_status in ('partial_filled', 'filled')
    is_match_pending = (not is_deal) and (inquiry_status == 'matched' or 'MATCH_CONFIRM' in intents)
    deal_list_view = [
        _format_spot_deal_info(
            d_item,
            message,
            fallback_inquiry_id=inquiry_id,
            fallback_code=bond_code,
            fallback_market=market,
            fallback_name=bond_name,
            fallback_dir=our_dir,
            es_entities=es_entities,
        )
        for d_item in dl_list
    ]
    deal_info = deal_list_view[-1] if deal_list_view else None

    batch_quotes_view = []
    for idx, q in enumerate(q_list, 1):
        qf = q.get('fields') if isinstance(q.get('fields'), dict) else {}
        q_code = qf.get('bond_code') or ''
        q_mkt = qf.get('market') or ''
        q_sec_id = qf.get('security_id') or (f'{q_code}.{q_mkt}' if (q_code and q_mkt and '.' not in str(q_code)) else q_code)
        batch_quotes_view.append({
            'item_no': idx,
            'quote_id': q.get('quote_id') or f'sq-{idx}',
            'parent_fuzzy_inquiry_id': q.get('parent_fuzzy_inquiry_id') or '',
            'security_id': q_sec_id or '',
            'bond_code': q_code,
            'market': q_mkt,
            'bond_name': qf.get('symbol') or qf.get('bond_name') or '',
            'tenor_raw': qf.get('tenor_raw') or '',
            'exercise_flag': qf.get('exercise_flag') or '',
            'yield_type': qf.get('yield_type') or 'MATURITY',
            'price_type': qf.get('price_type') or '3',
            'net_price': qf.get('net_price'),
            'full_price': qf.get('full_price'),
            'rating_raw': qf.get('rating_raw') or '',
            'quote_side': qf.get('quote_side') or '',
            'bid_yield_pct': qf.get('bid_yield_pct'),
            'bid_volume_wan': qf.get('bid_volume_wan'),
            'ofr_yield_pct': qf.get('ofr_yield_pct'),
            'ofr_volume_wan': qf.get('ofr_volume_wan'),
            'bargain_flag': qf.get('bargain_flag', '0'),
            'bid_bargain_flag': qf.get('bid_bargain_flag', '0'),
            'ofr_bargain_flag': qf.get('ofr_bargain_flag', '0'),
            'quote_divided_flag': qf.get('quote_divided_flag', 'N'),
            'bid_quote_divided_flag': qf.get('bid_quote_divided_flag', 'N'),
            'ofr_quote_divided_flag': qf.get('ofr_quote_divided_flag', 'N'),
            'oco_flag': qf.get('oco_flag', '0'),
            'private_quote': qf.get('private_quote', 'N'),
            'on_behalf_of_comp_id': qf.get('on_behalf_of_comp_id', ''),
            'valuation_cnbd': qf.get('valuation_cnbd'),
            'coupon_pct': qf.get('coupon_pct'),
            'discount_pct': qf.get('discount_pct'),
            'eligibility': qf.get('eligibility') or '',
            'broker_raw': qf.get('broker_raw') or '',
            'settlement_raw': qf.get('settlement_raw') or '',
            'clear_speed': qf.get('clear_speed') or '',
            'settl_type': qf.get('settl_type') or '',
            'settl_date': qf.get('settl_date') or '',
            'delivery_date': qf.get('delivery_date') or '',
            'delivery_date_cn': qf.get('delivery_date_cn') or '',
            'delivery_date_full_cn': qf.get('delivery_date_full_cn') or '',
        })

    active_inquiries_view = []
    for inq in cur_inqs:
        inf = inq.get('fields') if isinstance(inq.get('fields'), dict) else {}
        i_code = inf.get('bond_code') or ''
        i_mkt = inf.get('market') or ''
        i_sec_id = inf.get('security_id') or (f'{i_code}.{i_mkt}' if (i_code and i_mkt and '.' not in str(i_code)) else i_code)
        active_inquiries_view.append({
            'inquiry_id': inq.get('inquiry_id') or '',
            'parent_fuzzy_inquiry_id': inq.get('parent_fuzzy_inquiry_id') or '',
            'status': inq.get('status') or '',
            'version': inq.get('version', 1),
            'security_id': i_sec_id or '',
            'bond_code': i_code,
            'market': i_mkt,
            'bond_name': inf.get('symbol') or inf.get('bond_name') or '',
            'tenor_raw': inf.get('tenor_raw') or '',
            'our_direction': inf.get('our_direction') or '',
            'our_direction_cn': inf.get('our_direction_cn') or '',
            'side_code': inf.get('side_code') or '',
            'price_type': inf.get('price_type') or '3',
            'our_price_str': inf.get('our_price_str') or '',
            'net_price': inf.get('net_price'),
            'full_price': inf.get('full_price'),
            'yield_type': inf.get('yield_type') or 'MATURITY',
            'bargain_flag': inf.get('bargain_flag', '0'),
            'quote_divided_flag': inf.get('quote_divided_flag', 'N'),
            'oco_flag': inf.get('oco_flag', '0'),
            'private_quote': inf.get('private_quote', 'N'),
            'on_behalf_of_comp_id': inf.get('on_behalf_of_comp_id', ''),
            'bid_yield_pct': inf.get('bid_yield_pct'),
            'bid_volume_wan': inf.get('bid_volume_wan'),
            'ofr_yield_pct': inf.get('ofr_yield_pct'),
            'ofr_volume_wan': inf.get('ofr_volume_wan'),
            'highlighted_target_side': inf.get('highlighted_target_side') or '',
            'highlighted_target_yield_pct': inf.get('highlighted_target_yield_pct'),
            'filled_volume_wan': inf.get('filled_volume_wan'),
            'our_account_raw': inf.get('our_account_raw') or '',
            'settlement_raw': inf.get('settlement_raw') or '',
            'settl_type': inf.get('settl_type') or '',
            'settl_date': inf.get('settl_date') or '',
            'exercise_flag': inf.get('exercise_flag') or '',
            'delivery_date': inf.get('delivery_date') or '',
            'delivery_date_cn': inf.get('delivery_date_cn') or '',
            'delivery_date_full_cn': inf.get('delivery_date_full_cn') or '',
            'updated_message_id': inq.get('updated_message_id') or '',
        })

    # 提取本条消息涉及的所有债券上下文标签（供前端像 xunjia-agent Monitor 屏一样做消息气泡识券标签与点击聚焦过滤）
    msg_bond_contexts = []
    seen_bkeys: set[str] = set()

    def _add_bctx(sec_id_v: str, code_v: str, name_v: str, kind_v: str, ref_id: str = '') -> None:
        bkey = (sec_id_v or code_v or name_v or '').strip()
        if not bkey or bkey in seen_bkeys:
            return
        seen_bkeys.add(bkey)
        msg_bond_contexts.append({
            'bond_key': bkey,
            'security_id': sec_id_v,
            'bond_code': code_v,
            'bond_name': name_v or sec_id_v or code_v,
            'kind': kind_v,
            'ref_id': ref_id,
        })

    for d_it in deal_list_view:
        _add_bctx(d_it.get('security_id') or '', d_it.get('bond_code') or '', d_it.get('bond_name') or '', 'deal', d_it.get('deal_id') or '')
    for tid in (analysis.get('target_inquiry_ids') or []):
        if tid in all_inqs:
            inf_t = all_inqs[tid].get('fields') or {}
            c_t = inf_t.get('bond_code') or ''
            m_t = inf_t.get('market') or ''
            s_t = inf_t.get('security_id') or (f'{c_t}.{m_t}' if (c_t and m_t and '.' not in str(c_t)) else c_t)
            _add_bctx(s_t, c_t, inf_t.get('symbol') or inf_t.get('bond_name') or '', 'inquiry', str(tid))
    for q_it in batch_quotes_view:
        _add_bctx(q_it.get('security_id') or '', q_it.get('bond_code') or '', q_it.get('bond_name') or '', 'quote', q_it.get('quote_id') or '')

    send_time_ms = int(message.get('send_time_ms') or format_epoch_ms(message.get('message_time')))

    return {
        'domain': 'spot_bond',
        'message_id': message.get('message_id') or '',
        'message_time': message.get('message_time') or '',
        'send_time_ms': send_time_ms,
        'conversation_id': message.get('conversation_id') or '',
        'message_direction': message.get('message_direction') or 'sent',
        'role_label': '我方' if message.get('message_direction') != 'received' else '对手方',
        'sender_name': message.get('sender_name') or '',
        'counterparty_name': message.get('counterparty_name') or '',
        'raw_text': message.get('raw_text') or '',
        'elapsed_ms': round(elapsed_ms, 2),
        'processing_status': result.get('processing_status', 'ok'),
        'inquiry_id': inquiry_id,
        'parent_fuzzy_inquiry_id': parent_fuzzy_id,
        'intent_codes': intents,
        'intent_cn': ' / '.join(dict.fromkeys(intents_cn)),
        'primary_intent_cn': primary_intent_cn,
        'attribution_level': analysis.get('attribution_level') or 'NONE',
        'attribution_reason': analysis.get('attribution_reason') or '',
        'bond_code': bond_code,
        'market': market,
        'bond_name': bond_name,
        'our_direction': our_dir,
        'our_direction_cn': our_dir_cn,
        'bid_yield_pct': bid_y,
        'bid_volume_wan': bid_v,
        'ofr_yield_pct': ofr_y,
        'ofr_volume_wan': ofr_v,
        'highlighted_target_side': highlight_side,
        'highlighted_target_yield_pct': highlight_yield,
        'highlighted_note_cn': highlight_note,
        'inquiry_status': inquiry_status,
        'our_account_raw': our_account,
        'settlement_raw': settlement_raw,
        'exercise_flag': exercise_flag,
        'delivery_date': delivery_date,
        'delivery_date_cn': delivery_date_cn,
        'delivery_date_full_cn': delivery_date_full_cn,
        'is_deal': is_deal,
        'is_match_pending': is_match_pending,
        'deal_info': deal_info,
        'deal_list': deal_list_view,
        'message_bond_contexts': msg_bond_contexts,
        'shorthands': analysis.get('shorthand_recognitions') or [],
        'amendments': result.get('amendment_results') or [],
        'batch_quotes': [
            {
                **bq,
                'es_entity': ((es_entities or {}).get('bond_lookup') or {}).get(
                    f"{bq.get('bond_code')}.{bq.get('market')}" if bq.get('bond_code') and bq.get('market') else (bq.get('bond_code') or bq.get('bond_name') or '')
                )
                or ((es_entities or {}).get('bond_lookup') or {}).get(bq.get('bond_code') or '')
                or ((es_entities or {}).get('bond_lookup') or {}).get(bq.get('bond_name') or ''),
            }
            for bq in batch_quotes_view
        ],
        'active_inquiries': active_inquiries_view,
        'es_entities': {
            'driver': (es_entities or {}).get('driver', 'es-local-index'),
            'es_index': (es_entities or {}).get('es_index', ''),
            'count': (es_entities or {}).get('count', 0),
            'counts_by_type': (es_entities or {}).get('counts_by_type', {}),
            'slots': (es_entities or {}).get('slots', {}),
            'items': (es_entities or {}).get('items', []),
            'elapsed_ms': (es_entities or {}).get('elapsed_ms', 0.0),
        },
        'focus_bond_entity': ((es_entities or {}).get('slots') or {}).get('focus_bond'),
        'our_account_entity': ((es_entities or {}).get('slots') or {}).get('our_account'),
    }


def build_money_ui_view(message: dict, result: dict, elapsed_ms: float, *, es_entities: dict | None = None) -> dict:
    """构建资金（Money Market）专属原生结构化展示视图（严格对齐 `dify/huaxia-context.yml` 输出契约，不含现券三路接口字段）。"""
    analysis = result.get('message_analysis') or {}
    changes = result.get('changes') or []
    cur_inqs = result.get('current_results') or []
    all_state_inqs = (result.get('state') or {}).get('inquiries') or cur_inqs
    quotes = result.get('quote_results') or []
    collaterals = result.get('collateral_results') or []
    msg_items = result.get('message_items') or []
    amendments = result.get('amendment_results') or []

    raw_intents = list(result.get('message_intents') or [])
    if analysis.get('intent') and str(analysis['intent']).upper() not in {str(x).upper() for x in raw_intents}:
        raw_intents.insert(0, str(analysis['intent']).upper())
    for ch in changes:
        ev_t = str(ch.get('event_type') or '').upper()
        if ev_t and ev_t != 'NOOP' and ev_t not in {str(x).upper() for x in raw_intents}:
            raw_intents.append(ev_t)
    if not raw_intents:
        raw_intents = ['CHAT']
    if len(raw_intents) > 1:
        filtered = [it for it in raw_intents if str(it).upper() not in ('OTHER', 'NOOP')]
        if filtered:
            raw_intents = filtered

    intents_cn = list(
        dict.fromkeys(MONEY_INTENT_LABELS_CN.get(str(it).upper(), str(it)) for it in raw_intents if str(it).upper() != 'NOOP')
    ) or ['日常沟通']
    if raw_intents == ['OTHER'] and re.search(r'[?？]|多少|啥价|什么价|发哪', (message.get('raw_text') or '')):
        intents_cn = ['要素追问']
    elif raw_intents == ['OTHER'] and collaterals:
        intents_cn = ['质押债券清单']

    # 定位本轮焦点资金询价单（兼容 inquiry_id i-... 与 business_quote_id qi-... 映射）
    focus_inq = None
    target_qid = analysis.get('target_quote_id') or ''
    changed_ids = [c.get('inquiry_id') for c in changes if c.get('inquiry_id')]
    for am_item in amendments:
        if am_item.get('quote_id'):
            changed_ids.append(am_item['quote_id'])
    inq_pool = [*cur_inqs, *[x for x in all_state_inqs if x.get('inquiry_id') not in {c.get('inquiry_id') for c in cur_inqs}]]
    for cid in ([target_qid] if target_qid else []) + changed_ids:
        hit = next(
            (x for x in inq_pool if cid in (x.get('inquiry_id'), x.get('quote_id'), x.get('business_quote_id'))),
            None,
        )
        if hit is not None:
            focus_inq = hit
            break
    if focus_inq is None and cur_inqs:
        focus_inq = cur_inqs[-1]

    focus_quote = quotes[-1] if (focus_inq is None and quotes) else None
    focus_obj = focus_inq if focus_inq is not None else focus_quote
    ff = (focus_obj.get('fields') if isinstance(focus_obj, dict) and isinstance(focus_obj.get('fields'), dict) else focus_obj) or {}

    inq_id = ''
    status_code = result.get('processing_status') or 'ok'
    if focus_inq is not None:
        inq_id = focus_inq.get('inquiry_id') or ''
        status_code = focus_inq.get('status') or status_code
    elif focus_quote is not None:
        inq_id = focus_quote.get('quote_id') or ''
        status_code = 'quote_only'
    elif collaterals:
        c0 = collaterals[-1]
        inq_id = c0.get('collateral_id') or c0.get('record_id') or '验券记录'
        status_code = 'collateral_only'

    fund_dir = ff.get('funding_direction') or ''
    hx_dir = ff.get('huaxia_repo_direction') or ('正回购' if fund_dir == '借' else ('逆回购' if fund_dir == '出' else ''))
    if hx_dir and fund_dir:
        repo_dir_cn = f"{hx_dir}（本方{'融入资金 / 借' if fund_dir == '借' else '融出资金 / 出'}）"
    elif fund_dir:
        repo_dir_cn = f"本方{'融入资金 / 借' if fund_dir == '借' else '融出资金 / 出'}"
    else:
        repo_dir_cn = ''

    tenor = ff.get('tenor') or ''
    tenor_options = ff.get('tenor_options') or []
    rate_pct = ff.get('rate_pct')
    amount_wan = ff.get('amount_wan')
    amount_parts = ff.get('amount_parts_wan') or []
    min_ticket_wan = ff.get('min_ticket_wan')
    collateral_types = ff.get('collateral_types') or []
    rating_req = ff.get('rating_requirement_raw') or ''
    pricing_conds = ff.get('pricing_conditions') or []
    tags = ff.get('tags') or []

    # 补充从同会话匹配行情或当前原文提取的押券要求展示摘要（不篡改核心六要素状态）
    raw_text = (message.get('raw_text') or '').strip()
    if not collateral_types:
        col_hints = re.findall(r'(?:AAA|AA\+?)\s*(?:存单|CD|信用债?)?|(?:利率债?|存单|信用债?|国股存单|二永|次永|PPN)', raw_text, re.I)
        if col_hints:
            collateral_types = list(dict.fromkeys(col_hints))

    # 格式化会话内全部资金询价单列表（支持双单/多单并行展示）
    money_inquiries_view = []
    for idx, item in enumerate(inq_pool, 1):
        inf = item.get('fields') or {}
        f_dir = inf.get('funding_direction') or ''
        h_dir = inf.get('huaxia_repo_direction') or ('正回购' if f_dir == '借' else ('逆回购' if f_dir == '出' else ''))
        st_c = item.get('status') or 'draft'
        money_inquiries_view.append({
            'seq_no': idx,
            'inquiry_id': item.get('inquiry_id') or '',
            'version': item.get('version', 1),
            'status': st_c,
            'status_cn': MONEY_STATUS_LABELS_CN.get(st_c, st_c),
            'huaxia_repo_direction': h_dir,
            'funding_direction': f_dir,
            'tenor': inf.get('tenor') or '',
            'rate_pct': inf.get('rate_pct'),
            'amount_wan': inf.get('amount_wan'),
            'our_account_raw': inf.get('our_account_raw') or '',
            'counterparty_account_raw': inf.get('counterparty_account_raw') or '',
            'counterparty_institution_raw': inf.get('counterparty_institution_raw') or '',
            'our_trader_raw': inf.get('our_trader_raw') or '',
            'counterparty_trader_raw': inf.get('counterparty_trader_raw') or '',
            'missing_fields': [MONEY_FIELD_LABELS_CN.get(m, m) for m in (item.get('missing_fields') or [])],
            'issues': item.get('issues') or [],
        })

    # 格式化回购市场报价池
    money_quotes_view = []
    for idx, q in enumerate(quotes, 1):
        qf = q.get('fields') if isinstance(q.get('fields'), dict) else q
        q_dir = qf.get('funding_direction') or q.get('funding_direction') or ''
        money_quotes_view.append({
            'item_no': idx,
            'quote_id': q.get('quote_id') or f'mq-{idx}',
            'funding_direction': q_dir,
            'direction_cn': f"本方可{q_dir}（对手{'出资' if q_dir == '借' else '借资'}）" if q_dir in ('借', '出') else (q_dir or '行情'),
            'tenor': qf.get('tenor') or q.get('tenor') or ', '.join(qf.get('tenor_options') or q.get('tenor_options') or []),
            'rate_pct': qf.get('rate_pct') if qf.get('rate_pct') is not None else q.get('rate_pct'),
            'amount_wan': qf.get('amount_wan') if qf.get('amount_wan') is not None else q.get('amount_wan'),
            'min_ticket_wan': qf.get('min_ticket_wan') if qf.get('min_ticket_wan') is not None else q.get('min_ticket_wan'),
            'collateral_types': qf.get('collateral_types') or q.get('collateral_types') or [],
            'rating_requirement_raw': qf.get('rating_requirement_raw') or q.get('rating_requirement_raw') or '',
            'other_requirements_raw': qf.get('other_requirements_raw') or q.get('other_requirements_raw') or '',
            'evidence_text': q.get('evidence_text') or '',
        })

    # 格式化验券/对券与质押债券清单（附加模糊匹配的交易对手与本方/对手产品户识别结果）
    es_slots = (es_entities or {}).get('slots') or {}
    our_acc_ent = es_slots.get('our_account') or (es_entities or {}).get('our_account_entity')
    cp_acc_ent = es_slots.get('counterparty_account') or (es_entities or {}).get('counterparty_account_entity')
    cp_inst_ent = es_slots.get('counterparty_institution') or (es_entities or {}).get('counterparty_institution_entity')

    col_source = msg_items if any(x.get('kind') in ('COLLATERAL_REQUEST', 'COLLATERAL_RESULT', 'BOND_LIST') for x in msg_items) else collaterals
    money_collaterals_view = []
    for c_idx, c_rec in enumerate(collaterals or col_source, 1):
        kind_code = c_rec.get('kind') or 'COLLATERAL'
        bonds_out = []
        for b in (c_rec.get('bond_items') or []):
            b_es = b.get('es_entity')
            b_code_val = b.get('bond_code') or ''
            b_mkt_val = b.get('market') or ''
            if not b_es and es_entities:
                blook = es_entities.get('bond_lookup') or {}
                comb_k = f'{b_code_val}.{b_mkt_val}' if (b_code_val and b_mkt_val and '.' not in b_code_val) else b_code_val
                b_es = blook.get(comb_k) or blook.get(b_code_val) or blook.get(b.get('bond_name_raw') or '')
            if b_es and not b_mkt_val and '.' in (b_es.get('code') or ''):
                b_mkt_val = b_es['code'].rsplit('.', 1)[1]
            bonds_out.append({
                'bond_code': b_code_val,
                'market': b_mkt_val,
                'bond_name_raw': b.get('bond_name_raw') or ((b_es or {}).get('short_name') or ''),
                'eligibility': b.get('eligibility') or '待核验',
                'discount_raw': b.get('discount_raw') or (f"{b['discount_ratio']*100:g}%" if isinstance(b.get('discount_ratio'), (int, float)) else ''),
                'discount_ratio': b.get('discount_ratio'),
                'face_amount_wan': b.get('face_amount_wan'),
                'rating': b.get('rating') or '',
                'reason_raw': b.get('reason_raw') or '',
                'es_entity': b_es,
            })
        money_collaterals_view.append({
            'item_no': c_idx,
            'kind': kind_code,
            'kind_cn': MONEY_INTENT_LABELS_CN.get(kind_code, kind_code),
            'extraction_status': c_rec.get('extraction_status') or 'parsed',
            'tenor': c_rec.get('tenor') or tenor,
            'borrower_account_raw': c_rec.get('borrower_account_raw') or (ff.get('our_account_raw') if fund_dir == '借' else ff.get('counterparty_account_raw')) or '',
            'lender_account_raw': c_rec.get('lender_account_raw') or (ff.get('our_account_raw') if fund_dir == '出' else ff.get('counterparty_account_raw')) or '',
            'our_account_raw': ff.get('our_account_raw') or '',
            'our_account_entity': our_acc_ent,
            'counterparty_account_raw': ff.get('counterparty_account_raw') or '',
            'counterparty_account_entity': cp_acc_ent,
            'counterparty_institution_raw': ff.get('counterparty_institution_raw') or message.get('counterparty_name') or '',
            'counterparty_institution_entity': cp_inst_ent,
            'evidence_text': c_rec.get('evidence_text') or '',
            'bond_items': bonds_out,
        })

    # 格式化资金独立成交要素列表（rd-...，附加模糊匹配的交易对手机构与本方/对手产品户识别结果）
    repo_deals_view = []
    all_state_deals = ((result.get('state') or {}).get('deals') or [])
    cur_turn_deals = [d for d in (result.get('deal_results') or []) if isinstance(d, dict)]
    deals_for_view = cur_turn_deals if cur_turn_deals else [d for d in all_state_deals if isinstance(d, dict) and d.get('status') == 'confirmed']
    col_bond_entities = [b['es_entity'] for c in money_collaterals_view for b in c['bond_items'] if b.get('es_entity')]
    for d_idx, d_rec in enumerate(deals_for_view, 1):
        df = d_rec.get('fields') or {}
        d_fdir = df.get('funding_direction') or ''
        d_hdir = df.get('huaxia_repo_direction') or ('正回购' if d_fdir == '借' else ('逆回购' if d_fdir == '出' else ''))
        repo_deals_view.append({
            'seq_no': d_idx,
            'deal_id': d_rec.get('deal_id') or '',
            'inquiry_id': d_rec.get('inquiry_id') or '',
            'version': d_rec.get('version', 1),
            'status': d_rec.get('status') or 'confirmed',
            'is_current_turn': d_rec in cur_turn_deals,
            'confirmation_stage': d_rec.get('confirmation_stage') or 'terms_confirmed',
            'huaxia_repo_direction': d_hdir,
            'funding_direction': d_fdir,
            'tenor': df.get('tenor') or '',
            'rate_pct': df.get('rate_pct'),
            'amount_wan': df.get('amount_wan'),
            'settlement_speed': df.get('settlement_speed') or 'T+0',
            'collateral_summary': df.get('collateral_summary') or '',
            'our_account_raw': df.get('our_account_raw') or '',
            'our_account_entity': our_acc_ent,
            'counterparty_account_raw': df.get('counterparty_account_raw') or '',
            'counterparty_account_entity': cp_acc_ent,
            'counterparty_institution_raw': df.get('counterparty_institution_raw') or message.get('counterparty_name') or '',
            'counterparty_institution_entity': cp_inst_ent,
            'collateral_bond_entities': col_bond_entities,
        })

    # 格式化要素修改记录（统一提取新旧值对照）
    money_amendments_view = []
    for am in amendments:
        ops = []
        for op in (am.get('operations') or []):
            fld = op.get('field') or ''
            ops.append({
                'field': fld,
                'field_cn': MONEY_FIELD_LABELS_CN.get(fld, fld),
                'op_type': op.get('op_type') or op.get('operation') or 'replace',
                'old_value': op.get('old_value') if 'old_value' in op else op.get('previous_value'),
                'new_value': op.get('new_value') if 'new_value' in op else op.get('candidate_value'),
                'delta': op.get('delta'),
            })
        if not ops and isinstance(am.get('changed_fields'), dict):
            for fk, fv in am['changed_fields'].items():
                if isinstance(fv, dict):
                    ops.append({
                        'field': fk,
                        'field_cn': MONEY_FIELD_LABELS_CN.get(fk, fk),
                        'op_type': 'replace',
                        'old_value': fv.get('old'),
                        'new_value': fv.get('new'),
                        'delta': None,
                    })
        money_amendments_view.append({
            'target_id': am.get('target_quote_id') or am.get('inquiry_id') or inq_id,
            'version': am.get('version') or 1,
            'summary': am.get('summary') or '',
            'operations': ops,
        })
    # 若 changes 中有 update 但未进入 amendment_results，也补充展示确保每次修改清晰可见
    if not money_amendments_view:
        for ch in changes:
            if ch.get('event_type') == 'update' and isinstance(ch.get('changed_fields'), dict) and ch['changed_fields']:
                ops = [
                    {
                        'field': fk,
                        'field_cn': MONEY_FIELD_LABELS_CN.get(fk, fk),
                        'op_type': 'replace',
                        'old_value': fv.get('old') if isinstance(fv, dict) else None,
                        'new_value': fv.get('new') if isinstance(fv, dict) else fv,
                        'delta': None,
                    }
                    for fk, fv in ch['changed_fields'].items()
                    if fk != 'issues'
                ]
                if ops:
                    money_amendments_view.append({
                        'target_id': ch.get('inquiry_id') or inq_id,
                        'version': ch.get('version') or 1,
                        'summary': '同会话上下文要素更新',
                        'operations': ops,
                    })

    summary_badge = ''
    if tenor or rate_pct is not None or amount_wan is not None:
        parts = [p for p in [hx_dir or fund_dir, tenor, f'{rate_pct}%' if rate_pct is not None else '', f'{amount_wan:g}万' if isinstance(amount_wan, (int, float)) else ''] if p]
        summary_badge = ' '.join(parts)
    elif money_collaterals_view:
        total_bonds = sum(len(c['bond_items']) for c in money_collaterals_view)
        summary_badge = f'验券/债券清单 ({total_bonds}只)' if total_bonds else '验券请求'
    elif money_quotes_view:
        summary_badge = f'市场行情 ({len(money_quotes_view)}条)'

    issues_out = list(result.get('issues') or [])
    if focus_inq and focus_inq.get('issues'):
        for iss in focus_inq['issues']:
            if iss not in issues_out:
                issues_out.append(iss)
    pending_q = (result.get('state') or {}).get('pending_question')

    send_time_ms = int(message.get('send_time_ms') or format_epoch_ms(message.get('message_time')))

    return {
        'domain': 'money_market',
        'message_id': message.get('message_id') or '',
        'message_time': message.get('message_time') or '',
        'send_time_ms': send_time_ms,
        'conversation_id': message.get('conversation_id') or '',
        'message_direction': message.get('message_direction') or 'sent',
        'role_label': '我方' if message.get('message_direction') != 'received' else '对手方',
        'sender_name': message.get('sender_name') or '',
        'counterparty_name': message.get('counterparty_name') or '',
        'raw_text': raw_text,
        'elapsed_ms': round(elapsed_ms, 2),
        'processing_status': result.get('processing_status', 'ok'),
        'inquiry_id': inq_id,
        'inquiry_status': status_code,
        'inquiry_status_cn': MONEY_STATUS_LABELS_CN.get(status_code, status_code),
        'intent_codes': [str(x) for x in raw_intents],
        'intent_cn': ' / '.join(intents_cn),
        'primary_intent_cn': intents_cn[0],
        'summary_badge': summary_badge,
        # 资金专属核心结构化要素
        'huaxia_repo_direction': hx_dir,
        'funding_direction': fund_dir,
        'repo_direction_cn': repo_dir_cn,
        'tenor': tenor,
        'tenor_options': tenor_options,
        'rate_pct': rate_pct,
        'pricing_conditions': pricing_conds,
        'amount_wan': amount_wan,
        'amount_parts_wan': amount_parts,
        'min_ticket_wan': min_ticket_wan,
        'collateral_types': collateral_types,
        'rating_requirement_raw': rating_req,
        'our_account_raw': ff.get('our_account_raw') or '',
        'counterparty_account_raw': ff.get('counterparty_account_raw') or '',
        'counterparty_institution_raw': ff.get('counterparty_institution_raw') or '',
        'our_trader_raw': ff.get('our_trader_raw') or '',
        'counterparty_trader_raw': ff.get('counterparty_trader_raw') or '',
        'custody_market': ff.get('custody_market') or '',
        'tags': tags,
        'other_requirements_raw': ff.get('other_requirements_raw') or '',
        'missing_fields': [MONEY_FIELD_LABELS_CN.get(m, m) for m in ((focus_inq or {}).get('missing_fields') or [])],
        'pending_question': pending_q,
        'issues': issues_out,
        'money_inquiries': money_inquiries_view,
        'money_quotes': money_quotes_view,
        'money_collaterals': money_collaterals_view,
        'money_amendments': money_amendments_view,
        'repo_deals': repo_deals_view,
        'fuzzy_recognitions': result.get('fuzzy_entity_recognitions') or {},
        'our_account_entity': our_acc_ent,
        'counterparty_account_entity': cp_acc_ent,
        'counterparty_institution_entity': cp_inst_ent,
        'es_entities': {
            'driver': (es_entities or {}).get('driver', 'es-local-index'),
            'es_index': (es_entities or {}).get('es_index', ''),
            'count': (es_entities or {}).get('count', 0),
            'counts_by_type': (es_entities or {}).get('counts_by_type', {}),
            'slots': (es_entities or {}).get('slots', {}),
            'items': (es_entities or {}).get('items', []),
            'elapsed_ms': (es_entities or {}).get('elapsed_ms', 0.0),
        },
        # 资金没有现券三路推送与现券专属字段，保持空安全值以防通用日志读取报错
        'bond_name': summary_badge,
        'is_deal': False,
        'is_match_pending': False,
        'deal_info': None,
        'batch_quotes': [],
        'amendments': money_amendments_view,
    }


class ThreeRouteDownstreamPusher:
    """【现券三路 + 可选资金出站】事务级 Outbox 下游推送器（支持持久化退避重试、HMAC 报文签名与死信手工重推）。

    业务域隔离契约：
    - 现券（spot_bond）对应三路独立接口：① 询价接口 (`inquiry`) / ② 成交接口 (`deal`) / ③ 批量报价接口 (`batch_quote`)；
    - 资金（money_market）严格不触发上述现券三路接口；仅当显式配置 `money_result_url` (`DOWNSTREAM_MONEY_URL`) 时，
      才向独立的 `money_result` (`huaxia.results.v1`) 路由投递。
    """

    def __init__(
        self,
        *,
        inquiry_url: str | None = None,
        deal_url: str | None = None,
        batch_quote_url: str | None = None,
        money_result_url: str | None = None,
        api_key: str | None = None,
        signing_secret: str | None = None,
        timeout: int = 10,
        max_attempts: int = 8,
        retry_base_ms: int = 1500,
        ca_file: str | None = None,
        db_store: UnifiedRelationalStore | None = None,
        on_retry_queued=None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.urls = {
            'inquiry': validate_outbound_http_url(inquiry_url, allow_empty=True) or None,
            'deal': validate_outbound_http_url(deal_url, allow_empty=True) or None,
            'batch_quote': validate_outbound_http_url(batch_quote_url, allow_empty=True) or None,
        }
        self.money_result_url = validate_outbound_http_url(money_result_url, allow_empty=True) or None
        self.api_key = (api_key or 'huaxia-downstream-token').strip()
        self.signing_secret = (signing_secret or '').strip() or None
        self.timeout = int(timeout)
        self.max_attempts = max(1, int(max_attempts))
        self.retry_base_ms = max(100, int(retry_base_ms))
        self.ca_file = (ca_file or '').strip() or None
        self.db_store = db_store
        self.on_retry_queued = on_retry_queued
        self.logger = logger or logging.getLogger('huaxia.msg_receiver')
        self._local = threading.local()
        self._audit_lock = threading.Lock()
        self._audit_log: deque[dict] = deque(maxlen=1000)
        self._stats = Counter()

    def _resolve_route_url(self, route: str) -> str | None:
        if route == 'money_result':
            return self.money_result_url
        return self.urls.get(route)

    def all_endpoints(self) -> dict[str, str | None]:
        out = dict(self.urls)
        if self.money_result_url is not None:
            out['money_result'] = self.money_result_url
        return out

    def update_endpoints(
        self,
        *,
        inquiry_url: str | None = None,
        deal_url: str | None = None,
        batch_quote_url: str | None = None,
        money_result_url: str | None = None,
    ) -> dict:
        val_inq = validate_outbound_http_url(inquiry_url, allow_empty=True) if inquiry_url is not None else None
        val_deal = validate_outbound_http_url(deal_url, allow_empty=True) if deal_url is not None else None
        val_bq = validate_outbound_http_url(batch_quote_url, allow_empty=True) if batch_quote_url is not None else None
        val_mm = validate_outbound_http_url(money_result_url, allow_empty=True) if money_result_url is not None else None
        if inquiry_url is not None:
            self.urls['inquiry'] = val_inq or None
        if deal_url is not None:
            self.urls['deal'] = val_deal or None
        if batch_quote_url is not None:
            self.urls['batch_quote'] = val_bq or None
        if money_result_url is not None:
            self.money_result_url = val_mm or None
        return self.all_endpoints()

    def _opener(self):
        op = getattr(self._local, 'opener', None)
        if op is None:
            ctx = ssl.create_default_context(cafile=self.ca_file)
            op = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                NoRedirectHandler(),
                urllib.request.HTTPSHandler(context=ctx),
            )
            self._local.opener = op
        return op

    def _make_delivery_id(
        self,
        route: str,
        session_id: str,
        message_id: str,
        *,
        session_epoch: str | None = None,
        item_key: str | None = None,
    ) -> str:
        raw = f'huaxia.{route}.v1|{session_id}|{message_id}'
        if session_epoch:
            raw += f'|ep:{session_epoch}'
        if item_key:
            raw += f'|it:{item_key}'
        return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:32]

    def build_route_payloads(
        self,
        domain: str,
        session_id: str,
        message: dict,
        result: dict,
        ui_view: dict,
        *,
        session_epoch: str | None = None,
    ) -> list[tuple[str, dict]]:
        """根据单条消息解析产出判定触发的下游路由：
        - 现券（spot_bond）：触发三路接口（inquiry / deal / batch_quote）；
        - 资金（money_market）：严格不触发任何现券三路接口；仅当显式配置 `money_result_url` 时触发独立 `money_result` 路由。
        """
        if result.get('processing_status') == 'security_blocked':
            return []
        if domain == 'money_market':
            if not self.money_result_url:
                return []
            mid = message.get('message_id') or ''
            now_s = utc_now_iso()
            did = self._make_delivery_id('money_result', session_id, mid, session_epoch=session_epoch)
            public_res = {k: v for k, v in result.items() if k != 'state'}
            return [(
                'money_result',
                {
                    'protocol': 'huaxia.results.v1',
                    'delivery_id': did,
                    'route': 'money_result',
                    'route_cn': '资金解析结果接口',
                    'domain': 'money_market',
                    'session_id': session_id,
                    'message_id': mid,
                    'pushed_at': now_s,
                    'inquiry_id': ui_view.get('inquiry_id') or '',
                    'inquiry_status': ui_view.get('inquiry_status') or '',
                    'intent_codes': ui_view.get('intent_codes') or [],
                    'result': public_res,
                },
            )]
        if domain != 'spot_bond':
            return []

        mid = message.get('message_id') or ''
        now_s = utc_now_iso()
        routes_to_push: list[tuple[str, dict]] = []

        analysis = result.get('message_analysis') if isinstance(result.get('message_analysis'), dict) else {}
        intents = result.get('message_intents') or []
        q_list = [q for q in (result.get('quote_results') or []) if isinstance(q, dict)]
        dl_list = [d for d in (result.get('deal_results') or []) if isinstance(d, dict)]
        t_inqs = analysis.get('target_inquiry_ids') or []
        t_fzs = analysis.get('target_fuzzy_inquiry_ids') or []

        # 路由 3：批量报价接口
        if len(q_list) >= 2 or (len(q_list) == 1 and message.get('message_direction') == 'received'):
            did = self._make_delivery_id('batch_quote', session_id, mid, session_epoch=session_epoch)
            routes_to_push.append((
                'batch_quote',
                {
                    'protocol': 'huaxia.downstream.batch_quote.v1',
                    'delivery_id': did,
                    'route': 'batch_quote',
                    'route_cn': '批量报价接口',
                    'domain': domain,
                    'session_id': session_id,
                    'message_id': mid,
                    'pushed_at': now_s,
                    'quote_count': len(ui_view['batch_quotes']),
                    'parent_fuzzy_inquiry_id': ui_view.get('parent_fuzzy_inquiry_id') or None,
                    'quotes': ui_view['batch_quotes'],
                },
            ))

        # 路由 1：询价接口（支持单消息命中多笔目标询价时逐笔独立推送，单笔保持 100% 原 delivery_id 与报文契约）
        inquiry_intents = {'NEW_INQUIRY', 'FUZZY_INQUIRY', 'COUNTER_QUOTE', 'MODIFY', 'SUPPLEMENT', 'MATCH_CONFIRM', 'CANCEL'}
        if (t_inqs or t_fzs) and (set(intents) & inquiry_intents):
            if 'DEAL_REPORT' not in intents:
                cur_inqs = [x for x in (result.get('current_results') or []) if isinstance(x, dict)]
                final_inqs = [x for x in (result.get('final_results') or []) if isinstance(x, dict)]
                all_inqs = {x.get('inquiry_id'): x for x in [*cur_inqs, *final_inqs] if x.get('inquiry_id')}
                matched_inqs = [all_inqs[tid] for tid in dict.fromkeys(t_inqs) if tid in all_inqs]
                if len(matched_inqs) > 1:
                    all_amends = ui_view.get('amendments') or []
                    for idx, inq_obj in enumerate(matched_inqs):
                        inq_sum = _format_spot_inquiry_summary(inq_obj)
                        iid = inq_sum['inquiry_id']
                        did = self._make_delivery_id(
                            'inquiry',
                            session_id,
                            mid,
                            session_epoch=session_epoch,
                            item_key=str(iid or idx),
                        )
                        inq_amends = [
                            am for am in all_amends
                            if isinstance(am, dict) and (not am.get('inquiry_id') or am.get('inquiry_id') == iid)
                        ]
                        routes_to_push.append((
                            'inquiry',
                            {
                                'protocol': 'huaxia.downstream.inquiry.v1',
                                'delivery_id': did,
                                'route': 'inquiry',
                                'route_cn': '实时询价接口',
                                'domain': domain,
                                'session_id': session_id,
                                'message_id': mid,
                                'pushed_at': now_s,
                                'inquiry_id': iid,
                                'parent_fuzzy_inquiry_id': inq_sum['parent_fuzzy_inquiry_id'] or None,
                                'inquiry_status': inq_sum['inquiry_status'],
                                'intent_codes': ui_view['intent_codes'],
                                'intent_cn': ui_view['intent_cn'],
                                'bond_code': inq_sum['bond_code'],
                                'market': inq_sum['market'],
                                'bond_name': inq_sum['bond_name'],
                                'our_direction': inq_sum['our_direction'],
                                'our_direction_cn': inq_sum['our_direction_cn'],
                                'bid_yield_pct': inq_sum['bid_yield_pct'],
                                'bid_volume_wan': inq_sum['bid_volume_wan'],
                                'ofr_yield_pct': inq_sum['ofr_yield_pct'],
                                'ofr_volume_wan': inq_sum['ofr_volume_wan'],
                                'highlighted_target_side': inq_sum['highlighted_target_side'],
                                'highlighted_target_yield_pct': inq_sum['highlighted_target_yield_pct'],
                                'highlighted_note_cn': inq_sum['highlighted_note_cn'],
                                'our_account_raw': inq_sum['our_account_raw'],
                                'settlement_raw': inq_sum['settlement_raw'],
                                'exercise_flag': inq_sum['exercise_flag'],
                                'delivery_date': inq_sum['delivery_date'],
                                'delivery_date_cn': inq_sum['delivery_date_cn'],
                                'delivery_date_full_cn': inq_sum['delivery_date_full_cn'],
                                'shorthands': ui_view['shorthands'],
                                'amendments': inq_amends,
                            },
                        ))
                else:
                    did = self._make_delivery_id('inquiry', session_id, mid, session_epoch=session_epoch)
                    routes_to_push.append((
                        'inquiry',
                        {
                            'protocol': 'huaxia.downstream.inquiry.v1',
                            'delivery_id': did,
                            'route': 'inquiry',
                            'route_cn': '实时询价接口',
                            'domain': domain,
                            'session_id': session_id,
                            'message_id': mid,
                            'pushed_at': now_s,
                            'inquiry_id': ui_view['inquiry_id'],
                            'parent_fuzzy_inquiry_id': ui_view.get('parent_fuzzy_inquiry_id') or None,
                            'inquiry_status': ui_view['inquiry_status'],
                            'intent_codes': ui_view['intent_codes'],
                            'intent_cn': ui_view['intent_cn'],
                            'bond_code': ui_view['bond_code'],
                            'market': ui_view['market'],
                            'bond_name': ui_view['bond_name'],
                            'our_direction': ui_view['our_direction'],
                            'our_direction_cn': ui_view['our_direction_cn'],
                            'bid_yield_pct': ui_view['bid_yield_pct'],
                            'bid_volume_wan': ui_view['bid_volume_wan'],
                            'ofr_yield_pct': ui_view['ofr_yield_pct'],
                            'ofr_volume_wan': ui_view['ofr_volume_wan'],
                            'highlighted_target_side': ui_view['highlighted_target_side'],
                            'highlighted_target_yield_pct': ui_view['highlighted_target_yield_pct'],
                            'highlighted_note_cn': ui_view['highlighted_note_cn'],
                            'our_account_raw': ui_view['our_account_raw'],
                            'settlement_raw': ui_view['settlement_raw'],
                            'exercise_flag': ui_view.get('exercise_flag', ''),
                            'delivery_date': ui_view.get('delivery_date', ''),
                            'delivery_date_cn': ui_view.get('delivery_date_cn', ''),
                            'delivery_date_full_cn': ui_view.get('delivery_date_full_cn', ''),
                            'shorthands': ui_view['shorthands'],
                            'amendments': ui_view['amendments'],
                        },
                    ))

        # 路由 2：成交接口（支持单消息含多笔成交单时逐笔独立推送，单笔保持 100% 原 delivery_id 与报文契约）
        if dl_list and ui_view.get('deal_info'):
            if len(dl_list) > 1:
                deal_infos = [
                    _format_spot_deal_info(
                        d_obj,
                        message,
                        fallback_inquiry_id=ui_view.get('inquiry_id') or '',
                        fallback_code=ui_view.get('bond_code') or '',
                        fallback_market=ui_view.get('market') or '',
                        fallback_name=ui_view.get('bond_name') or '',
                        fallback_dir=ui_view.get('our_direction') or '',
                    )
                    for d_obj in dl_list
                ]
            else:
                deal_infos = [ui_view['deal_info']]

            for idx, d_info in enumerate(deal_infos):
                item_k = str(d_info['deal_id'] or idx) if len(deal_infos) > 1 else None
                did = self._make_delivery_id('deal', session_id, mid, session_epoch=session_epoch, item_key=item_k)
                routes_to_push.append((
                    'deal',
                    {
                        'protocol': 'huaxia.downstream.deal.v1',
                        'delivery_id': did,
                        'route': 'deal',
                        'route_cn': '成交要素接口',
                        'domain': domain,
                        'session_id': session_id,
                        'message_id': mid,
                        'pushed_at': now_s,
                        'deal_id': d_info['deal_id'],
                        'inquiry_id': d_info['inquiry_id'],
                        'confirmation_stage': d_info['confirmation_stage'],
                        'confirmation_stage_cn': d_info['confirmation_stage_cn'],
                        'bond_code': d_info['bond_code'],
                        'market': d_info['market'],
                        'bond_name': d_info['bond_name'],
                        'yield_pct': d_info['yield_pct'],
                        'net_price': d_info['net_price'],
                        'volume_wan': d_info['volume_wan'],
                        'deal_five_elements': {
                            'remaining_tenor': d_info['remaining_tenor'],
                            'exercise_flag': d_info['exercise_flag'],
                            'is_exercise': d_info['is_exercise'],
                            'our_direction': d_info['our_direction'],
                            'our_direction_cn': d_info['our_direction_cn'],
                            'counterparty': d_info['counterparty'],
                            'clearing_time': d_info['clearing_time'],
                            'delivery_date': d_info.get('delivery_date', ''),
                            'delivery_date_cn': d_info.get('delivery_date_cn', ''),
                            'delivery_date_full_cn': d_info.get('delivery_date_full_cn', ''),
                        },
                        'all_deals_in_message': dl_list,
                    },
                ))

        return routes_to_push

    def _execute_http_delivery(
        self,
        route: str,
        target_url: str,
        payload: dict,
        *,
        prior_attempts: int = 0,
        inline_retries: int = 2,
    ) -> tuple[str, int | None, dict | None, str | None, int, float, int]:
        """执行 HTTP POST 投递，返回 (status, http_code, ack_body, err_msg, total_attempts, elapsed_ms, next_retry_at_ms)。"""
        t0 = time.perf_counter()
        body_bytes = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
        http_code: int | None = None
        ack_body: dict | None = None
        err_msg: str | None = None
        status = 'failed'
        transient = False
        attempts_used = int(prior_attempts)

        for local_try in range(1, max(1, int(inline_retries)) + 1):
            attempts_used += 1
            hdrs = {
                'Authorization': f'Bearer {self.api_key}',
                'Content-Type': 'application/json; charset=utf-8',
                'Idempotency-Key': payload['delivery_id'],
                'X-Huaxia-Route': route,
            }
            if self.signing_secret:
                ts_hdr, sig_hdr = sign_webhook_payload(self.signing_secret, body_bytes)
                hdrs['X-Huaxia-Timestamp'] = ts_hdr
                hdrs['X-Huaxia-Signature'] = sig_hdr
            req = urllib.request.Request(target_url, data=body_bytes, headers=hdrs, method='POST')
            try:
                with self._opener().open(req, timeout=self.timeout) as resp:
                    http_code = resp.status
                    raw_resp = resp.read(1024 * 1024)
                    ack_body = json.loads(raw_resp.decode('utf-8')) if raw_resp else {'accepted': True}
                    status = 'delivered'
                    err_msg = None
                    transient = False
                    break
            except urllib.error.HTTPError as he:
                http_code = he.code
                err_msg = f'HTTP_{he.code}'
                transient = he.code >= 500 or he.code in (408, 429)
                status = 'failed'
                if not transient or local_try >= inline_retries:
                    break
                time.sleep(0.15)
            except Exception as exc:
                err_msg = f'{type(exc).__name__}:{exc}'
                transient = True
                status = 'failed'
                if local_try >= inline_retries:
                    break
                time.sleep(0.15)

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        next_retry_ms = 0
        if status != 'delivered' and self.db_store is not None:
            if transient and attempts_used < self.max_attempts:
                status = 'retry_pending'
                backoff_ms = min(300_000, self.retry_base_ms * (2 ** max(0, attempts_used - 1)))
                next_retry_ms = epoch_ms_now() + backoff_ms
            else:
                status = 'dead_letter'
        return status, http_code, ack_body, err_msg, attempts_used, elapsed_ms, next_retry_ms

    def push_for_message(
        self,
        domain: str,
        session_id: str,
        message: dict,
        result: dict,
        ui_view: dict,
        *,
        session_epoch: str | None = None,
        turn_no: int = 0,
        route_payloads: list[tuple[str, dict]] | None = None,
    ) -> list[dict]:
        deliveries = []
        items = (
            route_payloads
            if route_payloads is not None
            else self.build_route_payloads(domain, session_id, message, result, ui_view, session_epoch=session_epoch)
        )
        queued_retry = False
        for route, payload in items:
            target_url = self._resolve_route_url(route)
            if target_url:
                status, http_code, ack_body, err_msg, attempts_used, elapsed_ms, next_retry_ms = self._execute_http_delivery(
                    route,
                    target_url,
                    payload,
                    prior_attempts=0,
                    inline_retries=2,
                )
            else:
                status = 'recorded_dry_run'
                http_code = None
                ack_body = None
                err_msg = None
                attempts_used = 0
                elapsed_ms = 0.0
                next_retry_ms = 0

            rec = {
                'delivery_id': payload['delivery_id'],
                'route': route,
                'route_cn': payload.get('route_cn', route),
                'domain': domain,
                'session_id': session_id,
                'session_epoch': session_epoch or '',
                'turn_no': turn_no,
                'message_id': message['message_id'],
                'raw_target_url': target_url or '',
                'target_url': target_url or '(未配置外部URL，已生成标准报文记入数据库 Outbox 审计队列)',
                'status': status,
                'http_status': http_code,
                'attempts': attempts_used,
                'max_attempts': self.max_attempts,
                'error': err_msg,
                'elapsed_ms': elapsed_ms,
                'pushed_at': payload['pushed_at'],
                'payload': payload,
                'ack': ack_body,
            }
            if self.db_store is not None:
                self.db_store.save_outbox_record(rec, next_retry_at_ms=next_retry_ms, max_attempts=self.max_attempts)
            if status == 'retry_pending':
                queued_retry = True
            public_rec = {k: v for k, v in rec.items() if k != 'raw_target_url'}
            deliveries.append(public_rec)
            with self._audit_lock:
                self._audit_log.appendleft(public_rec)
                self._stats[f'{route}:{status}'] += 1
                self._stats['total'] += 1
            log_fn = self.logger.warning if status in ('failed', 'retry_pending', 'dead_letter') else self.logger.info
            log_fn(
                '[DELIVER] route=%s status=%s session=%s message_id=%s delivery_id=%s http=%s attempts=%d elapsed_ms=%.2f url=%s err=%s',
                route,
                status,
                session_id,
                message['message_id'],
                payload['delivery_id'][:16],
                http_code,
                attempts_used,
                elapsed_ms,
                target_url or 'dry-run',
                err_msg or '-',
            )
        if queued_retry and callable(self.on_retry_queued):
            self.on_retry_queued()
        return deliveries

    def deliver_outbox_item(self, item: dict) -> dict:
        """供后台 Outbox 退避重试线程或手工重推接口对单条 Outbox 记录执行投递（保持 payload 零篡改）。"""
        route = item['route']
        target_url = item.get('raw_target_url') or self._resolve_route_url(route) or ''
        payload = item['payload']
        now_pushed = utc_now_iso()
        prior_attempts = int(item.get('attempts') or 0)
        if not target_url:
            rec = {
                **item,
                'raw_target_url': '',
                'target_url': '(未配置外部URL，仍处于 dry-run 待绑定状态)',
                'status': 'recorded_dry_run',
                'pushed_at': now_pushed,
                'payload': payload,
            }
            if self.db_store is not None:
                self.db_store.save_outbox_record(rec, next_retry_at_ms=0, max_attempts=self.max_attempts)
            return {k: v for k, v in rec.items() if k != 'raw_target_url'}

        status, http_code, ack_body, err_msg, attempts_used, elapsed_ms, next_retry_ms = self._execute_http_delivery(
            route,
            target_url,
            payload,
            prior_attempts=prior_attempts,
            inline_retries=1,
        )
        rec = {
            **item,
            'raw_target_url': target_url,
            'target_url': target_url,
            'status': status,
            'http_status': http_code,
            'attempts': attempts_used,
            'max_attempts': self.max_attempts,
            'error': err_msg,
            'elapsed_ms': elapsed_ms,
            'pushed_at': now_pushed,
            'payload': payload,
            'ack': ack_body,
        }
        if self.db_store is not None:
            self.db_store.save_outbox_record(rec, next_retry_at_ms=next_retry_ms, max_attempts=self.max_attempts)
        public_rec = {k: v for k, v in rec.items() if k != 'raw_target_url'}
        with self._audit_lock:
            self._audit_log.appendleft(public_rec)
            self._stats[f'{route}:{status}'] += 1
        return public_rec

    def retry_delivery_by_id(self, delivery_id: str) -> dict | None:
        """手工触发死信/失败/DryRun 投递单重推 (`POST /v1/deliveries/{delivery_id}/retry`)。"""
        if self.db_store is not None:
            existing = self.db_store.get_outbox_delivery(delivery_id)
            if existing is None:
                return None
            eff_url = self._resolve_route_url(existing['route']) or existing.get('raw_target_url') or ''
            # 手工重推时若此前已耗尽死信上限，重置 attempts=0 重新给予完整尝试配额
            if int(existing.get('attempts') or 0) >= self.max_attempts:
                existing['attempts'] = 0
            marked = self.db_store.mark_outbox_for_manual_retry(delivery_id, override_url=eff_url)
            if marked is None:
                return None
            marked['attempts'] = existing['attempts']
            return self.deliver_outbox_item(marked)

        with self._audit_lock:
            found = next((dict(x) for x in self._audit_log if x['delivery_id'] == delivery_id), None)
        if found is None:
            return None
        found['raw_target_url'] = self._resolve_route_url(found['route']) or ''
        return self.deliver_outbox_item(found)

    def list_deliveries(
        self,
        route: str | None = None,
        session_id: str | None = None,
        limit: int = 100,
        *,
        domain: str | None = None,
        status: str | None = None,
        offset: int = 0,
    ) -> list[dict]:
        if self.db_store is not None:
            return self.db_store.list_outbox_deliveries(
                route=route,
                session_id=session_id,
                domain=domain,
                status=status,
                limit=limit,
                offset=offset,
            )
        with self._audit_lock:
            items = list(self._audit_log)
        if route:
            items = [x for x in items if x['route'] == route]
        if session_id:
            items = [x for x in items if x['session_id'] == session_id]
        if domain:
            items = [x for x in items if x.get('domain') == domain]
        if status:
            items = [x for x in items if x.get('status') == status]
        off = max(0, int(offset))
        lim = max(1, min(int(limit), 500))
        return items[off : off + lim]

    def stats_snapshot(self) -> dict:
        if self.db_store is not None:
            return {'endpoints': self.all_endpoints(), 'counts': self.db_store.outbox_counts_snapshot()}
        with self._audit_lock:
            return {'endpoints': self.all_endpoints(), 'counts': dict(self._stats)}


def _normalize_mode(mode: str | None, fallback: str = 'auto') -> str:
    m = (mode or '').strip().lower()
    if m == 'local':
        return 'dsl'
    if m in ('auto', 'dify', 'dsl'):
        return m
    return fallback


def _resolve_entity_index_schema_path(root: Path = ROOT) -> Path:
    primary = root / 'deploy' / 'intranet' / 'runtime' / 'entity_index.json'
    if primary.is_file():
        return primary
    fallback = root / 'runtime' / 'entity_index.json'
    if fallback.is_file():
        return fallback
    return primary


class SessionEngineHub:
    """会话级并发调度、双场景独立 Dify 工作流路由与上下文状态中心（不同会话并行、同会话严格串行）。"""

    def __init__(
        self,
        *,
        engine_mode: str = 'auto',
        spot_mode: str | None = None,
        spot_dify_url: str | None = None,
        spot_dify_key: str | None = None,
        spot_workflow_name: str | None = None,
        spot_dsl_path: str | Path | None = None,
        spot_timeout: int = 120,
        money_mode: str | None = None,
        money_dify_url: str | None = None,
        money_dify_key: str | None = None,
        money_workflow_name: str | None = None,
        money_dsl_path: str | Path | None = None,
        money_timeout: int = 120,
        ca_file: str | None = None,
        env_file_path: Path | None = None,
        max_workers: int = 8,
        max_sessions: int = 2000,
        max_turns_per_session: int = 200,
        max_qidian_cache: int = 50000,
        pusher: ThreeRouteDownstreamPusher | None = None,
        es_service: EsFuzzyService | None = None,
        db_store: UnifiedRelationalStore | None = None,
        mq_publisher: MqQueuePublisher | None = None,
        ws_hub: MqWebSocketStreamHub | None = None,
        kafka_bootstrap_servers: str | None = None,
        source_auth: SourceAuthRegistry | None = None,
        qidian_ingest_mode: str = 'sync',
        upstream_webhook_secret: str | None = None,
        start_background_workers: bool = False,
        journal_path: Path | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.logger = logger or logging.getLogger('huaxia.msg_receiver')
        self.max_workers = max(1, int(max_workers))
        self._max_sessions = max(16, int(max_sessions))
        self._max_turns_per_session = max(8, int(max_turns_per_session))
        self._max_qidian_cache = max(64, int(max_qidian_cache))
        self.db_store = db_store
        self.source_auth = source_auth or SourceAuthRegistry.from_env()
        norm_qmode = str(qidian_ingest_mode or 'sync').strip().lower()
        self.qidian_ingest_mode = 'async' if norm_qmode == 'async' else 'sync'
        self.upstream_webhook_secret = (upstream_webhook_secret or '').strip() or None
        self.pusher = pusher or ThreeRouteDownstreamPusher(logger=self.logger)
        if self.db_store is not None and self.pusher.db_store is None:
            self.pusher.db_store = self.db_store
        default_samples = ROOT / 'datasets' / 'es_sync_samples'
        self.es_service = es_service or EsFuzzyService(
            sync_dir=default_samples if default_samples.is_dir() else None,
            index_schema_path=_resolve_entity_index_schema_path(),
        )
        eff_kafka = (
            kafka_bootstrap_servers
            if kafka_bootstrap_servers is not None
            else os.environ.get('KAFKA_BOOTSTRAP_SERVERS', '')
        ).strip()
        self.ws_hub = ws_hub or MqWebSocketStreamHub(
            kafka_bootstrap_servers=eff_kafka,
            auto_start_consumer=bool(eff_kafka),
            logger=self.logger,
        )
        self.mq_publisher = mq_publisher or MqQueuePublisher(
            db_store=self.db_store,
            spool_path=(journal_path.parent / 'mq_outbox.jsonl') if journal_path is not None else None,
            kafka_bootstrap_servers=eff_kafka,
            ws_hub=self.ws_hub,
        )
        if self.mq_publisher.ws_hub is None:
            self.mq_publisher.ws_hub = self.ws_hub
        self.bond_pipeline = BondPipeline(fuzzy_service=self.es_service)
        self.repo_pipeline = RepoPipeline(fuzzy_service=self.es_service)
        self.journal_path = journal_path
        self.env_file_path = env_file_path
        self.ca_file = (ca_file or '').strip() or None
        self._journal_lock = threading.Lock()
        self._config_lock = threading.RLock()

        clean_spot_url = validate_outbound_http_url(spot_dify_url, allow_empty=True).rstrip('/')
        clean_money_url = validate_outbound_http_url(money_dify_url, allow_empty=True).rstrip('/')

        self.engine_mode = _normalize_mode(engine_mode, 'auto')
        self._workflow_cfg = {
            'spot_bond': {
                'mode': _normalize_mode(spot_mode, self.engine_mode) if spot_mode else self.engine_mode,
                'base_url': clean_spot_url,
                'api_key': (spot_dify_key or '').strip(),
                'workflow_name': (spot_workflow_name or '华夏现券多券上下文识别').strip(),
                'dsl_path': str(spot_dsl_path or 'dify/huaxia-spot-bond-context.yml'),
                'timeout': int(spot_timeout or 120),
            },
            'money_market': {
                'mode': _normalize_mode(money_mode, self.engine_mode) if money_mode else self.engine_mode,
                'base_url': clean_money_url,
                'api_key': (money_dify_key or '').strip(),
                'workflow_name': (money_workflow_name or '华夏资金上下文识别').strip(),
                'dsl_path': str(money_dsl_path or 'dify/huaxia-context.yml'),
                'timeout': int(money_timeout or 120),
            },
        }
        self._dify_clients: dict[str, LiveDify118Client | None] = {'spot_bond': None, 'money_market': None}
        self._dsl_executors: dict[str, DifyDslNodeExecutor] = {}
        self._rebuild_workflow_runtimes()

        self._registry_lock = threading.Lock()
        self._sessions: OrderedDict[tuple[str, str], dict] = OrderedDict()
        self._qidian_lock = threading.Lock()
        self._qidian_batches: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._qidian_messages: OrderedDict[str, str] = OrderedDict()
        self._qidian_inflight_batches: dict[tuple[str, str], tuple[str, threading.Event]] = {}
        self._qidian_inflight_messages: dict[str, str] = {}
        self._qidian_status: OrderedDict[str, dict] = OrderedDict()
        self._repo_raw_msg_lock = threading.Lock()
        self._repo_raw_msg_emitted: OrderedDict[tuple[str, str], bool] = OrderedDict()
        self._metrics_lock = threading.Lock()
        self._active_sessions = 0
        self._peak_parallel_sessions = 0
        self._total_parsed = 0
        self._dispatcher = SessionParallelDispatcher(
            lambda payload, _prev: (self.parse_message(payload), '{}'),
            max_workers=self.max_workers,
        )
        self._bg_coordinator = BackgroundIntegrationCoordinator(
            claim_and_parse_one=self._bg_claim_and_parse_one,
            claim_and_deliver_one=self._bg_claim_and_deliver_one,
            parse_workers=max(1, min(self.max_workers, 4)),
            deliver_workers=max(1, min(self.max_workers, 4)),
            poll_interval_sec=float(os.environ.get('INTEGRATION_POLL_SECONDS') or '0.5'),
            logger=self.logger,
        )
        self.pusher.on_retry_queued = self._bg_coordinator.deliver_wakeup.notify_all
        self._restore_persisted_runtime_configs()
        if self.db_store is not None and start_background_workers:
            self._bg_coordinator.start()

    def close(self) -> None:
        self._bg_coordinator.stop()
        self._dispatcher.close()
        if self.ws_hub is not None:
            self.ws_hub.stop()
        if self.mq_publisher is not None:
            self.mq_publisher.close()
        if self.ws_hub is not None:
            self.ws_hub.stop()
        if self.db_store is not None:
            self.db_store.close()

    def _restore_persisted_runtime_configs(self) -> None:
        if self.db_store is None:
            return
        try:
            saved_ds = self.db_store.load_config('downstream_endpoints')
            if isinstance(saved_ds, dict):
                # 仅在当前进程未显式通过构造参数指定下游 URL 时从数据库恢复
                if not any(self.pusher.urls.values()) and self.pusher.money_result_url is None:
                    self.pusher.update_endpoints(
                        inquiry_url=saved_ds.get('inquiry'),
                        deal_url=saved_ds.get('deal'),
                        batch_quote_url=saved_ds.get('batch_quote'),
                        money_result_url=saved_ds.get('money_result'),
                    )
            saved_rt = self.db_store.load_config('source_routing')
            if isinstance(saved_rt, dict):
                self.source_auth.update_routing(
                    source_domains=saved_rt.get('source_domains'),
                    account_domains=saved_rt.get('account_domains'),
                    default_domain=saved_rt.get('default_domain'),
                )
            saved_mdm = self.db_store.load_config('master_data_fuzzy_config')
            if isinstance(saved_mdm, dict):
                self.es_service.update_config(
                    source_mode=saved_mdm.get('source_mode'),
                    master_db=saved_mdm.get('master_db'),
                )
        except Exception:
            self.logger.exception('[DB] failed to restore persisted runtime configs')

    def emit_repo_raw_message_once(
        self,
        raw_input: dict,
        *,
        session_id: str,
        session_epoch: str = '',
        seq_hint: int = 1,
    ) -> list[dict]:
        """向 `huaxia.repo.message` 即收即写采集端原始消息与引用段：
        - 心跳/通知/请求自动忽略；
        - 同一会话内同一 `message_id` 只下发一次；
        - 附件只保留 `file_id`，绝不下发文件字节；无业务对象同样下发。
        """
        item = build_repo_raw_message_mq_item(
            raw_input,
            session_id=session_id,
            session_epoch=session_epoch,
            message_seq_default=seq_hint,
        )
        if item is None:
            return []
        mid = str(item.get('message_id') or '').strip()
        dedup_key = (str(session_id), mid)
        with self._repo_raw_msg_lock:
            if dedup_key in self._repo_raw_msg_emitted:
                return []
            self._put_lru(self._repo_raw_msg_emitted, dedup_key, True, 20_000)
        return self.mq_publisher.enqueue_prebuilt_messages(
            domain='money_market',
            session_id=session_id,
            session_epoch=session_epoch,
            turn_no=max(1, int(seq_hint)),
            mq_messages=[item],
        )

    def receive_collector_raw_message(
        self,
        body: dict,
        *,
        authed_source_id: str | None = None,
        parse: bool = True,
    ) -> tuple[int, dict]:
        """标准采集端 `POST /v1/messages` 入口（兼容 OneBot/QTrade 消息段 `reply` / `text` / `image` / `file`）：
        1. 心跳 (`meta_event` / `heartbeat`)、通知 (`notice`)、请求 (`request`) 直接返回 200 并不写入 Kafka；
        2. 原始对话消息收下后**立即**写入 `huaxia.repo.message`（不等解析完成，同一会话同一 `message_id` 只下发一次）；
        3. 若 `parse=True` 且包含文本或可解析内容，同步执行资金（或席位绑定业务域）解析并将业务对象写入对应 Topic。
        """
        if not isinstance(body, dict):
            return 422, {'error': 'MESSAGE_OBJECT_REQUIRED'}
        post_type = str(body.get('post_type') or 'message').strip().lower()
        if post_type in ('meta_event', 'heartbeat', 'lifecycle', 'notice', 'request'):
            return 200, {'accepted': True, 'ignored': True, 'reason': f'non_message_post_type:{post_type}'}

        mid = str(body.get('message_id') or '').strip()
        if not mid:
            return 422, {'error': 'MESSAGE_ID_REQUIRED'}

        self_id = str(body.get('self_id') or body.get('source_account_id') or '华夏资金交易员').strip()
        user_id = str(body.get('user_id') or body.get('sender_id') or '对手方资金台').strip()
        is_sent = (post_type == 'message_sent') or (str(body.get('message_direction') or '').lower() == 'sent')
        msg_type = 'group' if str(body.get('message_type') or '').lower() == 'group' else 'private'
        peer_id = str(body.get('group_id') if msg_type == 'group' else (body.get('target_id') or user_id or '对手方')).strip()
        sess_id = str(body.get('session_id') or body.get('conversation_id') or f'{self_id}-{peer_id}').strip()
        dom = self.source_auth.resolve_domain(
            source_id=authed_source_id or str(body.get('source_id') or ''),
            source_account_id=self_id,
            explicit_domain=body.get('domain'),
            fallback_domain='money_market',
        )
        seq_val = body.get('message_seq')
        seq_int = int(seq_val) if isinstance(seq_val, int) and not isinstance(seq_val, bool) else 1

        raw_deliveries: list[dict] = []
        if dom == 'money_market':
            raw_deliveries = self.emit_repo_raw_message_once(
                body,
                session_id=sess_id,
                seq_hint=seq_int,
            )

        text_parts: list[str] = []
        reply_id = ''
        reply_ref: dict | None = None
        segs = body.get('message')
        if isinstance(segs, list):
            for seg in segs:
                if not isinstance(seg, dict):
                    continue
                st = str(seg.get('type') or '').lower()
                sd = seg.get('data') if isinstance(seg.get('data'), dict) else {}
                if st == 'reply' and sd.get('id'):
                    reply_id = str(sd['id']).strip()
                    reply_ref = {
                        'status': 'resolved',
                        'message_id': reply_id,
                        'text': str(sd.get('text') or ''),
                        'time': sd.get('time'),
                        'sender_id': str(sd.get('user_id') or ''),
                    }
                elif st == 'text':
                    t_s = str(sd.get('text') or '')
                    if t_s:
                        text_parts.append(t_s)
        elif isinstance(segs, str):
            text_parts.append(segs)
        if body.get('raw_text') and not text_parts:
            text_parts.append(str(body['raw_text']))

        joined_text = '\n'.join(p for p in text_parts if p).strip()
        parse_turn = None
        if parse and joined_text:
            sender_obj = body.get('sender') if isinstance(body.get('sender'), dict) else {}
            peer_nick = str(sender_obj.get('card') or sender_obj.get('nickname') or peer_id).strip()
            parse_payload: dict = {
                'domain': dom,
                'session_id': sess_id,
                'conversation_id': sess_id,
                'conversation_type': 'group' if msg_type == 'group' else 'single',
                'message_id': mid,
                'our_party': self_id,
                'counterparty': peer_id if is_sent else peer_nick,
                'sender_id': user_id,
                'message_direction': 'sent' if is_sent else 'received',
                'time': body.get('time'),
                'source_sequence': seq_int,
                'raw_text': joined_text,
            }
            if reply_id:
                parse_payload['reply_to_message_id'] = reply_id
            if reply_ref:
                parse_payload['reply_reference'] = reply_ref
            parse_turn = self.parse_message(parse_payload)

        return 200, {
            'accepted': True,
            'domain': dom,
            'session_id': sess_id,
            'message_id': mid,
            'raw_message_emitted': len(raw_deliveries) > 0,
            'raw_mq_published': len(raw_deliveries),
            'parsed': parse_turn is not None,
            'turn': parse_turn,
        }

    def _bg_claim_and_parse_one(self, lock: threading.Lock, active_sessions: set[str]) -> bool:
        if self.db_store is None:
            return False
        with lock:
            claim = self.db_store.claim_next_queued_qidian_message(
                exclude_session_keys=tuple(active_sessions),
                lease_ms=120_000,
            )
            if claim is None:
                return False
            skey = f"{claim['domain']}::{claim['session_id']}"
            active_sessions.add(skey)
        try:
            disp = claim.get('dispatch_payload') or {}
            if disp:
                self.parse_message(disp)
            self.db_store.finish_queued_qidian_message(claim, error=None)
            return True
        except Exception as exc:
            err_s = f'{type(exc).__name__}:{exc}'
            self.logger.warning('[ASYNC-PARSE] message_id=%s attempt=%s failed: %s', claim.get('message_id'), claim.get('attempts'), err_s)
            self.db_store.finish_queued_qidian_message(claim, error=err_s)
            return True
        finally:
            with lock:
                active_sessions.discard(skey)

    def _bg_claim_and_deliver_one(self, lock: threading.Lock, active_sessions: set[str]) -> bool:
        if self.db_store is None:
            return False
        with lock:
            claimed = self.db_store.claim_due_outbox_delivery(
                exclude_session_keys=tuple(active_sessions),
                lease_ms=max(10_000, self.pusher.timeout * 1000 + 10_000),
            )
            if claimed is None:
                return False
            skey = f"{claimed['domain']}::{claimed['session_id']}"
            active_sessions.add(skey)
        try:
            self.pusher.deliver_outbox_item(claimed)
            return True
        finally:
            with lock:
                active_sessions.discard(skey)

    def drain_async_queues(self, *, max_items: int = 200) -> dict:
        parsed_cnt = self._bg_coordinator.drain_parse(max_items=max_items)
        delivered_cnt = self._bg_coordinator.drain_deliver(max_items=max_items)
        return {'parsed': parsed_cnt, 'outbox_retried': delivered_cnt}

    @staticmethod
    def _put_lru(od: OrderedDict, key, value, max_size: int) -> None:
        od[key] = value
        od.move_to_end(key)
        while len(od) > max_size:
            od.popitem(last=False)

    def _rebuild_workflow_runtimes(self) -> None:
        with self._config_lock:
            for dom in ('spot_bond', 'money_market'):
                cfg = self._workflow_cfg[dom]
                if cfg['base_url']:
                    cfg['base_url'] = validate_outbound_http_url(cfg['base_url'], allow_empty=False).rstrip('/')
                self._dsl_executors[dom] = get_or_compile_dsl_executor(cfg['dsl_path'], domain=dom)
                mode = cfg['mode']
                has_remote = bool(cfg['base_url'] and cfg['api_key'])
                if mode == 'dify' and not has_remote:
                    raise ValueError(f'DIFY_MODE_REQUIRES_URL_AND_KEY:{dom}')
                if mode in ('auto', 'dify') and has_remote:
                    self._dify_clients[dom] = LiveDify118Client(
                        cfg['base_url'],
                        cfg['api_key'],
                        workflow_name=cfg['workflow_name'],
                        timeout=cfg['timeout'],
                        ca_file=self.ca_file,
                    )
                else:
                    self._dify_clients[dom] = None

    @property
    def spot_dify(self) -> LiveDify118Client | None:
        return self._dify_clients.get('spot_bond')

    @property
    def money_dify(self) -> LiveDify118Client | None:
        return self._dify_clients.get('money_market')

    def workflows_config_snapshot(self) -> dict:
        with self._config_lock:
            workflows = {}
            for dom in ('spot_bond', 'money_market'):
                cfg = self._workflow_cfg[dom]
                client = self._dify_clients.get(dom)
                dsl_exec = self._dsl_executors[dom]
                active_driver = 'dify-http' if client is not None else 'dify-dsl'
                workflows[dom] = {
                    'domain': dom,
                    'mode': cfg['mode'],
                    'active_driver': active_driver,
                    'base_url': cfg['base_url'],
                    'api_key_configured': bool(cfg['api_key']),
                    'api_key_masked': mask_api_key(cfg['api_key']),
                    'workflow_name': cfg['workflow_name'],
                    'timeout': cfg['timeout'],
                    'dsl': dsl_exec.metadata(),
                }
            return {
                'engine_mode': self.engine_mode,
                'env_file': str(self.env_file_path) if self.env_file_path else '',
                'workflows': workflows,
                'spot_downstream_endpoints': self.pusher.stats_snapshot()['endpoints'],
            }

    def update_workflows_config(self, payload: dict) -> dict:
        with self._config_lock:
            backup_mode = self.engine_mode
            backup_cfg = copy.deepcopy(self._workflow_cfg)
            try:
                if 'engine_mode' in payload and payload['engine_mode']:
                    self.engine_mode = _normalize_mode(str(payload['engine_mode']), self.engine_mode)
                wf_in = payload.get('workflows') or {}
                for dom in ('spot_bond', 'money_market'):
                    patch = wf_in.get(dom)
                    if not isinstance(patch, dict):
                        continue
                    cfg = self._workflow_cfg[dom]
                    old_origin = _url_origin_tuple(cfg['base_url'])
                    if 'mode' in patch and patch['mode']:
                        cfg['mode'] = _normalize_mode(str(patch['mode']), cfg['mode'])
                    explicit_new_real_key = False
                    if 'api_key' in patch and patch['api_key'] is not None:
                        new_key = str(patch['api_key']).strip()
                        # 允许前端传空字符串清空 Key，或传真实新 Key；忽略掩码占位符
                        if '...' not in new_key and not new_key.endswith('***'):
                            cfg['api_key'] = new_key
                            if new_key:
                                explicit_new_real_key = True
                    if 'base_url' in patch and patch['base_url'] is not None:
                        clean_url = validate_outbound_http_url(str(patch['base_url']), allow_empty=True).rstrip('/')
                        new_origin = _url_origin_tuple(clean_url)
                        if clean_url and new_origin != old_origin and not explicit_new_real_key:
                            # 目标主机变更但未同时传入真实新密钥时，严禁将旧主机密钥静默带往新主机
                            cfg['api_key'] = ''
                        cfg['base_url'] = clean_url
                    if 'workflow_name' in patch and patch['workflow_name'] is not None:
                        cfg['workflow_name'] = str(patch['workflow_name']).strip()
                    if 'dsl_path' in patch and patch['dsl_path']:
                        raw_dsl = str(patch['dsl_path'])
                        validate_dsl_path(raw_dsl)
                        cfg['dsl_path'] = raw_dsl.strip()
                    if 'timeout' in patch and patch['timeout']:
                        cfg['timeout'] = max(5, int(patch['timeout']))
                self._rebuild_workflow_runtimes()

                if payload.get('persist_env') and self.env_file_path:
                    sc = self._workflow_cfg['spot_bond']
                    mc = self._workflow_cfg['money_market']
                    persist_env_updates(
                        self.env_file_path,
                        {
                            'ENGINE_MODE': self.engine_mode,
                            'DIFY_SPOT_BOND_MODE': sc['mode'],
                            'DIFY_SPOT_BOND_BASE_URL': sc['base_url'],
                            'DIFY_SPOT_BOND_API_KEY': sc['api_key'],
                            'DIFY_SPOT_BOND_WORKFLOW_NAME': sc['workflow_name'],
                            'DIFY_SPOT_BOND_DSL_PATH': sc['dsl_path'],
                            'DIFY_SPOT_BOND_TIMEOUT_SECONDS': str(sc['timeout']),
                            'DIFY_MONEY_MODE': mc['mode'],
                            'DIFY_MONEY_BASE_URL': mc['base_url'],
                            'DIFY_MONEY_API_KEY': mc['api_key'],
                            'DIFY_MONEY_WORKFLOW_NAME': mc['workflow_name'],
                            'DIFY_MONEY_DSL_PATH': mc['dsl_path'],
                            'DIFY_MONEY_TIMEOUT_SECONDS': str(mc['timeout']),
                        },
                    )
            except Exception:
                self.engine_mode = backup_mode
                self._workflow_cfg = backup_cfg
                self._rebuild_workflow_runtimes()
                raise

            self.logger.info('[CONFIG] workflows updated: %s', json.dumps(self.workflows_config_snapshot()['workflows'], ensure_ascii=False))
            snap_out = self.workflows_config_snapshot()
            if self.db_store is not None:
                self.db_store.save_config('workflows_meta', {
                    'engine_mode': self.engine_mode,
                    'spot_mode': self._workflow_cfg['spot_bond']['mode'],
                    'money_mode': self._workflow_cfg['money_market']['mode'],
                    'updated_at': utc_now_iso(),
                })
            return snap_out

    def probe_workflow(self, payload: dict) -> dict:
        dom = str(payload.get('domain') or 'spot_bond').strip().lower()
        if dom not in ('spot_bond', 'money_market'):
            raise ValueError(f'UNSUPPORTED_DOMAIN:{dom}')
        with self._config_lock:
            cfg = dict(self._workflow_cfg[dom])
            dsl_meta = self._dsl_executors[dom].metadata()

        raw_url_in = payload.get('base_url')
        raw_key = str(payload.get('api_key') if payload.get('api_key') is not None else '').strip()
        has_new_real_key = bool(raw_key and '...' not in raw_key and not raw_key.endswith('***'))

        if raw_url_in is not None and str(raw_url_in).strip() != '':
            base_url = validate_outbound_http_url(str(raw_url_in), allow_empty=False).rstrip('/')
            saved_origin = _url_origin_tuple(cfg['base_url'])
            req_origin = _url_origin_tuple(base_url)
            if req_origin != saved_origin and not has_new_real_key:
                raise ValueError('DIFY_PROBE_NEW_HOST_REQUIRES_API_KEY')
        elif raw_url_in is not None:
            # 校验可能混入的控制字符，空串回退使用已保存 base_url
            validate_outbound_http_url(str(raw_url_in), allow_empty=True)
            base_url = cfg['base_url']
        else:
            base_url = cfg['base_url']

        api_key = raw_key if has_new_real_key else cfg['api_key']
        wf_name = str(payload.get('workflow_name') if payload.get('workflow_name') is not None else cfg['workflow_name']).strip()

        if not base_url or not api_key:
            return {
                'domain': dom,
                'dify_http_configured': False,
                'dsl_ready': True,
                'message': f"未配置远端 Dify API Key，当前使用本地 Dify 1.18 DSL 实时节点引擎 ({dsl_meta['dsl_name']}@{dsl_meta['sha256'][:8]})",
                'dsl': dsl_meta,
            }
        client = LiveDify118Client(base_url, api_key, workflow_name=wf_name, timeout=15, ca_file=self.ca_file)
        info = client.probe_info()
        info['domain'] = dom
        info['dify_http_configured'] = True
        info['dsl'] = dsl_meta
        return info

    def _get_or_create_session(self, domain: str, session_id: str, our_party: str = '我方', counterparty: str = '对手方') -> dict:
        key = (domain, session_id)
        with self._registry_lock:
            sess = self._sessions.get(key)
            if sess is not None:
                self._sessions.move_to_end(key)
                return sess
        loaded_from_db = None
        if self.db_store is not None:
            loaded_from_db = self.db_store.load_session(domain, session_id, max_turns=self._max_turns_per_session)
        with self._registry_lock:
            sess = self._sessions.get(key)
            if sess is not None:
                self._sessions.move_to_end(key)
                return sess
            if loaded_from_db is not None:
                sess = {
                    **loaded_from_db,
                    'lock': threading.Lock(),
                }
            else:
                sess = {
                    'domain': domain,
                    'session_id': session_id,
                    'our_party': our_party or '我方',
                    'counterparty': counterparty or '对手方',
                    'lock': threading.Lock(),
                    'session_epoch': '',
                    'state': None,
                    'history': [],
                    'states_by_date': OrderedDict(),
                    'histories_by_date': OrderedDict(),
                    'turns': [],
                    'total_turns': 0,
                    'created_at': utc_now_iso(),
                    'updated_at': utc_now_iso(),
                }
            self._sessions[key] = sess
            while len(self._sessions) > self._max_sessions:
                self._sessions.popitem(last=False)
            return sess

    def normalize_inbound_message(self, payload: dict) -> tuple[str, str, dict]:
        domain = str(payload.get('domain') or 'spot_bond').strip().lower()
        if domain not in ('spot_bond', 'money_market'):
            raise ValueError(f'UNSUPPORTED_DOMAIN:{domain}')
        default_our = '华夏资金交易员' if domain == 'money_market' else '我方交易员'
        default_peer = '对手方资金台' if domain == 'money_market' else '对手方经纪商'
        our_party = str(payload.get('our_party') or payload.get('source_account_id') or default_our).strip() or default_our
        counterparty = str(payload.get('counterparty') or payload.get('counterparty_name') or default_peer).strip() or default_peer
        raw_sid = str(payload.get('session_id') or '').strip()
        raw_cid = str(payload.get('conversation_id') or '').strip()
        session_id = raw_sid or raw_cid
        if not session_id:
            session_id = build_session_pair_id(our_party, counterparty)
        conversation_id = raw_cid or session_id

        raw_role = str(payload.get('role') or payload.get('message_role') or payload.get('message_direction') or 'sent').strip()
        role_low = raw_role.lower()
        if role_low in ('sent', 'our', 'self', '我方', '本方', '发送', '发送方') or (raw_role and raw_role == our_party and raw_role != counterparty):
            direction = 'sent'
        elif role_low in ('received', 'peer', 'counterparty', '对方', '对手', '对手方', '接收', '接收方') or (raw_role and raw_role == counterparty):
            direction = 'received'
        else:
            direction = 'sent'

        raw_ctype = str(payload.get('content_type') or 'text').strip().lower()
        if raw_ctype not in ('text', 'image', 'mixed'):
            raise ValueError(f'MESSAGE_CONTENT_TYPE_INVALID:{raw_ctype}')
        orig_imgs = payload.get('original_images') if isinstance(payload.get('original_images'), list) else []
        raw_text = str(payload.get('raw_text') if payload.get('raw_text') is not None else (payload.get('content') or '')).strip()
        if orig_imgs and raw_ctype == 'text':
            raw_ctype = 'mixed' if raw_text else 'image'
        if not raw_text and raw_ctype not in ('image', 'mixed'):
            raise ValueError('MESSAGE_CONTENT_EMPTY')

        if isinstance(payload.get('images_present'), bool):
            imgs_present = payload['images_present']
        elif orig_imgs:
            imgs_present = all(isinstance(im, dict) and im.get('status') == 'available' for im in orig_imgs)
        else:
            imgs_present = False

        mid = str(payload.get('message_id') or f'{domain}-{uuid.uuid4().hex[:12]}').strip()
        raw_send_ts = payload.get('sendTime')
        if raw_send_ts is None:
            raw_send_ts = payload.get('send_time')
        if raw_send_ts is None:
            raw_send_ts = payload.get('time')
        if payload.get('message_time'):
            msg_time = str(payload['message_time']).strip()
        elif raw_send_ts is not None and str(raw_send_ts).strip() != '':
            dt_send = parse_message_datetime(raw_send_ts)
            msg_time = dt_send.isoformat(timespec='milliseconds')
        else:
            msg_time = cst_now_iso()
        send_time_ms = format_epoch_ms(raw_send_ts if (raw_send_ts is not None and not payload.get('message_time')) else msg_time)
        sender_name = our_party if direction == 'sent' else counterparty
        sender_id = str(payload.get('sender_id') or '').strip() or sender_name

        msg = {
            'message_id': mid,
            'source_account_id': our_party,
            'conversation_id': conversation_id,
            'conversation_type': str(payload.get('conversation_type') or 'single'),
            'sender_id': sender_id,
            'sender_name': sender_name,
            'our_trader_name': our_party,
            'counterparty_name': counterparty,
            'message_direction': direction,
            'message_time': msg_time,
            'send_time_ms': send_time_ms,
            'content_type': raw_ctype,
            'raw_text': raw_text,
            'source_text_complete': True,
        }
        if imgs_present or raw_ctype in ('image', 'mixed') or 'images_present' in payload:
            msg['images_present'] = bool(imgs_present)
        if payload.get('ocr_output'):
            msg['ocr_output'] = str(payload['ocr_output'])
        if payload.get('reply_to_message_id') or payload.get('replyToMessageId'):
            msg['reply_to_message_id'] = str(payload.get('reply_to_message_id') or payload.get('replyToMessageId')).strip()
        if payload.get('reply_reference') is not None:
            msg['reply_reference'] = payload['reply_reference']
        if isinstance(payload.get('source_sequence'), int) and not isinstance(payload.get('source_sequence'), bool):
            msg['source_sequence'] = payload['source_sequence']
        if isinstance(payload.get('source_text_complete'), bool):
            msg['source_text_complete'] = payload['source_text_complete']
        return domain, session_id, msg

    @staticmethod
    def _extract_available_images(payload: dict) -> list[dict] | None:
        orig_imgs = payload.get('original_images')
        if not isinstance(orig_imgs, list) or not orig_imgs:
            return None
        if any(not isinstance(im, dict) or im.get('status') != 'available' for im in orig_imgs):
            return None
        decoded: list[dict] = []
        for im in orig_imgs:
            try:
                raw_b = base64.b64decode(im['data_base64'], validate=True)
            except Exception:
                return None
            decoded.append({'bytes': raw_b, 'sha256': im.get('sha256') or hashlib.sha256(raw_b).hexdigest()})
        return decoded

    def _run_spot_engine(
        self,
        message: dict,
        prev_state: dict | None,
        history: list[dict],
        *,
        image_paths: list[dict] | None = None,
    ) -> tuple[dict, str]:
        with self._config_lock:
            client = self._dify_clients.get('spot_bond')
            dsl_exec = self._dsl_executors['spot_bond']
        if client is not None:
            parsed, proof = client.parse(message, prev_state or {}, history[-16:], image_paths=image_paths)
            return parsed, f"dify-http:{proof.get('workflow_run_id', '')}"
        return dsl_exec.execute_spot_bond(message, prev_state, history)

    def _run_money_engine(
        self,
        message: dict,
        prev_state: dict | None,
        history: list[dict],
        *,
        image_paths: list[dict] | None = None,
    ) -> tuple[dict, str]:
        with self._config_lock:
            client = self._dify_clients.get('money_market')
            dsl_exec = self._dsl_executors['money_market']
        if client is not None:
            parsed, proof = client.parse(message, prev_state or {}, history[-16:], image_paths=image_paths)
            return parsed, f"dify-http:{proof.get('workflow_run_id', '')}"
        return dsl_exec.execute_money_market(message, prev_state, history)

    def _select_money_date_bucket(self, sess: dict, message: dict) -> tuple[str, dict | None, list[dict]]:
        bdate = _scope_date(message)
        states_by_date: OrderedDict[str, dict] = sess['states_by_date']
        histories_by_date: OrderedDict[str, list[dict]] = sess['histories_by_date']
        reply_mid = message.get('reply_to_message_id')
        if not reply_mid and isinstance(message.get('reply_reference'), dict):
            reply_mid = message['reply_reference'].get('message_id')
        target_bdate = bdate
        if reply_mid:
            for cand_date, cand_state in reversed(list(states_by_date.items())):
                if isinstance(cand_state, dict) and (
                    reply_mid in (cand_state.get('seen_message_ids') or ())
                    or reply_mid in (cand_state.get('sources') or {})
                ):
                    target_bdate = cand_date
                    break
        return target_bdate, states_by_date.get(target_bdate), list(histories_by_date.get(target_bdate, ()))

    def parse_message(self, payload: dict) -> dict:
        domain, session_id, message = self.normalize_inbound_message(payload)
        avail_images = self._extract_available_images(payload)
        sess = self._get_or_create_session(
            domain,
            session_id,
            our_party=message['our_trader_name'],
            counterparty=message['counterparty_name'],
        )
        with sess['lock']:
            with self._metrics_lock:
                self._active_sessions += 1
                if self._active_sessions > self._peak_parallel_sessions:
                    self._peak_parallel_sessions = self._active_sessions
                active_now = self._active_sessions
            t0 = time.perf_counter()
            try:
                if domain == 'money_market':
                    target_bdate, prev_state, active_history = self._select_money_date_bucket(sess, message)
                else:
                    target_bdate = ''
                    prev_state = sess['state']
                    active_history = sess['history']

                # 保障同一手工测试会话同一状态桶内 source_account_id 一致（防止中途手改输入框导致资金状态校验作用域冲突）
                if prev_state and isinstance(prev_state, dict) and prev_state.get('source_account_id'):
                    message['source_account_id'] = prev_state['source_account_id']
                self.logger.info(
                    '[INGRESS] domain=%s session=%s dir=%s sender=%s active_parallel_sessions=%d text=%r',
                    domain,
                    session_id,
                    message['message_direction'],
                    message['sender_name'],
                    active_now,
                    message['raw_text'][:100],
                )
                sess_epoch = sess.get('session_epoch') or ''
                raw_mq_deliveries: list[dict] = []
                if domain == 'spot_bond':
                    with self._config_lock:
                        sp_client = self._dify_clients.get('spot_bond')
                        sp_mode = self._workflow_cfg['spot_bond']['mode']
                        sp_dsl = self._dsl_executors['spot_bond']
                    self.bond_pipeline._dsl_executor = sp_dsl
                    bp_resp = self.bond_pipeline.parse(
                        {
                            'message': message,
                            'state': prev_state or {},
                            'history': active_history,
                            'options': {'session_id': session_id, 'session_epoch': sess_epoch},
                        },
                        image_paths=avail_images,
                        fuzzy_service=self.es_service,
                        dify_client_override=sp_client,
                        spot_mode_override=sp_mode,
                    )
                    engine_out = bp_resp.result
                    exec_tag = bp_resp.exec_tag
                    es_resolved = bp_resp.es_resolved
                    prebuilt_mq_msgs = bp_resp.mq_messages
                    business_rows = bp_resp.business_rows
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    ui_view = build_spot_ui_view(message, engine_out, elapsed_ms, es_entities=es_resolved)
                else:
                    # 资金消息：确保原始消息与消息引用先行写入 `huaxia.repo.message`（同一会话同一 message_id 幂等只发一次）
                    raw_in_for_mq = {**payload, **message}
                    raw_mq_deliveries = self.emit_repo_raw_message_once(
                        raw_in_for_mq,
                        session_id=session_id,
                        session_epoch=sess_epoch,
                        seq_hint=int(sess.get('total_turns', 0)) + 1,
                    )
                    with self._config_lock:
                        mm_client = self._dify_clients.get('money_market')
                        mm_mode = self._workflow_cfg['money_market']['mode']
                        mm_dsl = self._dsl_executors['money_market']
                    self.repo_pipeline.rule_engine._dsl_executor = mm_dsl
                    rp_resp = self.repo_pipeline.parse(
                        {
                            'message': message,
                            'state': prev_state or {},
                            'history': active_history,
                            'options': {'session_id': session_id, 'session_epoch': sess_epoch},
                        },
                        image_paths=avail_images,
                        fuzzy_service=self.es_service,
                        dify_client_override=mm_client,
                        money_mode_override=mm_mode,
                    )
                    engine_out = rp_resp.result
                    exec_tag = rp_resp.exec_tag
                    es_resolved = rp_resp.es_resolved
                    prebuilt_mq_msgs = rp_resp.mq_messages
                    business_rows = rp_resp.business_rows
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    ui_view = build_money_ui_view(message, engine_out, elapsed_ms, es_entities=es_resolved)

                is_security_blocked = engine_out.get('processing_status') == 'security_blocked'
                if not is_security_blocked:
                    new_state = engine_out.get('state')
                    hist_item = {
                        'message_id': message['message_id'],
                        'source_account_id': message['source_account_id'],
                        'conversation_id': message['conversation_id'],
                        'conversation_type': message['conversation_type'],
                        'sender_id': message['sender_id'],
                        'message_direction': message['message_direction'],
                        'message_time': message['message_time'],
                        'content_type': message['content_type'],
                        'raw_text': message['raw_text'],
                        'source_text_complete': bool(message.get('source_text_complete', True)),
                    }
                    if domain == 'money_market':
                        states_by_date = sess['states_by_date']
                        histories_by_date = sess['histories_by_date']
                        if new_state is not None:
                            states_by_date[target_bdate] = new_state
                            states_by_date.move_to_end(target_bdate)
                        b_hist = histories_by_date.setdefault(target_bdate, [])
                        b_hist.append(hist_item)
                        if len(b_hist) > 32:
                            histories_by_date[target_bdate] = b_hist[-32:]
                        histories_by_date.move_to_end(target_bdate)
                        while len(states_by_date) > 7:
                            old_d, _ = states_by_date.popitem(last=False)
                            histories_by_date.pop(old_d, None)
                        while len(histories_by_date) > 7:
                            histories_by_date.popitem(last=False)
                        sess['state'] = new_state
                        sess['history'] = list(histories_by_date[target_bdate])
                    else:
                        sess['state'] = new_state
                        sess['history'].append(hist_item)
                        if len(sess['history']) > 32:
                            sess['history'] = sess['history'][-32:]

                sess['updated_at'] = utc_now_iso()
                sess['total_turns'] = int(sess.get('total_turns', 0)) + 1
                turn_no = sess['total_turns']
                ui_view['turn_no'] = turn_no
                ui_view['execution_engine'] = exec_tag
                public_engine = {k: v for k, v in engine_out.items() if k != 'state'}
                sess_epoch = sess.get('session_epoch') or ''

                route_payloads = self.pusher.build_route_payloads(
                    domain,
                    session_id,
                    message,
                    engine_out,
                    ui_view,
                    session_epoch=sess_epoch or None,
                )

                if self.db_store is not None:
                    try:
                        occ_ms = int(_instant(message).timestamp() * 1000)
                    except Exception:
                        occ_ms = epoch_ms_now()
                    outbox_drafts = [
                        {
                            'delivery_id': p_obj['delivery_id'],
                            'route': r_name,
                            'route_cn': p_obj.get('route_cn', r_name),
                            'target_url': self.pusher._resolve_route_url(r_name) or '',
                            'payload': p_obj,
                            'status': 'pending' if self.pusher._resolve_route_url(r_name) else 'recorded_dry_run',
                            'attempts': 0,
                            'max_attempts': self.pusher.max_attempts,
                            'pushed_at': p_obj.get('pushed_at') or sess['updated_at'],
                        }
                        for r_name, p_obj in route_payloads
                    ]
                    self.db_store.record_turn_and_outbox(
                        domain=domain,
                        session_id=session_id,
                        our_party=sess['our_party'],
                        counterparty=sess['counterparty'],
                        session_epoch=sess_epoch,
                        total_turns=turn_no,
                        state=sess['state'],
                        history=sess['history'],
                        states_by_date=sess['states_by_date'],
                        histories_by_date=sess['histories_by_date'],
                        created_at=sess['created_at'],
                        updated_at=sess['updated_at'],
                        turn_no=turn_no,
                        execution_engine=exec_tag,
                        message=message,
                        ui_view=ui_view,
                        engine_result=public_engine,
                        occurred_at_ms=occ_ms,
                        outbox_drafts=outbox_drafts,
                    )

                deliveries = self.pusher.push_for_message(
                    domain,
                    session_id,
                    message,
                    engine_out,
                    ui_view,
                    session_epoch=sess_epoch or None,
                    turn_no=turn_no,
                    route_payloads=route_payloads,
                )
                mq_deliveries = [
                    *raw_mq_deliveries,
                    *self.mq_publisher.enqueue_prebuilt_messages(
                        domain=domain,
                        session_id=session_id,
                        session_epoch=sess_epoch,
                        turn_no=turn_no,
                        mq_messages=prebuilt_mq_msgs,
                    ),
                ]

                turn_record = {
                    'turn_no': turn_no,
                    'domain': domain,
                    'session_id': session_id,
                    'execution_engine': exec_tag,
                    'message': message,
                    'ui_view': ui_view,
                    'business_rows': business_rows,
                    'downstream_deliveries': deliveries,
                    'mq_deliveries': mq_deliveries,
                    'engine_result': public_engine,
                }
                sess['turns'].append(turn_record)
                if len(sess['turns']) > self._max_turns_per_session:
                    del sess['turns'][:-self._max_turns_per_session]
                if self.journal_path is not None:
                    with self._journal_lock:
                        self.journal_path.parent.mkdir(parents=True, exist_ok=True)
                        with self.journal_path.open('a', encoding='utf-8') as jf:
                            jf.write(json.dumps({
                                'ts': utc_now_iso(),
                                'domain': domain,
                                'session_id': session_id,
                                'turn_no': turn_no,
                                'execution_engine': exec_tag,
                                'message': message,
                                'ui_view': ui_view,
                                'deliveries': [{'route': d['route'], 'status': d['status'], 'delivery_id': d['delivery_id']} for d in deliveries],
                            }, ensure_ascii=False) + '\n')

                self.logger.info(
                    '[PARSE] domain=%s engine=%s session=%s turn=%d message_id=%s intent=%r inquiry_id=%s deliveries=%d elapsed_ms=%.2f',
                    domain,
                    exec_tag,
                    session_id,
                    turn_no,
                    message['message_id'],
                    ui_view['intent_cn'],
                    ui_view['inquiry_id'] or '-',
                    len(deliveries),
                    elapsed_ms,
                )
                return turn_record
            finally:
                with self._metrics_lock:
                    self._active_sessions -= 1
                    self._total_parsed += 1

    def parse_batch(self, messages: list[dict], *, default_domain: str = 'spot_bond', default_session_id: str | None = None, reset_before: bool = False) -> dict:
        """批量顺序/多会话导入解析：复用长生命周期全局会话调度器，跨会话并发、同会话严格 FIFO 串行！"""
        if not isinstance(messages, list) or not messages:
            raise ValueError('BATCH_MESSAGES_EMPTY')
        prepared = []
        touched_sessions = set()
        for idx, item in enumerate(messages, 1):
            if not isinstance(item, dict):
                raise ValueError(f'INVALID_MESSAGE_AT_{idx}')
            merged = dict(item)
            merged.setdefault('domain', default_domain)
            if default_session_id and not merged.get('session_id') and not merged.get('conversation_id'):
                merged['session_id'] = default_session_id
            dom, sid, _ = self.normalize_inbound_message(merged)
            merged['domain'] = dom
            merged['session_id'] = sid
            touched_sessions.add((dom, sid))
            prepared.append(merged)

        if reset_before:
            for dom, sid in touched_sessions:
                self.reset_session(dom, sid)

        t0 = time.perf_counter()
        outputs = self._dispatcher.run_batch(
            prepared,
            session_key_fn=lambda m: f"{m['domain']}::{m['session_id']}",
        )
        audit = self._dispatcher.stats()
        elapsed_s = round(time.perf_counter() - t0, 3)
        results = [o['result'] for o in outputs]
        return {
            'total_messages': len(results),
            'total_sessions': len(touched_sessions),
            'elapsed_seconds': elapsed_s,
            'concurrency_audit': {
                'max_workers': audit['max_workers'],
                'peak_parallel_sessions': audit['peak_parallel_sessions'],
                'max_intra_session_concurrency': audit['max_intra_session_concurrency'],
                'intra_session_violations': audit['intra_session_violations'],
            },
            'results': results,
        }

    def list_sessions(self, *, domain: str | None = None, limit: int | None = None, offset: int = 0) -> list[dict]:
        eff_limit = self._max_sessions if limit is None else max(1, min(int(limit), 1000))
        if self.db_store is not None:
            return self.db_store.list_sessions(domain=domain, limit=eff_limit, offset=offset)
        with self._registry_lock:
            sessions = list(self._sessions.values())
        out = []
        for s in sessions:
            if domain and s['domain'] != domain:
                continue
            with s['lock']:
                out.append({
                    'domain': s['domain'],
                    'session_id': s['session_id'],
                    'our_party': s['our_party'],
                    'counterparty': s['counterparty'],
                    'turn_count': len(s['turns']),
                    'created_at': s['created_at'],
                    'updated_at': s['updated_at'],
                })
        out.sort(key=lambda x: x['updated_at'], reverse=True)
        off = max(0, int(offset))
        return out[off : off + eff_limit]

    def get_session_detail(self, domain: str, session_id: str) -> dict | None:
        with self._registry_lock:
            sess = self._sessions.get((domain, session_id))
        if sess is not None:
            with sess['lock']:
                return {
                    'domain': sess['domain'],
                    'session_id': sess['session_id'],
                    'our_party': sess['our_party'],
                    'counterparty': sess['counterparty'],
                    'turn_count': len(sess['turns']),
                    'created_at': sess['created_at'],
                    'updated_at': sess['updated_at'],
                    'turns': copy.deepcopy(sess['turns']),
                }
        if self.db_store is not None:
            loaded = self.db_store.load_session(domain, session_id, max_turns=self._max_turns_per_session)
            if loaded is not None:
                return {
                    'domain': loaded['domain'],
                    'session_id': loaded['session_id'],
                    'our_party': loaded['our_party'],
                    'counterparty': loaded['counterparty'],
                    'turn_count': len(loaded['turns']),
                    'created_at': loaded['created_at'],
                    'updated_at': loaded['updated_at'],
                    'turns': copy.deepcopy(loaded['turns']),
                }
        return None

    def reset_session(self, domain: str, session_id: str, *, purge: bool = False) -> bool:
        new_epoch = uuid.uuid4().hex[:8]
        existed_mem = False
        with self._registry_lock:
            sess = self._sessions.pop((domain, session_id), None) if purge else self._sessions.get((domain, session_id))
        if sess is not None:
            existed_mem = True
            if not purge:
                with sess['lock']:
                    sess['state'] = None
                    sess['history'] = []
                    sess['states_by_date'].clear()
                    sess['histories_by_date'].clear()
                    sess['turns'] = []
                    sess['total_turns'] = 0
                    sess['session_epoch'] = new_epoch
                    sess['updated_at'] = utc_now_iso()
        existed_db = False
        if self.db_store is not None:
            existed_db = self.db_store.reset_session(domain, session_id, new_epoch, purge=purge)
        with self._repo_raw_msg_lock:
            stale_keys = [k for k in self._repo_raw_msg_emitted if k[0] == session_id]
            for sk in stale_keys:
                self._repo_raw_msg_emitted.pop(sk, None)
        return existed_mem or existed_db

    def receive_qidian_batch(
        self,
        body: dict,
        *,
        authed_source_id: str | None = None,
        default_domain: str = 'money_market',
        ingest_mode: str | None = None,
    ) -> tuple[int, dict, dict[str, str]]:
        """兼容 QTrade / 企点 `windows_reader` 标准 `POST /v1/qidian/batches` (`huaxia.qidian.v1`) 协议入口。"""
        if not isinstance(body, dict) or body.get('protocol') != 'huaxia.qidian.v1':
            return 422, {'error': 'QIDIAN_SOURCE_MISMATCH'}, {}
        source_id = body.get('source_id')
        if not isinstance(source_id, str) or not source_id.strip() or len(source_id) > 255:
            return 422, {'error': 'QIDIAN_SOURCE_MISMATCH'}, {}
        if authed_source_id is not None and source_id != authed_source_id:
            return 422, {'error': 'QIDIAN_SOURCE_MISMATCH'}, {}

        batch_id = body.get('batch_id')
        if not isinstance(batch_id, str) or not re.fullmatch(r'[a-f0-9]{32}', batch_id):
            return 422, {'error': 'BATCH_ID_INVALID'}, {}

        status = body.get('status')
        if not isinstance(status, dict) or any(
            k not in status or (status[k] is not None and type(status[k]) is not bool)
            for k in ('client_running', 'logged_in', 'online')
        ):
            return 422, {'error': 'CLIENT_STATUS_INVALID'}, {}
        if 'account_id' not in status or (status['account_id'] is not None and (not isinstance(status['account_id'], str) or not status['account_id'].strip())):
            return 422, {'error': 'CLIENT_ACCOUNT_INVALID'}, {}
        if not isinstance(status.get('capture_status'), str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}', status['capture_status']):
            return 422, {'error': 'CAPTURE_STATUS_INVALID'}, {}
        try:
            obs = datetime.fromisoformat(str(status['observed_at']).replace('Z', '+00:00'))
            if obs.utcoffset() != timedelta(0):
                raise ValueError
        except Exception:
            return 422, {'error': 'OBSERVED_AT_INVALID'}, {}

        messages = body.get('messages')
        if not isinstance(messages, list) or len(messages) > 100:
            return 422, {'error': 'QIDIAN_BATCH_SIZE_INVALID'}, {}

        normalized_msgs: list[dict] = []
        msg_hashes: list[tuple[str, str]] = []
        intra_batch_shas: dict[str, str] = {}
        for m in messages:
            if not isinstance(m, dict):
                return 422, {'error': 'MESSAGE_OBJECT_REQUIRED'}, {}
            for req_k in ('message_id', 'conversation_id', 'source_account_id', 'sender_id', 'message_time'):
                if not isinstance(m.get(req_k), str) or not m[req_k].strip():
                    return 422, {'error': f'{req_k.upper()}_REQUIRED'}, {}
            raw_conv_type = m.get('conversation_type')
            if raw_conv_type is None:
                eff_conv_type = 'single'
            elif isinstance(raw_conv_type, str) and raw_conv_type in ('single', 'group', 'private'):
                eff_conv_type = 'group' if raw_conv_type == 'group' else 'single'
            else:
                return 422, {'error': 'CONVERSATION_TYPE_INVALID'}, {}

            try:
                raw_mt = m['message_time'].strip()
                if 'T' not in raw_mt and 't' not in raw_mt and ' ' not in raw_mt:
                    raise ValueError('MESSAGE_TIME_NOT_DATETIME')
                parsed_mt = datetime.fromisoformat(raw_mt.replace('Z', '+00:00'))
                if parsed_mt.tzinfo is None or parsed_mt.utcoffset() is None:
                    raise ValueError('MESSAGE_TIME_TZ_REQUIRED')
                _ = _instant(m)
            except Exception:
                return 422, {'error': 'MESSAGE_TIME_INVALID'}, {}

            if m.get('message_direction') not in ('sent', 'received'):
                return 422, {'error': 'MESSAGE_DIRECTION_INVALID'}, {}
            if not isinstance(m.get('raw_text'), str) or len(m['raw_text']) > 16000:
                return 422, {'error': 'RAW_TEXT_INVALID'}, {}
            if type(m.get('source_text_complete')) is not bool:
                return 422, {'error': 'SOURCE_QUALITY_NOT_BOOLEAN'}, {}
            if 'source_sequence' in m and m['source_sequence'] is not None:
                if type(m['source_sequence']) is not int or not (-(1 << 63) <= m['source_sequence'] < (1 << 63)):
                    return 422, {'error': 'SOURCE_SEQUENCE_INVALID'}, {}
            raw_ct = m.get('content_type', 'text')
            if raw_ct not in ('text', 'image', 'mixed'):
                return 422, {'error': 'MESSAGE_CONTENT_TYPE_INVALID'}, {}
            attachments = m.get('original_images', [])
            if not isinstance(attachments, list) or len(attachments) > 16:
                return 422, {'error': 'IMAGE_LIST_INVALID'}, {}
            for img in attachments:
                if not isinstance(img, dict) or not isinstance(img.get('status'), str) or not img['status']:
                    return 422, {'error': 'IMAGE_STATUS_INVALID'}, {}
                if img['status'] == 'available':
                    try:
                        img_bytes = base64.b64decode(img['data_base64'], validate=True)
                    except Exception:
                        return 422, {'error': 'IMAGE_BYTES_INVALID'}, {}
                    if not img_bytes or type(img.get('size_bytes')) is not int or len(img_bytes) != img['size_bytes'] or hashlib.sha256(img_bytes).hexdigest() != img.get('sha256'):
                        return 422, {'error': 'IMAGE_IDENTITY_MISMATCH'}, {}

            eff_ct = raw_ct
            if attachments and eff_ct == 'text':
                eff_ct = 'mixed' if m['raw_text'].strip() else 'image'

            imm_key = json.dumps(
                {
                    k: m.get(k)
                    for k in (
                        'message_id',
                        'conversation_id',
                        'source_account_id',
                        'sender_id',
                        'message_direction',
                        'message_time',
                        'raw_text',
                        'reply_to_message_id',
                        'reply_reference',
                    )
                },
                sort_keys=True,
                ensure_ascii=False,
            )
            msha = hashlib.sha256(imm_key.encode('utf-8')).hexdigest()
            mid = m['message_id']
            if mid in intra_batch_shas and intra_batch_shas[mid] != msha:
                return 409, {'error': 'MESSAGE_ID_CONTENT_CONFLICT'}, {}
            intra_batch_shas[mid] = msha
            msg_hashes.append((mid, msha))
            normalized_msgs.append({**m, '_eff_content_type': eff_ct, '_eff_conv_type': eff_conv_type})

        eff_mode = str(ingest_mode or body.get('ingest_mode') or self.qidian_ingest_mode or 'sync').strip().lower()
        if eff_mode not in ('sync', 'async'):
            return 422, {'error': 'QIDIAN_INGEST_MODE_INVALID'}, {}
        if eff_mode == 'async' and self.db_store is None:
            return 422, {'error': 'ASYNC_INGEST_REQUIRES_DATABASE'}, {}

        db_src_dom = self.db_store.get_collector_source_domain(source_id) if self.db_store is not None else None
        msg_entries: list[dict] = []
        for m, (mid, msha) in zip(normalized_msgs, msg_hashes):
            eff_ct = m['_eff_content_type']
            attachments = m.get('original_images') or []
            has_text = bool((m.get('raw_text') or '').strip())
            dom = self.source_auth.resolve_domain(
                source_id=source_id,
                source_account_id=m['source_account_id'],
                explicit_domain=m.get('domain') or body.get('domain') or db_src_dom,
                fallback_domain=default_domain,
            )
            sess_id = f"{m['source_account_id']}-{m['conversation_id']}"
            occ_ms = int(_instant(m).timestamp() * 1000)
            seq_val = m.get('source_sequence')
            seq_int = seq_val if isinstance(seq_val, int) and not isinstance(seq_val, bool) else 0
            disp_obj = None
            if has_text or eff_ct in ('image', 'mixed') or bool(attachments):
                peer = m['sender_id'] if m['message_direction'] == 'received' else m['conversation_id']
                imgs_avail = bool(attachments) and all(isinstance(im, dict) and im.get('status') == 'available' for im in attachments)
                disp_obj = {
                    'domain': dom,
                    'message_id': mid,
                    'session_id': sess_id,
                    'conversation_id': m['conversation_id'],
                    'conversation_type': m['_eff_conv_type'],
                    'our_party': m['source_account_id'],
                    'counterparty': peer,
                    'sender_id': m['sender_id'],
                    'message_direction': m['message_direction'],
                    'message_time': m['message_time'],
                    'content_type': eff_ct,
                    'raw_text': m['raw_text'],
                    'images_present': imgs_avail,
                    'original_images': attachments,
                    'source_text_complete': m['source_text_complete'],
                    'source_sequence': m.get('source_sequence'),
                    'reply_to_message_id': m.get('reply_to_message_id'),
                    'reply_reference': m.get('reply_reference'),
                }
            msg_entries.append({
                'message_id': mid,
                'immutable_sha256': msha,
                'domain': dom,
                'session_id': sess_id,
                'occurred_at_ms': occ_ms,
                'source_sequence': seq_int,
                'dispatch_payload': disp_obj,
            })

        batch_canon = hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
        ack_body: dict = {'protocol': 'huaxia.qidian.v1', 'source_id': source_id, 'batch_id': batch_id, 'accepted': True}
        ack_headers = {'X-Huaxia-Batch-ID': batch_id}
        bkey = (source_id, batch_id)
        observed_iso = str(status['observed_at'])

        while True:
            wait_ev: threading.Event | None = None
            with self._qidian_lock:
                if bkey in self._qidian_batches:
                    if self._qidian_batches[bkey] != batch_canon:
                        return 409, {'error': 'BATCH_ID_CONFLICT'}, {}
                    self._qidian_batches.move_to_end(bkey)
                    return 200, ack_body, ack_headers

                inflight_hit = self._qidian_inflight_batches.get(bkey)
                if inflight_hit is not None:
                    if inflight_hit[0] != batch_canon:
                        return 409, {'error': 'BATCH_ID_CONFLICT'}, {}
                    wait_ev = inflight_hit[1]
                else:
                    for mid, msha in msg_hashes:
                        prev_sha = self._qidian_messages.get(mid) or self._qidian_inflight_messages.get(mid)
                        if prev_sha is not None and prev_sha != msha:
                            return 409, {'error': 'MESSAGE_ID_CONTENT_CONFLICT'}, {}

                    if self.db_store is not None:
                        try:
                            db_prep = self.db_store.precheck_or_enqueue_qidian_batch(
                                source_id=source_id,
                                batch_id=batch_id,
                                payload_sha256=batch_canon,
                                status_meta=dict(status),
                                observed_iso=observed_iso,
                                msg_entries=msg_entries,
                                ingest_mode=eff_mode,
                            )
                        except BatchIdConflictError:
                            return 409, {'error': 'BATCH_ID_CONFLICT'}, {}
                        except MessageIdConflictError:
                            return 409, {'error': 'MESSAGE_ID_CONTENT_CONFLICT'}, {}

                        if db_prep['duplicate_batch']:
                            self._put_lru(self._qidian_batches, bkey, batch_canon, self._max_qidian_cache)
                            return 200, ack_body, ack_headers

                        to_dispatch = list(db_prep['to_dispatch'])
                        new_entries = list(db_prep['new_entries'])
                        new_msg_hashes = [(e['message_id'], e['immutable_sha256']) for e in new_entries]

                        if eff_mode == 'async':
                            self._put_lru(self._qidian_batches, bkey, batch_canon, self._max_qidian_cache)
                            for mid, msha in new_msg_hashes:
                                self._put_lru(self._qidian_messages, mid, msha, self._max_qidian_cache)
                            new_mids_set = {e['message_id'] for e in new_entries}
                            for raw_m, ent in zip(normalized_msgs, msg_entries):
                                if ent['domain'] == 'money_market' and ent['message_id'] in new_mids_set:
                                    self.emit_repo_raw_message_once(raw_m, session_id=ent['session_id'], seq_hint=ent['source_sequence'] or 1)
                            self._bg_coordinator.parse_wakeup.notify_all()
                            return 200, {**ack_body, 'ingest_mode': 'async', 'queued_messages': len(to_dispatch)}, ack_headers
                    else:
                        to_dispatch = []
                        new_entries = []
                        new_msg_hashes = []
                        seen_in_batch: set[str] = set()
                        for entry in msg_entries:
                            mid = entry['message_id']
                            msha = entry['immutable_sha256']
                            if mid in self._qidian_messages or mid in self._qidian_inflight_messages or mid in seen_in_batch:
                                continue
                            seen_in_batch.add(mid)
                            new_entries.append(entry)
                            new_msg_hashes.append((mid, msha))
                            if entry['dispatch_payload'] is not None:
                                to_dispatch.append(entry['dispatch_payload'])

                    done_ev = threading.Event()
                    self._qidian_inflight_batches[bkey] = (batch_canon, done_ev)
                    for mid, msha in new_msg_hashes:
                        self._qidian_inflight_messages[mid] = msha
                    break

            if wait_ev is not None:
                wait_ev.wait(timeout=120.0)

        try:
            new_sync_mids = {m_id for m_id, _ in new_msg_hashes}
            for raw_m, ent in zip(normalized_msgs, msg_entries):
                if ent['domain'] == 'money_market' and ent['message_id'] in new_sync_mids:
                    self.emit_repo_raw_message_once(raw_m, session_id=ent['session_id'], seq_hint=ent['source_sequence'] or 1)
            if to_dispatch:
                to_dispatch.sort(
                    key=lambda item: (
                        _instant(item),
                        item.get('source_sequence') if isinstance(item.get('source_sequence'), int) and not isinstance(item.get('source_sequence'), bool) else 0,
                    )
                )
                self.parse_batch(to_dispatch, default_domain=default_domain, reset_before=False)

            if self.db_store is not None:
                self.db_store.finalize_sync_qidian_batch(
                    source_id=source_id,
                    batch_id=batch_id,
                    payload_sha256=batch_canon,
                    message_count=len(msg_entries),
                    status_meta=dict(status),
                    observed_iso=observed_iso,
                    new_entries=new_entries,
                )

            with self._qidian_lock:
                self._put_lru(self._qidian_batches, bkey, batch_canon, self._max_qidian_cache)
                for mid, msha in new_msg_hashes:
                    self._put_lru(self._qidian_messages, mid, msha, self._max_qidian_cache)
                prev_st = self._qidian_status.get(source_id)
                prev_obs = None
                if prev_st and prev_st.get('observed_at'):
                    try:
                        prev_obs = datetime.fromisoformat(str(prev_st['observed_at']).replace('Z', '+00:00'))
                    except Exception:
                        prev_obs = None
                if prev_obs is None or obs >= prev_obs:
                    self._put_lru(self._qidian_status, source_id, dict(status), self._max_sessions)
        finally:
            with self._qidian_lock:
                self._qidian_inflight_batches.pop(bkey, None)
                for mid, _ in new_msg_hashes:
                    self._qidian_inflight_messages.pop(mid, None)
                done_ev.set()

        return 200, ack_body, ack_headers

    def receive_webhook_messages(
        self,
        body: dict,
        *,
        raw_bytes: bytes = b'',
        timestamp_hdr: str | None = None,
        signature_hdr: str | None = None,
        ingest_mode: str = 'sync',
    ) -> tuple[int, dict]:
        """通用第三方系统/OMS 上游 Webhook 接入端点（支持 HMAC-SHA256 验签、单条/批量与同步/异步模式）。"""
        if self.upstream_webhook_secret:
            ok_sig, reason = verify_webhook_signature(
                self.upstream_webhook_secret,
                raw_bytes,
                timestamp_hdr,
                signature_hdr,
            )
            if not ok_sig:
                return 401, {'error': reason}

        source_id = str(body.get('source_id') or 'webhook-external').strip() or 'webhook-external'
        eff_mode = str(ingest_mode or body.get('ingest_mode') or 'sync').strip().lower()
        if eff_mode not in ('sync', 'async'):
            return 422, {'error': 'WEBHOOK_INGEST_MODE_INVALID'}

        raw_msgs = body.get('messages')
        is_single = False
        if raw_msgs is None:
            is_single = True
            raw_msgs = [body]
        if not isinstance(raw_msgs, list) or not raw_msgs:
            return 422, {'error': 'WEBHOOK_MESSAGES_EMPTY'}

        prepared: list[dict] = []
        for idx, item in enumerate(raw_msgs, 1):
            if not isinstance(item, dict):
                return 422, {'error': f'INVALID_MESSAGE_AT_{idx}'}
            merged = dict(item)
            resolved_dom = self.source_auth.resolve_domain(
                source_id=source_id,
                source_account_id=str(merged.get('our_party') or merged.get('source_account_id') or ''),
                explicit_domain=merged.get('domain') or body.get('domain'),
                fallback_domain='spot_bond',
            )
            merged['domain'] = resolved_dom
            prepared.append(merged)

        if eff_mode == 'async':
            if self.db_store is None:
                return 422, {'error': 'ASYNC_INGEST_REQUIRES_DATABASE'}
            batch_id = hashlib.sha256((str(body.get('batch_id') or uuid.uuid4().hex)).encode('utf-8')).hexdigest()[:32]
            now_utc = utc_now_iso()
            entries = []
            for p_item in prepared:
                dom, sid, norm_m = self.normalize_inbound_message(p_item)
                p_disp = {**p_item, 'domain': dom, 'session_id': sid, 'message_id': norm_m['message_id'], 'message_time': norm_m['message_time']}
                try:
                    occ_ms = int(_instant(norm_m).timestamp() * 1000)
                except Exception:
                    occ_ms = epoch_ms_now()
                msha = hashlib.sha256(json.dumps(norm_m, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
                entries.append({
                    'message_id': norm_m['message_id'],
                    'immutable_sha256': msha,
                    'domain': dom,
                    'session_id': sid,
                    'occurred_at_ms': occ_ms,
                    'source_sequence': int(norm_m.get('source_sequence') or 0),
                    'dispatch_payload': p_disp,
                })
            payload_sha = hashlib.sha256(raw_bytes or json.dumps(body, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
            try:
                prep_res = self.db_store.precheck_or_enqueue_qidian_batch(
                    source_id=source_id,
                    batch_id=batch_id,
                    payload_sha256=payload_sha,
                    status_meta={'client_running': True, 'logged_in': True, 'online': True, 'capture_status': 'webhook_ready', 'observed_at': now_utc},
                    observed_iso=now_utc,
                    msg_entries=entries,
                    ingest_mode='async',
                )
            except StorageConflictError as ce:
                return 409, {'error': str(ce)}
            self._bg_coordinator.parse_wakeup.notify_all()
            return 202, {
                'accepted': True,
                'ingest_mode': 'async',
                'source_id': source_id,
                'batch_id': batch_id,
                'queued_messages': len(prep_res['to_dispatch']),
            }

        if is_single:
            return 200, self.parse_message(prepared[0])
        return 200, self.parse_batch(prepared, default_domain=prepared[0]['domain'])

    def db_stats_snapshot(self) -> dict:
        if self.db_store is None:
            return {'enabled': False, 'dialect': 'memory', 'target': 'in-process-ordered-dict'}
        return self.db_store.stats_snapshot()

    def collector_sources_snapshot(self) -> dict:
        sources = self.db_store.list_collector_sources() if self.db_store is not None else [
            {'source_id': sid, **st} for sid, st in self._qidian_status.items()
        ]
        return {
            'qidian_ingest_mode': self.qidian_ingest_mode,
            'routing': self.source_auth.routing_snapshot(),
            'sources': sources,
        }

    def update_source_routing(self, payload: dict) -> dict:
        snap = self.source_auth.update_routing(
            source_domains=payload.get('source_domains'),
            account_domains=payload.get('account_domains'),
            default_domain=payload.get('default_domain'),
        )
        if 'qidian_ingest_mode' in payload and payload['qidian_ingest_mode']:
            qm = str(payload['qidian_ingest_mode']).strip().lower()
            if qm not in ('sync', 'async'):
                raise ValueError('QIDIAN_INGEST_MODE_INVALID')
            self.qidian_ingest_mode = qm
        if self.db_store is not None:
            self.db_store.save_config('source_routing', snap)
            if isinstance(payload.get('source_domains'), dict):
                for sid, dom in payload['source_domains'].items():
                    if str(sid).strip():
                        self.db_store.set_collector_source_domain(str(sid).strip(), str(dom).strip().lower() if dom else None)
        return {'updated': True, 'qidian_ingest_mode': self.qidian_ingest_mode, 'routing': snap}

    def meta_snapshot(self) -> dict:
        return {
            'status': 'ok',
            'service': 'huaxia-msg-receiver',
            'architecture': 'separated-frontend-backend',
            'default_domain': (os.environ.get('DEFAULT_DOMAIN') or 'spot_bond').strip().lower(),
            'demo_step_delay_ms': int(os.environ.get('DEMO_STEP_DELAY_MS') or '2000'),
            'qidian_ingest_mode': self.qidian_ingest_mode,
            'database': self.db_stats_snapshot(),
            'workflows': self.workflows_config_snapshot()['workflows'],
            'downstream': self.pusher.stats_snapshot(),
        }

    def health_snapshot(self) -> dict:
        if self.db_store is not None:
            db_snap = self.db_store.stats_snapshot()
            sess_cnt = db_snap['tables'].get('hx_sessions', 0)
        else:
            db_snap = {'enabled': False, 'dialect': 'memory'}
            with self._registry_lock:
                sess_cnt = len(self._sessions)
        with self._metrics_lock:
            total = self._total_parsed
            peak = self._peak_parallel_sessions
        if self.db_store is not None:
            total = max(total, db_snap.get('tables', {}).get('hx_messages', 0))
        wf_snap = self.workflows_config_snapshot()['workflows']
        return {
            'service': 'huaxia-msg-receiver',
            'status': 'ok',
            'engine_mode': self.engine_mode,
            'spot_dify_connected': self.spot_dify is not None,
            'money_dify_connected': self.money_dify is not None,
            'spot_active_driver': wf_snap['spot_bond']['active_driver'],
            'money_active_driver': wf_snap['money_market']['active_driver'],
            'workflows': wf_snap,
            'max_workers': self.max_workers,
            'sessions_count': sess_cnt,
            'total_messages_parsed': total,
            'peak_parallel_sessions': peak,
            'database': db_snap,
            'qidian_ingest_mode': self.qidian_ingest_mode,
            'downstream': self.pusher.stats_snapshot(),
            'mq': self.mq_publisher.stats_snapshot(),
            'es_fuzzy': {
                'driver': self.es_service.status_snapshot(preview_per_type=0)['driver'],
                'es_index': self.es_service.es_index,
                'sync_dir': str(self.es_service.sync_dir or ''),
                'sync_scheduler': self.es_service.status_snapshot(preview_per_type=0).get('sync_scheduler', {}),
                'counts_by_type': self.es_service.counts_by_type(),
            },
            'timestamp': utc_now_iso(),
        }


def _resolve_allowed_cors_origin(origin_hdr: str | None) -> str | None:
    """仅当请求 Origin 为本地回环（localhost / 127.0.0.1 / [::1]）或匹配环境变量 MSG_RECEIVER_CORS_ORIGIN 时回显该 Origin。"""
    origin = (origin_hdr or '').strip()
    if not origin or any(ch in origin for ch in ('\r', '\n', '\x00')):
        return None
    env_allowed = (os.environ.get('MSG_RECEIVER_CORS_ORIGIN') or '').strip()
    if env_allowed:
        whitelist = {item.strip() for item in env_allowed.split(',') if item.strip()}
        if origin in whitelist:
            return origin
    parts = urllib.parse.urlsplit(origin)
    if (
        parts.scheme.lower() in ('http', 'https')
        and (parts.hostname or '').lower() in ('localhost', '127.0.0.1', '::1')
        and not parts.path
        and not parts.query
        and not parts.fragment
        and parts.username is None
    ):
        return origin
    return None


class MsgReceiverHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_timeout = 60

    def finish_request(self, request, client_address) -> None:
        request.settimeout(self.request_timeout)
        super().finish_request(request, client_address)


def make_receiver_handler(hub: SessionEngineHub, api_token: str | None = None):
    preset_catalog = build_preset_catalog()
    preset_map = build_presets()

    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = 'HuaxiaMsgReceiver/2.0'
        sys_version = ''

        def log_message(self, fmt, *args):
            return

        def _authenticate(self, *, allow_source_token: bool = False) -> tuple[bool, str | None]:
            auth_hdr = self.headers.get('Authorization', '')
            x_key = (self.headers.get('X-API-Key') or '').strip()
            if not auth_hdr and x_key:
                auth_hdr = f'Bearer {x_key}'
            gw_src = self.headers.get('X-Huaxia-Verified-Source')

            if allow_source_token and hub.source_auth.has_dedicated_source_keys():
                ok_src, bound_src = hub.source_auth.authenticate_http_request(
                    auth_hdr,
                    gw_src,
                    allow_source_token=True,
                )
                if ok_src:
                    return True, bound_src
                if not api_token:
                    return False, None

            if api_token:
                ok_adm = auth_hdr == f'Bearer {api_token}'
                if not ok_adm:
                    return False, None
                return True, (gw_src.strip() if gw_src else None)

            return hub.source_auth.authenticate_http_request(
                auth_hdr,
                gw_src,
                allow_source_token=allow_source_token,
            )

        def _check_auth(self) -> bool:
            ok, _ = self._authenticate(allow_source_token=False)
            return ok

        def _write_cors_headers(self) -> None:
            allowed_origin = _resolve_allowed_cors_origin(self.headers.get('Origin'))
            if allowed_origin:
                self.send_header('Access-Control-Allow-Origin', allowed_origin)
                self.send_header('Vary', 'Origin')
                self.send_header(
                    'Access-Control-Allow-Headers',
                    'Content-Type, Authorization, X-API-Key, Idempotency-Key, X-Huaxia-Timestamp, X-Huaxia-Signature',
                )
                self.send_header('Access-Control-Allow-Methods', 'GET, POST, PUT, DELETE, OPTIONS')

        def _send_bytes(
            self,
            code: int,
            content_type: str,
            raw: bytes,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(raw)))
            self._write_cors_headers()
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            self.end_headers()
            self.wfile.write(raw)

        def _send_json(self, code: int, obj: dict, extra_headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode('utf-8')
            self._send_bytes(code, 'application/json; charset=utf-8', raw, extra_headers=extra_headers)

        def _read_raw_body(self, *, allow_empty: bool = False) -> bytes | None:
            try:
                length = int(self.headers.get('Content-Length') or '0')
            except ValueError:
                self._send_json(400, {'error': 'INVALID_CONTENT_LENGTH'})
                return None
            if length < 0 or (length == 0 and not allow_empty) or length > 160 * 1024 * 1024:
                self._send_json(400, {'error': 'INVALID_CONTENT_LENGTH'})
                return None
            return self.rfile.read(length) if length > 0 else b''

        def _parse_json_bytes(self, raw_bytes: bytes) -> dict | None:
            try:
                val = json.loads(
                    raw_bytes.decode('utf-8'),
                    parse_constant=lambda _c: (_ for _ in ()).throw(ValueError('NON_STANDARD_JSON_CONSTANT')),
                )
                if not isinstance(val, dict):
                    self._send_json(422, {'error': 'JSON_OBJECT_REQUIRED'})
                    return None
                return val
            except Exception:
                self._send_json(400, {'error': 'INVALID_JSON'})
                return None

        def _read_json(self) -> dict | None:
            raw_bytes = self._read_raw_body(allow_empty=False)
            if raw_bytes is None:
                return None
            return self._parse_json_bytes(raw_bytes)

        def do_OPTIONS(self):
            self.send_response(204)
            self._write_cors_headers()
            self.end_headers()

        def do_DELETE(self):
            if not self._check_auth():
                return self._send_json(401, {'error': 'UNAUTHORIZED'})
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            if path.startswith('/v1/sessions/'):
                parts = [urllib.parse.unquote(p) for p in path[len('/v1/sessions/'):].split('/') if p]
                if len(parts) == 2:
                    purge = ((qs.get('purge') or ['0'])[0]) in ('1', 'true', 'yes')
                    removed = hub.reset_session(parts[0], parts[1], purge=purge)
                    return self._send_json(200, {'reset': True, 'purged': purge, 'existed': removed, 'domain': parts[0], 'session_id': parts[1]})
            return self._send_json(404, {'error': 'NOT_FOUND'})

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            if path in ('/healthz', '/v1/health'):
                return self._send_json(200, hub.health_snapshot())
            if path in ('/v1/templates/import.xlsx', '/v1/templates/import.csv') or path.startswith('/v1/entities/es-samples/'):
                # 下载模板与公开示例文件允许前端直接 `<a href>` 或带 token 下载
                if api_token:
                    q_tok = (qs.get('api_key') or [''])[0]
                    if not self._check_auth() and q_tok != api_token:
                        return self._send_json(401, {'error': 'UNAUTHORIZED'})
                if path == '/v1/templates/import.xlsx':
                    return self._send_bytes(
                        200,
                        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                        build_template_xlsx_bytes(),
                        {'Content-Disposition': 'attachment; filename="huaxia_chat_import_template.xlsx"'},
                    )
                if path == '/v1/templates/import.csv':
                    return self._send_bytes(
                        200,
                        'text/csv; charset=utf-8',
                        build_template_csv_bytes(),
                        {'Content-Disposition': 'attachment; filename="huaxia_chat_import_template.csv"'},
                    )
                kind = path[len('/v1/entities/es-samples/'):].strip().lower()
                sample = read_es_sample_bytes(kind)
                if sample is None:
                    return self._send_json(404, {'error': 'SAMPLE_NOT_FOUND'})
                fname, sbytes = sample
                return self._send_bytes(
                    200,
                    'text/plain; charset=utf-8',
                    sbytes,
                    {'Content-Disposition': f'attachment; filename="{fname}"'},
                )

            if path == '/v1/mq/ws':
                if api_token:
                    q_tok = (qs.get('api_key') or [''])[0]
                    if not self._check_auth() and q_tok != api_token:
                        return self._send_json(401, {'error': 'UNAUTHORIZED'})
                return hub.ws_hub.serve_http_upgrade(self, qs)

            if not self._check_auth():
                return self._send_json(401, {'error': 'UNAUTHORIZED'})
            if path == '/v1/mq/messages':
                try:
                    lim = int((qs.get('limit') or ['100'])[0])
                    off = int((qs.get('offset') or ['0'])[0])
                except ValueError:
                    return self._send_json(422, {'error': 'LIMIT_PARAM_INVALID'})
                return self._send_json(200, {
                    'messages': hub.mq_publisher.list_messages(
                        domain=((qs.get('domain') or [''])[0]).strip() or None,
                        topic=((qs.get('topic') or [''])[0]).strip() or None,
                        route=((qs.get('route') or [''])[0]).strip() or None,
                        session_id=((qs.get('session_id') or [''])[0]).strip() or None,
                        status=((qs.get('status') or [''])[0]).strip() or None,
                        order_by_send_time=True,
                        limit=lim,
                        offset=off,
                    ),
                    'stats': hub.mq_publisher.stats_snapshot(),
                })
            if path == '/v1/meta':
                return self._send_json(200, hub.meta_snapshot())
            if path == '/v1/db/stats':
                return self._send_json(200, hub.db_stats_snapshot())
            if path == '/v1/presets':
                dom_filter = ((qs.get('domain') or [''])[0]).strip().lower()
                items = [p for p in preset_catalog if not dom_filter or p['domain'] == dom_filter]
                return self._send_json(200, {'presets': items})
            if path == '/v1/qidian/sources':
                return self._send_json(200, hub.collector_sources_snapshot())
            if path == '/v1/workflows/config':
                return self._send_json(200, hub.workflows_config_snapshot())
            if path == '/v1/entities/es-status':
                try:
                    preview = int((qs.get('preview') or ['8'])[0])
                except ValueError:
                    return self._send_json(422, {'error': 'PREVIEW_PARAM_INVALID'})
                return self._send_json(200, hub.es_service.status_snapshot(preview_per_type=max(0, min(preview, 50))))
            if path == '/v1/entities/by-pk':
                et = ((qs.get('entity_type') or [''])[0]).strip()
                pk = ((qs.get('primary_key') or [''])[0]).strip()
                if not et or not pk:
                    return self._send_json(422, {'error': 'ENTITY_TYPE_AND_PRIMARY_KEY_REQUIRED'})
                hit = hub.es_service.lookup_by_primary_key(et, pk)
                if hit is None:
                    return self._send_json(404, {'error': 'ENTITY_NOT_FOUND', 'entity_type': et, 'primary_key': pk})
                return self._send_json(200, {'entity': hit})
            if path == '/v1/sessions':
                dom_f = ((qs.get('domain') or [''])[0]).strip().lower() or None
                try:
                    lim = int((qs.get('limit') or ['200'])[0]) if 'limit' in qs else None
                    off = int((qs.get('offset') or ['0'])[0])
                except ValueError:
                    return self._send_json(422, {'error': 'LIMIT_PARAM_INVALID'})
                return self._send_json(200, {'sessions': hub.list_sessions(domain=dom_f, limit=lim, offset=off)})
            if path.startswith('/v1/sessions/'):
                parts = [urllib.parse.unquote(p) for p in path[len('/v1/sessions/'):].split('/') if p]
                if len(parts) == 2:
                    detail = hub.get_session_detail(parts[0], parts[1])
                    if detail is None:
                        return self._send_json(404, {'error': 'SESSION_NOT_FOUND'})
                    return self._send_json(200, detail)
            if path == '/v1/messages':
                if hub.db_store is None:
                    return self._send_json(200, {'total': 0, 'limit': 50, 'offset': 0, 'items': [], 'db_enabled': False})
                try:
                    lim = int((qs.get('limit') or ['50'])[0])
                    off = int((qs.get('offset') or ['0'])[0])
                except ValueError:
                    return self._send_json(422, {'error': 'LIMIT_PARAM_INVALID'})
                res = hub.db_store.query_messages(
                    domain=((qs.get('domain') or [''])[0]).strip() or None,
                    session_id=((qs.get('session_id') or [''])[0]).strip() or None,
                    status=((qs.get('status') or [''])[0]).strip() or None,
                    keyword=((qs.get('q') or [''])[0]).strip() or None,
                    limit=lim,
                    offset=off,
                )
                return self._send_json(200, res)
            if path == '/v1/inquiries':
                if hub.db_store is None:
                    return self._send_json(200, {'total': 0, 'limit': 50, 'offset': 0, 'items': [], 'db_enabled': False})
                try:
                    lim = int((qs.get('limit') or ['50'])[0])
                    off = int((qs.get('offset') or ['0'])[0])
                except ValueError:
                    return self._send_json(422, {'error': 'LIMIT_PARAM_INVALID'})
                raw_deal = ((qs.get('is_deal') or [''])[0]).strip().lower()
                is_deal_f = None if not raw_deal else (raw_deal in ('1', 'true', 'yes'))
                res = hub.db_store.query_inquiries(
                    domain=((qs.get('domain') or [''])[0]).strip() or None,
                    session_id=((qs.get('session_id') or [''])[0]).strip() or None,
                    status=((qs.get('status') or [''])[0]).strip() or None,
                    bond_code=((qs.get('bond_code') or [''])[0]).strip() or None,
                    is_deal=is_deal_f,
                    limit=lim,
                    offset=off,
                )
                return self._send_json(200, res)
            if path.startswith('/v1/inquiries/') and path.endswith('/revisions'):
                middle = path[len('/v1/inquiries/') : -len('/revisions')].strip('/')
                parts = [urllib.parse.unquote(p) for p in middle.split('/') if p]
                if len(parts) == 3:
                    if hub.db_store is None:
                        return self._send_json(200, {'revisions': []})
                    revs = hub.db_store.get_inquiry_revisions(parts[0], parts[1], parts[2])
                    return self._send_json(200, {'revisions': revs})
            if path == '/v1/deliveries':
                route = (qs.get('route') or [None])[0]
                sid = (qs.get('session_id') or [None])[0]
                dom_f = ((qs.get('domain') or [''])[0]).strip() or None
                st_f = ((qs.get('status') or [''])[0]).strip() or None
                try:
                    limit = int((qs.get('limit') or ['100'])[0])
                    offset = int((qs.get('offset') or ['0'])[0])
                except ValueError:
                    return self._send_json(422, {'error': 'LIMIT_PARAM_INVALID'})
                return self._send_json(200, {
                    'deliveries': hub.pusher.list_deliveries(
                        route=route,
                        session_id=sid,
                        limit=limit,
                        domain=dom_f,
                        status=st_f,
                        offset=offset,
                    ),
                    'stats': hub.pusher.stats_snapshot(),
                })
            return self._send_json(404, {'error': 'NOT_FOUND'})

        def do_POST(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            # 1. 上游通用 Webhook 接入（允许使用 HMAC 签名鉴权或 Bearer Token）
            if path == '/v1/integrations/webhook/messages':
                if not hub.upstream_webhook_secret and not self._check_auth():
                    return self._send_json(401, {'error': 'UNAUTHORIZED'})
                raw_wh = self._read_raw_body(allow_empty=False)
                if raw_wh is None:
                    return
                body_wh = self._parse_json_bytes(raw_wh)
                if body_wh is None:
                    return
                mode_q = ((qs.get('mode') or [''])[0]).strip().lower() or None
                try:
                    w_code, w_obj = hub.receive_webhook_messages(
                        body_wh,
                        raw_bytes=raw_wh,
                        timestamp_hdr=self.headers.get('X-Huaxia-Timestamp'),
                        signature_hdr=self.headers.get('X-Huaxia-Signature'),
                        ingest_mode=mode_q or str(body_wh.get('ingest_mode') or 'sync'),
                    )
                    return self._send_json(w_code, w_obj)
                except (ValueError, FileNotFoundError) as ve:
                    return self._send_json(422, {'error': str(ve)})
                except Exception as exc:
                    hub.logger.exception('[ERROR] unhandled exception on %s', path)
                    return self._send_json(500, {'error': f'{type(exc).__name__}:{exc}'})

            # 2. 企点批次、标准采集端 /v1/messages 与实体模糊匹配支持多席位专属密钥鉴权
            allow_src_tok = path in ('/v1/qidian/batches', '/v1/messages', '/v1/entities/fuzzy-match', '/v1/es/fuzzy-match')
            authed, bound_source = self._authenticate(allow_source_token=allow_src_tok)
            if not authed:
                return self._send_json(401, {'error': 'UNAUTHORIZED'})

            if path == '/v1/mq/drain' or (path.startswith('/v1/mq/messages/') and path.endswith('/retry')):
                raw_mq_opt = self._read_raw_body(allow_empty=True)
                if raw_mq_opt is None:
                    return
                body_mq_opt = self._parse_json_bytes(raw_mq_opt) if raw_mq_opt else {}
                if body_mq_opt is None:
                    return
                if path == '/v1/mq/drain':
                    return self._send_json(200, hub.mq_publisher.drain(max_items=int(body_mq_opt.get('max_items') or 100)))
                mq_id = urllib.parse.unquote(path[len('/v1/mq/messages/') : -len('/retry')].strip('/'))
                retried_mq = hub.mq_publisher.retry_by_id(mq_id)
                if retried_mq is None:
                    return self._send_json(404, {'error': 'MQ_MESSAGE_NOT_FOUND'})
                return self._send_json(200, {'retried': True, 'mq_message': retried_mq})

            if path == '/v1/entities/es-sync-upload':
                raw_bin = self._read_raw_body(allow_empty=False)
                if raw_bin is None:
                    return
                fname = (qs.get('filename') or ['upload.zip'])[0]
                replace_t = ((qs.get('replace_type') or ['1'])[0]) != '0'
                push_rem = ((qs.get('push_remote') or ['1'])[0]) != '0'
                ok_pres = ((qs.get('ok_present') or ['0'])[0]) == '1'
                is_zip = fname.lower().endswith('.zip') or raw_bin[:4] == b'PK\x03\x04'
                upload_item: dict = {'filename': fname, 'content': raw_bin}
                if not is_zip:
                    upload_item['ok_file_present'] = ok_pres
                enforce_ok = True if hub.es_service.require_ok_file else None
                try:
                    sync_res = hub.es_service.sync_files_payload(
                        [upload_item],
                        replace_type=replace_t,
                        push_remote=push_rem,
                        enforce_ok_file=enforce_ok,
                    )
                    return self._send_json(200, sync_res)
                except (ValueError, FileNotFoundError) as ve:
                    return self._send_json(422, {'error': str(ve)})
                except Exception as exc:
                    hub.logger.exception('[ERROR] unhandled exception on %s', path)
                    return self._send_json(500, {'error': f'{type(exc).__name__}:{exc}'})

            if path in ('/v1/imports/parse-file', '/v1/imports/batch-file'):
                raw_file = self._read_raw_body(allow_empty=False)
                if raw_file is None:
                    return
                fname = (qs.get('filename') or [''])[0]
                try:
                    msgs = decode_uploaded_messages(fname, raw_file)
                    if path == '/v1/imports/parse-file':
                        return self._send_json(200, {'messages': msgs, 'count': len(msgs)})
                    dom = ((qs.get('domain') or ['spot_bond'])[0]).strip() or 'spot_bond'
                    reset_before = ((qs.get('reset') or ['1'])[0]) == '1'
                    out = hub.parse_batch(msgs, default_domain=dom, reset_before=reset_before)
                    return self._send_json(200, out)
                except ValueError as ve:
                    return self._send_json(422, {'error': str(ve)})
                except Exception as exc:
                    hub.logger.exception('[ERROR] unhandled exception on %s', path)
                    return self._send_json(500, {'error': f'{type(exc).__name__}:{exc}'})

            if path in ('/v1/deliveries/drain', '/v1/qidian/drain') or (
                path.startswith('/v1/deliveries/') and path.endswith('/retry')
            ):
                raw_opt = self._read_raw_body(allow_empty=True)
                if raw_opt is None:
                    return
                body_opt = self._parse_json_bytes(raw_opt) if raw_opt else {}
                if body_opt is None:
                    return
                try:
                    if path == '/v1/deliveries/drain':
                        cnt = hub._bg_coordinator.drain_deliver(max_items=int(body_opt.get('max_items') or 100))
                        return self._send_json(200, {'drained': cnt, 'stats': hub.pusher.stats_snapshot()})
                    if path == '/v1/qidian/drain':
                        res_d = hub.drain_async_queues(max_items=int(body_opt.get('max_items') or 200))
                        return self._send_json(200, res_d)
                    did = urllib.parse.unquote(path[len('/v1/deliveries/') : -len('/retry')].strip('/'))
                    retried = hub.pusher.retry_delivery_by_id(did)
                    if retried is None:
                        return self._send_json(404, {'error': 'DELIVERY_NOT_FOUND'})
                    return self._send_json(200, {'retried': True, 'delivery': retried})
                except ValueError as ve:
                    return self._send_json(422, {'error': str(ve)})

            body = self._read_json()
            if body is None:
                return
            try:
                if path == '/v1/messages':
                    parse_q = ((qs.get('parse') or ['1'])[0]).strip().lower() not in ('0', 'false', 'no')
                    m_code, m_obj = hub.receive_collector_raw_message(
                        body,
                        authed_source_id=bound_source,
                        parse=parse_q,
                    )
                    return self._send_json(m_code, m_obj)
                if path == '/v1/qidian/batches':
                    mode_q = ((qs.get('mode') or [''])[0]).strip().lower() or None
                    q_code, q_obj, q_hdrs = hub.receive_qidian_batch(
                        body,
                        authed_source_id=bound_source,
                        ingest_mode=mode_q,
                    )
                    return self._send_json(q_code, q_obj, extra_headers=q_hdrs)
                if path == '/v1/qidian/sources/routing':
                    return self._send_json(200, hub.update_source_routing(body))
                if path == '/v1/imports/parse-text':
                    msgs = parse_four_column_text(body.get('text') or '')
                    return self._send_json(200, {'messages': msgs, 'count': len(msgs)})
                if path == '/v1/imports/batch-text':
                    msgs = parse_four_column_text(body.get('text') or '')
                    out = hub.parse_batch(
                        msgs,
                        default_domain=str(body.get('domain') or 'spot_bond'),
                        reset_before=bool(body.get('reset_before', True)),
                    )
                    return self._send_json(200, out)
                if path == '/v1/presets/run':
                    pid = str(body.get('preset_id') or '')
                    if pid not in preset_map:
                        return self._send_json(404, {'error': f'UNKNOWN_PRESET:{pid}'})
                    dom, msgs = preset_map[pid]
                    out = hub.parse_batch(msgs, default_domain=dom, reset_before=True)
                    return self._send_json(200, {'domain': dom, 'preset_id': pid, 'batch': out})
                if path == '/v1/messages/parse':
                    out = hub.parse_message(body)
                    return self._send_json(200, out)
                if path == '/v1/sessions/batch-parse':
                    out = hub.parse_batch(
                        body.get('messages') or [],
                        default_domain=str(body.get('domain') or 'spot_bond'),
                        default_session_id=body.get('session_id'),
                        reset_before=bool(body.get('reset_before', False)),
                    )
                    return self._send_json(200, out)
                if path == '/v1/sessions/reset':
                    dom = str(body.get('domain') or 'spot_bond')
                    sid = str(body.get('session_id') or '')
                    purge = bool(body.get('purge', False))
                    removed = hub.reset_session(dom, sid, purge=purge)
                    return self._send_json(200, {'reset': True, 'purged': purge, 'existed': removed, 'domain': dom, 'session_id': sid})
                if path == '/v1/downstream/config':
                    urls = hub.pusher.update_endpoints(
                        inquiry_url=body.get('inquiry_url'),
                        deal_url=body.get('deal_url'),
                        batch_quote_url=body.get('batch_quote_url'),
                        money_result_url=body.get('money_result_url'),
                    )
                    if hub.db_store is not None:
                        hub.db_store.save_config('downstream_endpoints', urls)
                    return self._send_json(200, {'updated': True, 'endpoints': urls})
                if path == '/v1/workflows/config':
                    snap = hub.update_workflows_config(body)
                    return self._send_json(200, {'updated': True, **snap})
                if path == '/v1/workflows/probe':
                    probe_res = hub.probe_workflow(body)
                    return self._send_json(200, probe_res)
                if path in ('/v1/entities/fuzzy-match', '/v1/es/fuzzy-match'):
                    match_res = hub.es_service.fuzzy_match(body)
                    return self._send_json(200, match_res)
                if path == '/v1/entities/es-sync':
                    req_ok = (
                        bool(body['require_ok_file'])
                        if 'require_ok_file' in body and body['require_ok_file'] is not None
                        else hub.es_service.require_ok_file
                    )
                    if isinstance(body.get('files'), list) and body['files']:
                        sync_res = hub.es_service.sync_files_payload(
                            body['files'],
                            replace_type=bool(body.get('replace_type', True)),
                            push_remote=bool(body.get('push_remote', True)),
                            enforce_ok_file=True if req_ok else None,
                        )
                    elif body.get('mode') == 'database' or (
                        body.get('mode') is None
                        and not body.get('sync_dir')
                        and hub.es_service.source_mode in ('db_schedule', 'db_direct')
                    ):
                        sync_res = hub.es_service.sync_from_database(
                            push_remote=bool(body.get('push_remote', True)),
                            force_refresh=True,
                        )
                    elif body.get('mode') == 'samples':
                        sample_dir = ROOT / 'datasets' / 'es_sync_samples'
                        sync_res = hub.es_service.sync_from_directory(sample_dir, push_remote=bool(body.get('push_remote', True)))
                    elif body.get('mode') == 'benchmark':
                        bench_dir = ROOT / 'datasets' / 'public_financial_fuzzy_benchmark'
                        sync_res = hub.es_service.sync_from_directory(bench_dir, push_remote=bool(body.get('push_remote', True)))
                    else:
                        raw_sdir_in = body.get('sync_dir')
                        if raw_sdir_in is not None and str(raw_sdir_in) != '':
                            if any(ch in str(raw_sdir_in) for ch in ('\x00', '\r', '\n')):
                                raise ValueError('ES_SYNC_DIR_FORBIDDEN')
                            raw_sdir = str(raw_sdir_in).strip()
                            sdir = validate_es_sync_dir(raw_sdir, base_root=ROOT) if raw_sdir else None
                        else:
                            sdir = None
                        sdate = (body.get('sync_date') or '').strip() or None
                        sync_res = hub.es_service.sync_from_directory(
                            sdir,
                            target_date=sdate,
                            push_remote=bool(body.get('push_remote', True)),
                            require_ok_file=req_ok,
                        )
                    return self._send_json(200, sync_res)
                if path == '/v1/entities/db-probe':
                    if isinstance(body.get('master_db'), dict):
                        tmp_db = MasterDataDbSource.from_env()
                        tmp_db.update_settings(hub.es_service.db_source.public_config_snapshot())
                        if hub.es_service.db_source.password:
                            tmp_db.password = hub.es_service.db_source.password
                        tmp_db.update_settings(body['master_db'])
                        probe_res = tmp_db.probe_connection()
                    else:
                        probe_res = hub.es_service.db_source.probe_connection()
                    return self._send_json(200, probe_res)
                if path == '/v1/entities/es-config':
                    raw_cfg_dir = body.get('sync_dir')
                    resolved_cfg_dir: Path | str | None = None
                    if raw_cfg_dir is not None:
                        s_raw = str(raw_cfg_dir)
                        if any(ch in s_raw for ch in ('\x00', '\r', '\n')):
                            raise ValueError('ES_SYNC_DIR_FORBIDDEN')
                        s_cfg = s_raw.strip()
                        resolved_cfg_dir = validate_es_sync_dir(s_cfg, base_root=ROOT) if s_cfg else ''
                    snap = hub.es_service.update_config(
                        es_base_url=body.get('es_base_url'),
                        es_index=body.get('es_index'),
                        es_api_key=body.get('es_api_key'),
                        sync_dir=resolved_cfg_dir,
                        sync_schedule=body.get('sync_schedule'),
                        require_ok_file=body.get('require_ok_file'),
                        source_mode=body.get('source_mode'),
                        master_db=body.get('master_db') if isinstance(body.get('master_db'), dict) else None,
                    )
                    if hub.db_store is not None and (body.get('source_mode') is not None or isinstance(body.get('master_db'), dict)):
                        saved_db_cfg = hub.es_service.db_source.public_config_snapshot()
                        saved_db_cfg.pop('password_masked', None)
                        saved_db_cfg.pop('password_configured', None)
                        saved_db_cfg.pop('configured', None)
                        if hub.es_service.db_source.password:
                            saved_db_cfg['password'] = hub.es_service.db_source.password
                        hub.db_store.save_config('master_data_fuzzy_config', {
                            'source_mode': hub.es_service.source_mode,
                            'master_db': saved_db_cfg,
                        })
                    if body.get('persist_env') and hub.env_file_path:
                        raw_dir_to_save = str(raw_cfg_dir).strip() if raw_cfg_dir is not None else str(hub.es_service.sync_dir or '')
                        env_updates = {
                            'MASTER_DATA_SOURCE_MODE': hub.es_service.source_mode,
                            'MASTER_DB_DIALECT': hub.es_service.db_source.dialect,
                            'MASTER_DB_HOST': hub.es_service.db_source.host,
                            'MASTER_DB_PORT': str(hub.es_service.db_source.port),
                            'MASTER_DB_DATABASE': hub.es_service.db_source.database,
                            'MASTER_DB_SERVICE_NAME': hub.es_service.db_source.service_name,
                            'MASTER_DB_SID': hub.es_service.db_source.sid,
                            'MASTER_DB_USER': hub.es_service.db_source.user,
                            'MASTER_DB_INCLUDE_INACTIVE': 'true' if hub.es_service.db_source.include_inactive else 'false',
                            'MASTER_DB_CACHE_TTL_SECONDS': str(hub.es_service.db_source.cache_ttl_seconds),
                            'MASTER_DB_TABLES_JSON': json.dumps(hub.es_service.db_source.table_mappings, ensure_ascii=False),
                            'ES_SYNC_DIR': raw_dir_to_save,
                            'ES_SYNC_SCHEDULE': snap.get('sync_scheduler', {}).get('schedule_raw', ''),
                            'ES_SYNC_REQUIRE_OK': 'true' if hub.es_service.require_ok_file else 'false',
                            'ES_BASE_URL': hub.es_service.es_base_url,
                            'ES_INDEX': hub.es_service.es_index,
                            'ES_API_KEY': hub.es_service.es_api_key,
                        }
                        if hub.es_service.db_source.password:
                            env_updates['MASTER_DB_PASSWORD'] = hub.es_service.db_source.password
                        persist_env_updates(hub.env_file_path, env_updates)
                    return self._send_json(200, {'updated': True, **snap})
            except (ValueError, FileNotFoundError) as ve:
                return self._send_json(422, {'error': str(ve)})
            except Exception as exc:
                hub.logger.exception('[ERROR] unhandled exception on %s', path)
                return self._send_json(500, {'error': f'{type(exc).__name__}:{exc}'})
            return self._send_json(404, {'error': 'NOT_FOUND'})

    return Handler


def build_hub_from_env(logger: logging.Logger, env_file_path: Path | None = None, *, start_background_tasks: bool = True) -> SessionEngineHub:
    for env_dsl_key in ('DIFY_SPOT_BOND_DSL_PATH', 'DIFY_MONEY_DSL_PATH'):
        raw_env_dsl = (os.environ.get(env_dsl_key) or '').strip()
        if raw_env_dsl and not any(ch in raw_env_dsl for ch in ('\x00', '\r', '\n')):
            p_dsl = Path(raw_env_dsl)
            res_dsl = (p_dsl if p_dsl.is_absolute() else (ROOT / p_dsl)).resolve()
            if not _is_forbidden_sensitive_path(p_dsl, res_dsl, raw_is_abs=p_dsl.is_absolute()):
                _INITIAL_ENV_DSL_DIRS.add(res_dsl.parent)
    raw_data_dir = os.environ.get('MSG_RECEIVER_DATA_DIR', str(ROOT / 'outputs' / 'msg_receiver_runtime'))
    data_dir = Path(raw_data_dir) if Path(raw_data_dir).is_absolute() else (ROOT / raw_data_dir)
    db_store = build_relational_store_from_env(default_data_dir=data_dir)
    source_auth = SourceAuthRegistry.from_env()
    pusher = ThreeRouteDownstreamPusher(
        inquiry_url=os.environ.get('DOWNSTREAM_INQUIRY_URL'),
        deal_url=os.environ.get('DOWNSTREAM_DEAL_URL'),
        batch_quote_url=os.environ.get('DOWNSTREAM_BATCH_QUOTE_URL'),
        money_result_url=os.environ.get('DOWNSTREAM_MONEY_URL'),
        api_key=os.environ.get('DOWNSTREAM_API_KEY', 'huaxia-downstream-token'),
        signing_secret=os.environ.get('DOWNSTREAM_SIGNING_SECRET'),
        timeout=int(os.environ.get('DOWNSTREAM_TIMEOUT_SECONDS', '10')),
        max_attempts=int(os.environ.get('OUTBOX_MAX_ATTEMPTS', '8')),
        retry_base_ms=int(os.environ.get('OUTBOX_RETRY_BASE_MS', '1500')),
        ca_file=os.environ.get('HTTP_CA_FILE'),
        db_store=db_store,
        logger=logger,
    )
    raw_es_sync = (os.environ.get('ES_SYNC_DIR') or os.environ.get('SYNC_DATA_DIR') or '').strip()
    if raw_es_sync:
        es_sync_dir = Path(raw_es_sync) if Path(raw_es_sync).is_absolute() else (ROOT / raw_es_sync)
    else:
        es_sync_dir = ROOT / 'datasets' / 'es_sync_samples'
    es_require_ok = (os.environ.get('ES_SYNC_REQUIRE_OK') or '').strip().lower() in ('1', 'true', 'yes')
    es_sync_schedule = (os.environ.get('ES_SYNC_SCHEDULE') or '').strip()
    es_srv = EsFuzzyService(
        es_base_url=os.environ.get('ES_BASE_URL'),
        es_index=os.environ.get('ES_INDEX', 'huaxia_entity_master'),
        es_api_key=os.environ.get('ES_API_KEY'),
        es_timeout=int(os.environ.get('ES_TIMEOUT_SECONDS', '10')),
        sync_dir=es_sync_dir,
        sync_schedule=es_sync_schedule,
        require_ok_file=es_require_ok,
        auto_start_scheduler=start_background_tasks,
        storage_path=data_dir / 'es_local_index.json',
        ca_file=os.environ.get('HTTP_CA_FILE'),
        index_schema_path=_resolve_entity_index_schema_path(),
        source_mode=os.environ.get('MASTER_DATA_SOURCE_MODE', 'file_schedule'),
        db_source=MasterDataDbSource.from_env(),
    )
    global_mode = os.environ.get('ENGINE_MODE', 'auto').strip().lower()
    return SessionEngineHub(
        engine_mode=global_mode,
        spot_mode=os.environ.get('DIFY_SPOT_BOND_MODE') or global_mode,
        spot_dify_url=os.environ.get('DIFY_SPOT_BOND_BASE_URL'),
        spot_dify_key=os.environ.get('DIFY_SPOT_BOND_API_KEY'),
        spot_workflow_name=os.environ.get('DIFY_SPOT_BOND_WORKFLOW_NAME', '华夏现券多券上下文识别'),
        spot_dsl_path=os.environ.get('DIFY_SPOT_BOND_DSL_PATH', 'dify/huaxia-spot-bond-context.yml'),
        spot_timeout=int(os.environ.get('DIFY_SPOT_BOND_TIMEOUT_SECONDS', '120')),
        money_mode=os.environ.get('DIFY_MONEY_MODE') or global_mode,
        money_dify_url=os.environ.get('DIFY_MONEY_BASE_URL') or os.environ.get('DIFY_BASE_URL'),
        money_dify_key=os.environ.get('DIFY_MONEY_API_KEY') or os.environ.get('DIFY_API_KEY'),
        money_workflow_name=os.environ.get('DIFY_MONEY_WORKFLOW_NAME', '华夏资金上下文识别'),
        money_dsl_path=os.environ.get('DIFY_MONEY_DSL_PATH', 'dify/huaxia-context.yml'),
        money_timeout=int(os.environ.get('DIFY_MONEY_TIMEOUT_SECONDS', '120')),
        ca_file=os.environ.get('HTTP_CA_FILE'),
        env_file_path=env_file_path,
        max_workers=int(os.environ.get('PARSE_WORKERS', '8')),
        pusher=pusher,
        es_service=es_srv,
        db_store=db_store,
        source_auth=source_auth,
        qidian_ingest_mode=os.environ.get('QIDIAN_INGEST_MODE', 'sync'),
        upstream_webhook_secret=os.environ.get('UPSTREAM_WEBHOOK_SECRET'),
        start_background_workers=start_background_tasks,
        journal_path=data_dir / 'sessions_journal.jsonl',
        logger=logger,
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='华夏理财（现券+资金）独立纯后端消息接收与实时 Dify/DSL 解析服务')
    ap.add_argument('--env-file', default=os.environ.get('MSG_RECEIVER_ENV_FILE', 'msg_receiver.env'))
    ap.add_argument('--host', default=None)
    ap.add_argument('--port', type=int, default=None)
    ap.add_argument('--log-dir', default=None)
    ap.add_argument('--check-config', action='store_true', help='仅校验配置并输出 JSON 状态后退出')
    args = ap.parse_args(argv)

    resolved_env = load_env_file(Path(args.env_file))
    host = args.host or os.environ.get('MSG_RECEIVER_HOST', '127.0.0.1')
    port = args.port if args.port is not None else int(os.environ.get('MSG_RECEIVER_PORT', '18181'))
    raw_log_dir = args.log_dir or os.environ.get('MSG_RECEIVER_LOG_DIR', str(ROOT / 'outputs' / 'msg_receiver_runtime' / 'logs'))
    log_dir = Path(raw_log_dir) if Path(raw_log_dir).is_absolute() else (ROOT / raw_log_dir)
    api_token = (os.environ.get('MSG_RECEIVER_API_KEY') or '').strip() or None

    logger = setup_receiver_logger(log_dir)
    hub = build_hub_from_env(logger, env_file_path=resolved_env, start_background_tasks=not args.check_config)
    if args.check_config:
        print(json.dumps({'event': 'check-config', 'status': 'ok', 'health': hub.health_snapshot()}, ensure_ascii=False))
        return 0

    server = MsgReceiverHTTPServer((host, port), make_receiver_handler(hub, api_token=api_token))
    stopping = threading.Event()

    def _on_signal(signum, _frame):
        logger.info('[LIFECYCLE] shutdown signal=%s received', signum)
        stopping.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, _on_signal)

    actual_host, actual_port = server.server_address
    logger.info(
        '[LIFECYCLE] msg_receiver started on http://%s:%d | mode=%s | spot=%s | money=%s | workers=%d | spot_endpoints=%s',
        actual_host,
        actual_port,
        hub.engine_mode,
        hub.health_snapshot()['spot_active_driver'],
        hub.health_snapshot()['money_active_driver'],
        hub.max_workers,
        hub.pusher.urls,
    )
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        hub.es_service.stop_auto_sync_scheduler()
        hub.close()
        server.server_close()
        logger.info('[LIFECYCLE] msg_receiver stopped cleanly')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
