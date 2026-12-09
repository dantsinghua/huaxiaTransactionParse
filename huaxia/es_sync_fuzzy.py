"""ES 四类主数据文件（债券/机构/资管计划/产品）同步与自动分词模糊匹配引擎（100% 纯标准库）。

同步文件规范（4 类按日期命名 .txt 文件）：
1. `hx_yingmi_bond_es_sync_${yyyymmdd}.txt`：债券全称,债券简称,代码,市场
   -> `代码` 与 `市场` 组合为单一债券代码字段存入 ES（例如 `110066, IB` -> `110066.IB`）；
2. `hx_yingmi_org_es_sync_${yyyymmdd}.txt` ：机构全称,机构简称,机构代码；
3. `hx_yingmi_plan_es_sync_${yyyymmdd}.txt`：资管计划全称,资管计划简称,资管计划代码；
4. `hx_yingmi_prod_es_sync_${yyyymmdd}.txt`：产品全称,产品简称,产品代码。

启用搜索实体类型（4 类）：
- `institution`（机构）、`bond`（债券）、`plan`（资管计划）、`product`（产品）
启用匹配字段（3 类）：
- `name`（全称）、`alias`（简称）、`code`（代码）

对外模糊匹配接口自动对输入文本执行金融分词（识别复合代码如 `110066.IB`、纯代码、机构/债券/资管计划/产品全称与简称片段），
自动判定每个分词命中了哪一种实体类型、哪一个具体属性字段（全称/简称/代码），并完整返回该实体的【全称、简称、代码】。
"""
from __future__ import annotations

from collections import Counter, defaultdict
import base64
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import math
from pathlib import Path
import re
import ssl
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from huaxia.entity_resolution import _critical_tokens, normalize_entity_code, normalize_entity_name

# 四类启用实体类型及其中文标准标签
ENABLED_ENTITY_TYPES: tuple[str, ...] = ('institution', 'bond', 'plan', 'product')

ENTITY_TYPE_LABELS: dict[str, str] = {
    'institution': '机构',
    'bond': '债券',
    'plan': '资管计划',
    'product': '产品',
}

# 兼容英文代码、文件前缀缩写与中文名称输入
ENTITY_TYPE_ALIASES: dict[str, str] = {
    'institution': 'institution',
    'org': 'institution',
    '机构': 'institution',
    'bond': 'bond',
    '债券': 'bond',
    'plan': 'plan',
    'asset_plan': 'plan',
    '资管计划': 'plan',
    '资管': 'plan',
    'product': 'product',
    'prod': 'product',
    '产品': 'product',
}

MATCHED_FIELD_LABELS: dict[str, str] = {
    'name': '全称',
    'alias': '简称',
    'code': '代码',
}

MATCH_STAGE_LABELS: dict[str, str] = {
    'exact': '精确',
    'contains': '包含',
    'fuzzy': '模糊',
}

FILE_KIND_TO_ENTITY_TYPE: dict[str, str] = {
    'bond': 'bond',
    'org': 'institution',
    'plan': 'plan',
    'prod': 'product',
}

ENTITY_TYPE_TO_FILE_KIND: dict[str, str] = {v: k for k, v in FILE_KIND_TO_ENTITY_TYPE.items()}

PRIMARY_CODE_META_KEY: dict[str, str] = {
    'institution': 'institution_code',
    'bond': 'bond_code',
    'plan': 'plan_code',
    'product': 'product_code',
}

SYNC_FILENAME_RE = re.compile(r'^hx_yingmi_(bond|org|plan|prod)_es_sync_(\d{8})\.txt$', re.IGNORECASE)
SYNC_OK_FILENAME_RE = re.compile(r'^hx_yingmi_(bond|org|plan|prod)_es_sync_(\d{8})\.ok$', re.IGNORECASE)
SYNC_PREFIX_RE = re.compile(r'hx_yingmi_(bond|org|plan|prod)_es_sync(?:_(\d{8}))?', re.IGNORECASE)

# 标点边界与自然语言连接词切分器
PUNCT_BOUNDARY_RE = re.compile(r'[\s,，。！？、；：;:!?\n\r\t（）()【】\[\]《》<>“”"\'‘’/\\|]+')
PAREN_ENTITY_SPAN_RE = re.compile(r'[A-Za-z0-9\u4e00-\u9fff_-]+(?:[（(][A-Za-z0-9\u4e00-\u9fff_-]{1,20}[)）][A-Za-z0-9\u4e00-\u9fff_-]*)+')
CONNECTOR_SPLIT_RE = re.compile(
    r'(?:请问一下|帮我看一下|帮我查一下|帮我看下|帮我查下|麻烦查下|麻烦看下|查一下|看一下|询一下|问一下|'
    r'请问|以及|或者|还是|能否|能不能|可以买|可以出|可以做|怎么看|怎么样|多少钱|'
    r'买入|卖出|融出|融入|出给|借入|质押|押券|报价|询价|成交|'
    r'的|和|与|及|或|用|拿|买|卖|看|查|询|有|在|给|把|向|对|跟|吗|呢|吧|啊)+'
)

# 支持复合代码（如 110066.IB、242580011.IB、110059.SH、ZX-001）与 4~32 位纯代码
COMPOSITE_CODE_RE = re.compile(r'(?<![A-Za-z0-9._-])[A-Za-z0-9]{2,24}\.[A-Za-z]{2,6}(?![A-Za-z0-9])')
PLAIN_CODE_RE = re.compile(r'(?<![A-Za-z0-9.])[A-Za-z0-9_-]{4,32}(?![A-Za-z0-9.])')
QUANTITY_UNIT_AFTER_RE = re.compile(r'^\s*(?:(?:bp|BP|[kKwWeE])(?![A-Za-z0-9])|万|亿|元|块|%|天|日|个月|月|年|点|折|手|张)')
MONETARY_TOKEN_RE = re.compile(r'\d+(?:\.\d+)?\s*(?:万元|亿元|万|亿|(?:bp|BP|[kKwWeE])(?![A-Za-z0-9])|%)')

# 纯通用机构/产品/债券后缀停用词：禁止单独进入模糊/子串召回导致全库误命中
GENERIC_BOILERPLATE_SPANS: set[str] = {
    '公司', '有限', '股份', '集团', '银行', '证券', '信托', '基金', '理财', '保险', '资管', '资产', '管理',
    '投资', '控股', '财务', '实业', '国际', '中国', '上海', '北京', '深圳', '广东', '浙江', '江苏',
    '有限公司', '股份公司', '集团股份', '管理公司', '投资管理', '资产管理', '基金管理', '理财有限',
    '有限责任公司', '股份有限公司', '管理有限公司', '理财有限责任公司', '基金管理有限公司',
    '计划', '产品', '债券', '机构', '代码', '简称', '全称', '市场', '集合', '单一', '定向', '专项',
    '资管计划', '资产管理计划', '集合计划', '单一计划', '集合资产管理计划', '单一资产管理计划',
    '理财产品', '固收', '纯债', '稳健', '现金', '添利', '最短持有',
    '转债', '可转债', '公司债', '企业债', '国债', '国开', '永续', '永续债', '二级', '二级债',
    '二级资本债', '可转换公司债券', '公司债券', '无固定期限资本债券', '中期票据', '短期融资券', '超短期融资券', '同业存单',
}

HEADER_FIRST_COL_KEYWORDS: set[str] = {
    '债券全称', '机构全称', '资管计划全称', '产品全称', '全称', 'full_name', 'name',
}

MAX_QUERY_TEXT_LEN = 4000
MAX_CANDIDATE_SPANS = 240
MAX_SYNC_ZIP_ENTRIES = 64
MAX_SYNC_ZIP_SINGLE_BYTES = 128 * 1024 * 1024
MAX_SYNC_ZIP_TOTAL_BYTES = 256 * 1024 * 1024
DAILY_SCHEDULE_GRACE_MINUTES = 15


def decode_sync_bytes(raw: bytes) -> str:
    """兼容 UTF-8 / UTF-8-BOM 与行内常见的 GB18030 / GBK 编码导出的 .txt 同步文件。"""
    for enc in ('utf-8-sig', 'gb18030'):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode('utf-8', errors='replace')


def combine_bond_code(code_raw: str, market_raw: str) -> str:
    """将债券 `代码` 与 `市场` 两个字段组合为单一债券代码字段（如 `110066` + `IB` -> `110066.IB`）。"""
    code = (code_raw or '').strip()
    market = (market_raw or '').strip().lstrip('.').upper()
    if not code:
        return ''
    if not market:
        return code
    suffix = '.' + market
    if code.upper().endswith(suffix):
        return code[: len(code) - len(suffix)] + suffix
    return f'{code}.{market}'


def _split_sync_line(line: str) -> list[str]:
    """按制表符 -> 竖线 -> 标准逗号 CSV -> 中文逗号优先级切分字段，防止 TSV/竖线分隔行内的英文逗号劈裂机构名。"""
    if '\t' in line:
        return [cell.strip() for cell in line.split('\t')]
    if '|' in line:
        return [cell.strip() for cell in line.split('|')]
    if ',' in line:
        row = next(csv.reader([line]), [])
        return [cell.strip() for cell in row]
    if '，' in line:
        return [cell.strip() for cell in line.split('，')]
    return [line.strip()]


def infer_file_kind_and_date(filename: str, explicit_kind: str | None = None, explicit_date: str | None = None) -> tuple[str, str]:
    base = Path(filename).name
    m_exact = SYNC_FILENAME_RE.match(base)
    if m_exact:
        kind = m_exact.group(1).lower()
        dt = explicit_date or m_exact.group(2)
        return kind, dt
    m_pref = SYNC_PREFIX_RE.search(base)
    if m_pref:
        kind = (explicit_kind or m_pref.group(1)).lower()
        dt = explicit_date or m_pref.group(2) or datetime.now().strftime('%Y%m%d')
        return kind, dt
    if explicit_kind:
        ek = explicit_kind.strip().lower()
        if ek in ENTITY_TYPE_TO_FILE_KIND:
            ek = ENTITY_TYPE_TO_FILE_KIND[ek]
        if ek in FILE_KIND_TO_ENTITY_TYPE:
            return ek, explicit_date or datetime.now().strftime('%Y%m%d')
    raise ValueError(
        f'UNRECOGNIZED_SYNC_FILENAME: {base}（期望文件名格式为 hx_yingmi_{{bond|org|plan|prod}}_es_sync_${{yyyymmdd}}.txt）'
    )


def parse_es_sync_txt_content(
    content: str | bytes,
    *,
    filename: str,
    file_kind: str | None = None,
    sync_date: str | None = None,
) -> dict:
    """解析单个 ES 同步 `.txt` 文件内容并转换为标准 ES 索引文档列表。"""
    text = decode_sync_bytes(content) if isinstance(content, bytes) else content
    kind, resolved_date = infer_file_kind_and_date(filename, explicit_kind=file_kind, explicit_date=sync_date)
    entity_type = FILE_KIND_TO_ENTITY_TYPE[kind]
    meta_code_key = PRIMARY_CODE_META_KEY[entity_type]
    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S.000000')

    documents_by_id: dict[str, dict] = {}
    rejected_rows: list[dict] = []
    skipped_header = False
    total_non_empty = 0

    for line_no, raw_line in enumerate(text.splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        cols = _split_sync_line(stripped)
        if line_no == 1 or total_non_empty == 0:
            first_col_norm = cols[0].strip().lower().lstrip('\ufeff') if cols else ''
            if first_col_norm in HEADER_FIRST_COL_KEYWORDS:
                skipped_header = True
                continue
        total_non_empty += 1

        if kind == 'bond':
            # 字段顺序：债券全称,债券简称,代码,市场 -> 代码.市场 组合为一个债券代码字段进入 ES
            if len(cols) < 3:
                rejected_rows.append({'line': line_no, 'raw': stripped[:160], 'reason': 'BOND_COLUMNS_LESS_THAN_3'})
                continue
            if len(cols) > 4:
                rejected_rows.append({'line': line_no, 'raw': stripped[:160], 'reason': 'BOND_COLUMNS_EXCEED_LIMIT'})
                continue
            full_name = cols[0]
            short_name = cols[1]
            raw_code = cols[2]
            raw_market = cols[3] if len(cols) == 4 else ''
            code = combine_bond_code(raw_code, raw_market)
        else:
            # 机构 / 资管计划 / 产品 字段顺序：全称,简称,代码
            if len(cols) < 3:
                rejected_rows.append({'line': line_no, 'raw': stripped[:160], 'reason': f'{kind.upper()}_COLUMNS_LESS_THAN_3'})
                continue
            if len(cols) > 3:
                rejected_rows.append({'line': line_no, 'raw': stripped[:160], 'reason': f'{kind.upper()}_COLUMNS_EXCEED_LIMIT'})
                continue
            full_name = cols[0]
            short_name = cols[1]
            code = cols[2]

        if not full_name and not short_name:
            rejected_rows.append({'line': line_no, 'raw': stripped[:160], 'reason': 'NAME_AND_SHORT_NAME_BOTH_EMPTY'})
            continue
        if not full_name:
            full_name = short_name
        if not code:
            rejected_rows.append({'line': line_no, 'raw': stripped[:160], 'reason': 'CODE_EMPTY'})
            continue

        id_seed = code if len(code) <= 96 else hashlib.sha1(code.encode('utf-8')).hexdigest()[:20]
        entity_id = f'{entity_type}-{id_seed}'

        aliases = []
        if short_name:
            aliases.append(short_name)

        metadata = {
            'active': True,
            meta_code_key: code,
            'code': code,
        }
        if short_name:
            metadata['short_name'] = short_name

        doc = {
            'entity_id': entity_id,
            'entity_type': entity_type,
            'name': full_name,
            'short_name': short_name,
            'code': code,
            'aliases': aliases,
            'codes': [code],
            'version': 1,
            'reviewed': True,
            'status': 'active',
            'active': True,
            'sync_date': resolved_date,
            'source_file': Path(filename).name,
            'updated_at': now_ts,
            'metadata': metadata,
        }
        documents_by_id[entity_id] = doc

    docs = list(documents_by_id.values())
    return {
        'file_kind': kind,
        'entity_type': entity_type,
        'entity_type_label': ENTITY_TYPE_LABELS[entity_type],
        'sync_date': resolved_date,
        'filename': Path(filename).name,
        'total_lines': total_non_empty,
        'skipped_header': skipped_header,
        'indexed_count': len(docs),
        'rejected_count': len(rejected_rows),
        'rejected_rows': rejected_rows[:50],
        'documents': docs,
    }


def discover_sync_txt_files(
    sync_dir: Path,
    target_date: str | None = None,
    *,
    require_ok_file: bool = False,
) -> dict[str, Path]:
    """在目录中按 4 类文件前缀自动发现指定日期（或最新 `${yyyymmdd}`）的同步文件（支持 `.ok` 就绪标志文件校验）。"""
    if not sync_dir.is_dir():
        return {}
    by_kind: dict[str, list[tuple[str, Path]]] = {'bond': [], 'org': [], 'plan': [], 'prod': []}
    for p in sorted(sync_dir.iterdir()):
        if not p.is_file():
            continue
        m = SYNC_FILENAME_RE.match(p.name)
        if not m:
            continue
        kind = m.group(1).lower()
        dt = m.group(2)
        if target_date and dt != target_date:
            continue
        if require_ok_file and not p.with_suffix('.ok').is_file():
            continue
        by_kind[kind].append((dt, p))

    selected: dict[str, Path] = {}
    for kind, candidates in by_kind.items():
        if candidates:
            candidates.sort(key=lambda item: item[0])
            selected[kind] = candidates[-1][1]
    return selected


def expand_uploaded_sync_items(files: list[dict]) -> tuple[list[dict], set[tuple[str, str]]]:
    """展开上传列表中可能包含的 `.zip` 压缩包（如 `语料解析项目接口测试数据20261208.zip`）、`.ok` 标志文件及 base64 内容（含 Zip 炸弹限流防护）。"""
    expanded: list[dict] = []
    ok_markers: set[tuple[str, str]] = set()
    total_uncompressed_bytes = 0
    for item in files:
        if not isinstance(item, dict):
            continue
        fname = Path(str(item.get('filename') or '').strip()).name
        raw_content = item.get('content', '')
        if item.get('encoding') == 'base64' and isinstance(raw_content, str):
            raw_bytes: bytes | str = base64.b64decode(raw_content)
        else:
            raw_bytes = raw_content

        m_ok = SYNC_OK_FILENAME_RE.match(fname)
        if m_ok or fname.lower().endswith('.ok'):
            if m_ok:
                ok_markers.add((m_ok.group(1).lower(), m_ok.group(2)))
            continue

        is_zip = fname.lower().endswith('.zip') or (isinstance(raw_bytes, (bytes, bytearray)) and bytes(raw_bytes[:4]) == b'PK\x03\x04')
        if is_zip:
            zbytes = raw_bytes if isinstance(raw_bytes, (bytes, bytearray)) else str(raw_bytes).encode('latin1')
            with zipfile.ZipFile(io.BytesIO(zbytes)) as zf:
                infos = zf.infolist()
                if len(infos) > MAX_SYNC_ZIP_ENTRIES:
                    raise ValueError('SYNC_ZIP_SIZE_LIMIT_EXCEEDED')
                for zinfo in sorted(infos, key=lambda z: z.filename):
                    if zinfo.is_dir():
                        continue
                    read_budget = min(MAX_SYNC_ZIP_SINGLE_BYTES, MAX_SYNC_ZIP_TOTAL_BYTES - total_uncompressed_bytes)
                    if read_budget < 0:
                        raise ValueError('SYNC_ZIP_SIZE_LIMIT_EXCEEDED')
                    with zf.open(zinfo) as zfp:
                        entry_bytes = zfp.read(read_budget + 1)
                    if len(entry_bytes) > read_budget:
                        raise ValueError('SYNC_ZIP_SIZE_LIMIT_EXCEEDED')
                    total_uncompressed_bytes += len(entry_bytes)

                    zbase = Path(zinfo.filename).name
                    if not zbase or zbase.startswith('.'):
                        continue
                    zm_ok = SYNC_OK_FILENAME_RE.match(zbase)
                    if zm_ok or zbase.lower().endswith('.ok'):
                        if zm_ok:
                            ok_markers.add((zm_ok.group(1).lower(), zm_ok.group(2)))
                        continue
                    if SYNC_FILENAME_RE.match(zbase) or SYNC_PREFIX_RE.search(zbase):
                        expanded.append({
                            'filename': zbase,
                            'content': entry_bytes,
                        })
            continue

        expanded.append({
            'filename': fname,
            'content': raw_bytes,
            'file_kind': item.get('file_kind'),
            'sync_date': item.get('sync_date'),
            'ok_file_present': bool(item.get('ok_file_present', False)),
        })
    return expanded, ok_markers


def is_generic_boilerplate_span(text: str) -> bool:
    norm = normalize_entity_name(text)
    if not norm:
        return True
    return text.strip() in GENERIC_BOILERPLATE_SPANS or norm in GENERIC_BOILERPLATE_SPANS


def segment_query_spans(text: str, max_spans: int = MAX_CANDIDATE_SPANS) -> tuple[list[dict], bool]:
    """对输入查询文本执行金融实体分词与候选词片提取（兼顾精确代码、连接词切分与容错滑动窗口）。"""
    spans: list[dict] = []
    located: dict[tuple[int, int], dict] = {}
    truncated = False

    def push(start: int, end: int, *, code_token: bool = False, source_tag: str = 'window') -> bool:
        nonlocal truncated
        while start < end and text[start].isspace():
            start += 1
        while end > start and text[end - 1].isspace():
            end -= 1
        length = end - start
        if length < 2 or length > 48:
            return True
        if source_tag == 'ngram':
            if any(ms < end and start < me for ms, me in monetary_ranges):
                return True
            if start > 0 and text[start - 1].isascii() and text[start - 1].isalnum() and text[start].isascii() and text[start].isalnum():
                return True
            if end < len(text) and text[end - 1].isascii() and text[end - 1].isalnum() and text[end].isascii() and text[end].isalnum():
                return True
        key = (start, end)
        if key in located:
            if code_token:
                located[key]['code_token'] = True
            return True
        if len(spans) >= max_spans:
            truncated = True
            return False
        frag = text[start:end]
        item = {
            'start': start,
            'end': end,
            'text': frag,
            'code_token': code_token,
            'source': source_tag,
        }
        spans.append(item)
        located[key] = item
        return True

    # 记录明确金额/利率区间（如 2000万、1.5亿、15bp、1.52%），防止滑动窗口把金额数字切入模糊实体名称
    monetary_ranges = [(m.start(), m.end()) for m in MONETARY_TOKEN_RE.finditer(text)]

    # 第 1 优先级：提取复合代码（如 110066.IB、242580011.IB、110059.SH）与纯代码 Token
    composite_ranges: list[tuple[int, int]] = []
    for m in COMPOSITE_CODE_RE.finditer(text):
        s, e = m.start(), m.end()
        composite_ranges.append((s, e))
        push(s, e, code_token=True, source_tag='composite_code')

    for m in PLAIN_CODE_RE.finditer(text):
        s, e = m.start(), m.end()
        # 若完全位于已提取的 110066.IB 内部，则不拆散为独立 110066 以免被子串干扰，除非单独出现
        if any(cs <= s and e <= ce for cs, ce in composite_ranges):
            continue
        tok = text[s:e]
        # 过滤纯数字金额/期限（如 2000万、1000亿、15bp、30天）避免误做代码 LIKE '%2000%' 查询
        if tok.isdigit() and QUANTITY_UNIT_AFTER_RE.match(text[e : e + 6]):
            continue
        push(s, e, code_token=True, source_tag='code_token')

    # 第 2 优先级：提取含括号的完整实体短语（如 25农行二级资本债01A（BC）、华泰证券(上海)资产管理有限公司），并按标点与连接词切分自然短语
    def _push_paren_segment(seg_s: int, seg_e: int) -> bool:
        if seg_e - seg_s < 2:
            return True
        if not push(seg_s, seg_e, source_tag='segment'):
            return False
        sub = text[seg_s:seg_e]
        first_open = next((idx for idx, ch in enumerate(sub) if ch in '(（'), -1)
        ascii_lead = -1
        if first_open > 0 and not sub[0].isascii():
            for idx in range(1, first_open):
                if sub[idx].isascii() and sub[idx].isalnum():
                    ascii_lead = seg_s + idx
                    break
        if ascii_lead > seg_s:
            if not push(ascii_lead, seg_e, source_tag='segment'):
                return False
        for idx, ch in enumerate(sub):
            if ch in ')）':
                rp = seg_s + idx + 1
                if rp < seg_e:
                    if not push(seg_s, rp, source_tag='segment'):
                        return False
                if ascii_lead > seg_s:
                    if not push(ascii_lead, rp, source_tag='segment'):
                        return False
        return True

    for pm in PAREN_ENTITY_SPAN_RE.finditer(text):
        ps, pe = pm.start(), pm.end()
        if not _push_paren_segment(ps, pe):
            return spans, True
        p_clause = text[ps:pe]
        p_last = 0
        has_p_conn = False
        for cm in CONNECTOR_SPLIT_RE.finditer(p_clause):
            has_p_conn = True
            if cm.start() > p_last:
                if not _push_paren_segment(ps + p_last, ps + cm.start()):
                    return spans, True
            p_last = cm.end()
        if has_p_conn and p_last < len(p_clause):
            if not _push_paren_segment(ps + p_last, pe):
                return spans, True

    pieces: list[tuple[int, int]] = []
    last = 0
    for mark in PUNCT_BOUNDARY_RE.finditer(text):
        if mark.start() > last:
            pieces.append((last, mark.start()))
        last = mark.end()
    if last < len(text):
        pieces.append((last, len(text)))

    sub_segments: list[tuple[int, int]] = []
    for p_start, p_end in pieces:
        if p_end - p_start <= 48:
            if not push(p_start, p_end, source_tag='clause'):
                return spans, True
        clause = text[p_start:p_end]
        c_last = 0
        has_conn = False
        for cm in CONNECTOR_SPLIT_RE.finditer(clause):
            has_conn = True
            if cm.start() > c_last:
                seg_s, seg_e = p_start + c_last, p_start + cm.start()
                sub_segments.append((seg_s, seg_e))
                if not push(seg_s, seg_e, source_tag='segment'):
                    return spans, True
            c_last = cm.end()
        if has_conn and c_last < len(clause):
            seg_s, seg_e = p_start + c_last, p_end
            sub_segments.append((seg_s, seg_e))
            if not push(seg_s, seg_e, source_tag='segment'):
                return spans, True
        elif not has_conn:
            sub_segments.append((p_start, p_end))

    # 第 3 优先级：在自然短语与分句上生成多尺度滑动窗口（接住无连接词黏连与局部简称/错字）
    for seg_s, seg_e in sub_segments:
        seg_len = seg_e - seg_s
        if seg_len <= 14:
            # 优先长词片再短词片，保证即使触达上限也优先保留完整实体全称/简称
            for w_len in range(min(seg_len, 14), 1, -1):
                for offset in range(seg_s, seg_e - w_len + 1):
                    if any(cs < offset + w_len and offset < ce and not (offset <= cs and ce <= offset + w_len) for cs, ce in composite_ranges):
                        continue
                    if not push(offset, offset + w_len, source_tag='ngram'):
                        return spans, True
        else:
            for w_len in (24, 20, 16, 14, 12, 10, 9, 8, 7, 6, 5, 4, 3, 2):
                if w_len > seg_len:
                    continue
                for offset in range(seg_s, seg_e - w_len + 1):
                    if not push(offset, offset + w_len, source_tag='ngram'):
                        return spans, True

    return spans, truncated


def extract_entity_triplet(source: dict, entity_type: str) -> tuple[str, str, str]:
    """从 ES 文档 `_source` 中提取标准【全称、简称、代码】三要素。"""
    full_name = str(source.get('name') or '').strip()
    short_name = str(source.get('short_name') or '').strip()
    if not short_name and isinstance(source.get('aliases'), list) and source['aliases']:
        short_name = str(source['aliases'][0] or '').strip()

    code = str(source.get('code') or '').strip()
    if not code and isinstance(source.get('codes'), list) and source['codes']:
        code = str(source['codes'][0] or '').strip()
    if not code and isinstance(source.get('metadata'), dict):
        meta = source['metadata']
        pkey = PRIMARY_CODE_META_KEY.get(entity_type, 'code')
        code = str(meta.get(pkey) or meta.get('code') or '').strip()
    return full_name, short_name, code


def _edit_within(left: str, right: str, limit: int) -> int | None:
    if abs(len(left) - len(right)) > limit:
        return None
    previous = list(range(len(right) + 1))
    two_back = previous
    for idx, ch in enumerate(left, 1):
        current = [idx]
        row_best = idx
        for col, other in enumerate(right, 1):
            val = min(current[-1] + 1, previous[col] + 1, previous[col - 1] + (ch != other))
            if idx > 1 and col > 1 and ch == right[col - 2] and left[idx - 2] == other:
                val = min(val, two_back[col - 2] + 1)
            current.append(val)
            if val < row_best:
                row_best = val
        if row_best > limit:
            return None
        two_back = previous
        previous = current
    dist = previous[-1]
    return dist if dist <= limit else None


def _typo_distance(left: str, right: str) -> int | None:
    budget = 1 if len(left) <= 5 else 2
    found = _edit_within(left, right, budget)
    if found is not None:
        return found
    if len(left) < 4 or len(right) <= len(left):
        return None
    best = None
    for size in range(max(4, len(left) - budget), len(left) + budget + 1):
        if size > len(right):
            continue
        for start in range(0, len(right) - size + 1):
            sub_d = _edit_within(left, right[start : start + size], budget)
            if sub_d is None:
                continue
            if best is None or sub_d < best:
                best = sub_d
            if best == 0:
                return 0
    return best


def _compatible_entity_tokens(span_text: str, label_text: str, entity_type: str) -> bool:
    q_nums, q_cls = _critical_tokens(span_text)
    l_nums, l_cls = _critical_tokens(label_text)
    if q_nums and l_nums and q_nums != l_nums:
        return False
    if entity_type in ('plan', 'product', 'account') and q_cls and l_cls and q_cls != l_cls:
        return False
    return True


def align_span_to_field(span_text: str, field_value: str, field_kind: str, entity_type: str) -> float | None:
    """计算分词片段与实体单个字段（全称/简称/代码）的匹配得分（1.0=精确一致，<1.0=代码连续包含或名称模糊/子串匹配）。"""
    if not field_value:
        return None
    if field_kind == 'code':
        left = normalize_entity_code(span_text).casefold()
        right = normalize_entity_code(field_value).casefold()
        if not left or not right or left not in right:
            return None
        if left == right:
            return 1.0
        if len(left) < 4:
            return None
        return round(len(left) / len(right), 6)

    left = normalize_entity_name(span_text)
    right = normalize_entity_name(field_value)
    if not left or not right:
        return None
    if left == right:
        return 1.0
    if not re.search(r'[A-Za-z\u4e00-\u9fff]', left) or MONETARY_TOKEN_RE.search(span_text):
        return None
    if is_generic_boilerplate_span(span_text):
        return None
    if not _compatible_entity_tokens(span_text, field_value, entity_type):
        return None
    if min(len(left), len(right)) >= 2 and (left in right or right in left):
        if len(left) == 2 and len(right) > 10:
            return None
        return round(min(0.92, 0.68 + 0.24 * min(len(left), len(right)) / max(len(left), len(right))), 6)
    dist = _typo_distance(left, right)
    if dist is None:
        return None
    if dist == 0:
        return round(min(0.90, 0.65 + 0.25 * len(left) / max(len(left), len(right))), 6)
    return round(1.0 - dist / len(left), 6)


def normalize_requested_types(raw_types, enabled: tuple[str, ...] = ENABLED_ENTITY_TYPES) -> list[str]:
    """解析请求中的实体类型过滤列表；若省略、为空或传 auto/all，则自动启用全部 4 种类型（机构、债券、资管计划、产品）。"""
    if raw_types is None or raw_types == '' or raw_types == [] or raw_types in ('auto', 'all', '全部'):
        return list(enabled)
    if isinstance(raw_types, str):
        parts = [p.strip() for p in raw_types.split(',') if p.strip()]
    elif isinstance(raw_types, list):
        parts = [str(p).strip() for p in raw_types if str(p).strip()]
    else:
        raise ValueError('MATCH_TYPES_INVALID')
    if not parts or parts in (['auto'], ['all'], ['全部']):
        return list(enabled)
    out: list[str] = []
    for item in parts:
        mapped = ENTITY_TYPE_ALIASES.get(item) or ENTITY_TYPE_ALIASES.get(item.lower())
        if mapped is None:
            raise ValueError(f'MATCH_TYPE_INVALID:{item}')
        if mapped not in enabled:
            raise ValueError(f'ENTITY_TYPE_NOT_ENABLED:{mapped}')
        if mapped not in out:
            out.append(mapped)
    return out


def collapse_fuzzy_hits(found: list[dict], requested_types: list[str]) -> list[dict]:
    """合并同一实体重叠词片，并抑制已被同类型精确长词片完全覆盖的内部短模糊噪声词片。"""
    order = {t: idx for idx, t in enumerate(requested_types)}

    def _overlap(a: dict, b: dict) -> bool:
        return a['start'] < b['end'] and b['start'] < a['end']

    def _better(new: dict, old: dict) -> bool:
        return (new['score'], new['end'] - new['start'], -new['start']) > (
            old['score'],
            old['end'] - old['start'],
            -old['start'],
        )

    # 1. 同一 (entity_type, entity_id) 重叠命中只保留最优最长词片（若新区间同时优于多个已保留重叠短区间则合并清理）
    per_entity: list[dict] = []
    for item in sorted(found, key=lambda r: (-r['score'], -(r['end'] - r['start']), r['start'])):
        overlapping_idxs = [
            idx
            for idx, old in enumerate(per_entity)
            if old['entity_type'] == item['entity_type'] and old['entity_id'] == item['entity_id'] and _overlap(old, item)
        ]
        if not overlapping_idxs:
            per_entity.append(item)
        elif all(_better(item, per_entity[idx]) for idx in overlapping_idxs):
            per_entity[overlapping_idxs[0]] = item
            for idx in reversed(overlapping_idxs[1:]):
                del per_entity[idx]

    # 2. 若某区间已被某类型的精确匹配 (score == 1.0) 完整覆盖，则抑制严格落在该区间内部的其它实体低分模糊噪声
    exact_spans = [item for item in per_entity if item['score'] >= 1.0]
    cleaned: list[dict] = []
    for item in per_entity:
        if item['score'] < 1.0:
            strictly_inside_exact = any(
                ex['start'] <= item['start']
                and item['end'] <= ex['end']
                and (ex['end'] - ex['start']) > (item['end'] - item['start'])
                for ex in exact_spans
            )
            if strictly_inside_exact:
                continue
        cleaned.append(item)

    # 3. 同一词片同一类型最多保留前 5 名高分候选，按原文位置与类型顺序稳定输出
    cleaned.sort(key=lambda r: (r['start'], -(r['end'] - r['start']), order.get(r['entity_type'], 99), -r['score'], r['entity_id']))
    return cleaned


def parse_sync_schedule(schedule_raw: str | None) -> dict:
    """解析精简统一的 ES 文件自动抓取时间配置 `ES_SYNC_SCHEDULE`。

    支持格式（单配置项覆盖所有常见抓取策略，无需额外拆分配置项）：
    1. 关闭自动抓取：留空、`off`、`none`、`manual`、`disabled`
    2. 每日定点抓取：`HH:MM`（支持逗号/分号分隔多时点，如 `06:30` 或 `06:30,12:30,18:00`）
    3. 固定周期轮询：`<N>s` / `<N>m` / `<N>h`（如 `15m`、`30m`、`1h`、`30s`，亦兼容 `every 15m`）
    """
    raw = str(schedule_raw or '').strip()
    if not raw or raw.lower() in ('off', 'none', 'manual', 'disabled', 'false', '0'):
        return {
            'enabled': False,
            'mode': 'off',
            'schedule_raw': '',
            'schedule_label': '手动触发',
        }

    # 1) 检查是否为周期轮询（如 15m, 1h, 30s, every 10m）
    iv_m = re.fullmatch(r'(?:every\s+)?(\d+)\s*([smhSMH])', raw)
    if iv_m:
        num = int(iv_m.group(1))
        unit = iv_m.group(2).lower()
        if num <= 0:
            raise ValueError(f'INVALID_ES_SYNC_SCHEDULE:{raw}')
        mult = 1 if unit == 's' else (60 if unit == 'm' else 3600)
        secs = num * mult
        norm = f'{num}{unit}'
        return {
            'enabled': True,
            'mode': 'interval',
            'schedule_raw': norm,
            'interval_seconds': secs,
            'schedule_label': f'每 {norm} 轮询',
        }

    # 2) 检查是否为每日定点 HH:MM[,HH:MM...]
    parts = [p.strip() for p in re.split(r'[,，;；\s]+', raw) if p.strip()]
    times: list[tuple[int, int]] = []
    for p in parts:
        tm = re.fullmatch(r'(\d{1,2}):(\d{2})', p)
        if not tm:
            raise ValueError(
                f'INVALID_ES_SYNC_SCHEDULE:{raw}（请填写每日定点 HH:MM 如 06:30,18:00，或轮询间隔如 15m / 1h，或留空关闭）'
            )
        hh, mm = int(tm.group(1)), int(tm.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError(f'INVALID_ES_SYNC_SCHEDULE_TIME:{p}')
        times.append((hh, mm))
    uniq_times = sorted(set(times))
    norm_times = ','.join(f'{h:02d}:{m:02d}' for h, m in uniq_times)
    return {
        'enabled': True,
        'mode': 'daily',
        'schedule_raw': norm_times,
        'times': uniq_times,
        'schedule_label': f'每日 {norm_times}',
    }


def compute_next_scheduled_time(sched: dict, now_dt: datetime | None = None) -> str:
    """计算下一次计划抓取时间（本地时区可读字符串），便于运维监控与测试页面直观展示。"""
    if not sched.get('enabled'):
        return ''
    now = now_dt or datetime.now()
    if sched.get('mode') == 'interval':
        nxt = now + timedelta(seconds=int(sched.get('interval_seconds') or 60))
        return nxt.strftime('%Y-%m-%d %H:%M:%S')
    if sched.get('mode') == 'daily':
        times = sched.get('times') or []
        for hh, mm in times:
            cand = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if cand > now:
                return cand.strftime('%Y-%m-%d %H:%M')
        if times:
            hh, mm = times[0]
            cand = (now + timedelta(days=1)).replace(hour=hh, minute=mm, second=0, microsecond=0)
            return cand.strftime('%Y-%m-%d %H:%M')
    return ''


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止 HTTP 301/302/303/307/308 自动重定向，防止 SSRF 与 Authorization 头跨主机外泄。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_FORBIDDEN_SYNC_PREFIXES: tuple[str, ...] = ('/etc', '/proc', '/sys', '/dev', '/boot', '/root', '/var/spool')


def validate_outbound_http_url(raw_url: str | None, *, allow_empty: bool = True) -> str:
    """统一校验出站 HTTP/HTTPS URL：仅允许 http/https 且 hostname 非空，拒绝控制字符与 file:///ftp:///data:// 等协议。"""
    if raw_url is None:
        if allow_empty:
            return ''
        raise ValueError('HTTP_URL_SCHEME_INVALID')
    s_raw = str(raw_url)
    if any(ch in s_raw for ch in ('\x00', '\r', '\n')):
        raise ValueError('HTTP_URL_SCHEME_INVALID')
    s = s_raw.strip()
    if not s:
        if allow_empty:
            return ''
        raise ValueError('HTTP_URL_SCHEME_INVALID')
    if re.search(r'[\x00-\x20\x7f]', s):
        raise ValueError('HTTP_URL_SCHEME_INVALID')
    parts = urllib.parse.urlsplit(s)
    if parts.scheme.lower() not in ('http', 'https') or not parts.hostname:
        raise ValueError('HTTP_URL_SCHEME_INVALID')
    try:
        _ = parts.port
    except ValueError:
        raise ValueError('HTTP_URL_SCHEME_INVALID') from None
    return s


def _url_origin_tuple(url: str | None) -> tuple[str, str, int] | None:
    s = (url or '').strip()
    if not s:
        return None
    parts = urllib.parse.urlsplit(s)
    scheme = parts.scheme.lower()
    host = (parts.hostname or '').lower()
    if not scheme or not host:
        return None
    port = parts.port if parts.port is not None else (443 if scheme == 'https' else 80)
    return (scheme, host, port)


def validate_es_sync_dir(raw_dir: str | Path, *, base_root: Path | None = None) -> Path:
    """校验 ES 同步目录安全边界：允许常规数据与测试目录（ROOT 子目录、/var/lib/...、/tmp/...），拦截控制字符与系统敏感目录。"""
    s_raw = str(raw_dir)
    if any(ch in s_raw for ch in ('\x00', '\r', '\n')):
        raise ValueError('ES_SYNC_DIR_FORBIDDEN')
    s = s_raw.strip()
    if not s:
        raise ValueError('ES_SYNC_DIR_FORBIDDEN')
    p = Path(s)
    root_dir = base_root if base_root is not None else Path(__file__).resolve().parents[1]
    candidate = p if p.is_absolute() else (root_dir / p)
    resolved = candidate.resolve()
    if '.ssh' in p.parts or '.ssh' in resolved.parts or resolved == Path('/'):
        raise ValueError('ES_SYNC_DIR_FORBIDDEN')
    for pref in _FORBIDDEN_SYNC_PREFIXES:
        fp = Path(pref)
        for target_p in ((candidate, resolved) if p.is_absolute() else (resolved,)):
            if target_p == fp or fp in target_p.parents:
                raise ValueError('ES_SYNC_DIR_FORBIDDEN')
        fp_res = fp.resolve()
        if resolved == fp_res or fp_res in resolved.parents:
            raise ValueError('ES_SYNC_DIR_FORBIDDEN')
    return resolved


class EsFuzzyService:
    """支持真实远端 Elasticsearch 7.17 集群与本地纯离线索引镜像双模式的四类主数据同步与分词模糊搜索服务。"""

    def __init__(
        self,
        *,
        es_base_url: str | None = None,
        es_index: str = 'huaxia_entity_master',
        es_api_key: str | None = None,
        es_timeout: int = 10,
        sync_dir: Path | None = None,
        sync_schedule: str | None = None,
        require_ok_file: bool = False,
        auto_start_scheduler: bool = False,
        storage_path: Path | None = None,
        ca_file: str | None = None,
        index_schema_path: Path | None = None,
    ) -> None:
        self._lock = threading.RLock()
        clean_es_url = validate_outbound_http_url(es_base_url, allow_empty=True).rstrip('/')
        self.es_base_url = clean_es_url
        self.es_index = (es_index or 'huaxia_entity_master').strip()
        self.es_api_key = (es_api_key or '').strip()
        self.es_timeout = max(2, int(es_timeout or 10))
        self.sync_dir = validate_es_sync_dir(sync_dir) if sync_dir is not None else None
        self.require_ok_file = bool(require_ok_file)
        self._schedule_cfg = parse_sync_schedule(sync_schedule)
        self._auto_start_scheduler = bool(auto_start_scheduler)
        self.storage_path = storage_path
        self.ca_file = (ca_file or '').strip() or None
        self.index_schema_path = index_schema_path
        self._local_tls = threading.local()

        # 本地内存索引：entity_type -> {entity_id: doc} + O(1)/倒排加速结构（20万+行毫秒级检索）
        self._docs: dict[str, dict[str, dict]] = {t: {} for t in ENABLED_ENTITY_TYPES}
        self._inv: dict[str, dict] = {t: self._empty_inverted_index() for t in ENABLED_ENTITY_TYPES}
        self._sync_history: dict[str, dict] = {}
        self._last_remote_sync_status: dict = {}
        self._last_dir_fingerprint: dict[str, tuple] = {}
        self._last_daily_slot: tuple[int, int, int, int, int] | None = None
        self._executed_daily_slots: set[tuple[int, int, int, int, int]] = set()
        self._last_auto_sync_at: str = ''
        self._last_auto_sync_status: str = ''
        self._last_auto_sync_detail: str = ''
        self._sched_wake = threading.Event()
        self._sched_stop = False
        self._sched_thread: threading.Thread | None = None

        if self.storage_path and self.storage_path.is_file():
            self._load_local_snapshot()
        if sum(len(v) for v in self._docs.values()) == 0 and self.sync_dir and self.sync_dir.is_dir():
            try:
                self.sync_from_directory(
                    self.sync_dir,
                    push_remote=bool(self.es_base_url),
                    require_ok_file=self.require_ok_file,
                )
            except Exception:
                pass
        if self._auto_start_scheduler and self._schedule_cfg.get('enabled'):
            self.start_auto_sync_scheduler()

    @staticmethod
    def _empty_inverted_index() -> dict:
        return {
            'doc_list': [],
            'exact_name': defaultdict(list),
            'exact_code': defaultdict(list),
            'code_4gram': defaultdict(list),
            'char_gram': defaultdict(list),
        }

    def _rebuild_inverted_index(self, etype: str) -> None:
        inv = self._empty_inverted_index()
        doc_list = list(self._docs[etype].values())
        inv['doc_list'] = doc_list
        exact_name = inv['exact_name']
        exact_code = inv['exact_code']
        code_4gram = inv['code_4gram']
        char_gram = inv['char_gram']

        for idx, doc in enumerate(doc_list):
            full_name, short_name, code = extract_entity_triplet(doc, etype)
            grams_seen: set[str] = set()
            for kind, val in (('name', full_name), ('alias', short_name)):
                if not val:
                    continue
                n_val = normalize_entity_name(val)
                if not n_val:
                    continue
                exact_name[n_val].append((idx, kind, val))
                vlen = len(n_val)
                if vlen >= 2:
                    for off in range(vlen - 1):
                        grams_seen.add(n_val[off : off + 2])
                for ch in set(n_val):
                    grams_seen.add(ch)
            for g in grams_seen:
                char_gram[g].append(idx)

            if code:
                n_code = normalize_entity_code(code).casefold()
                if n_code:
                    exact_code[n_code].append((idx, 'code', code))
                    if len(n_code) >= 4:
                        c_grams = {n_code[off : off + 4] for off in range(len(n_code) - 3)}
                        for cg in c_grams:
                            code_4gram[cg].append(idx)
        self._inv[etype] = inv

    def _opener(self):
        op = getattr(self._local_tls, 'opener', None)
        if op is None:
            ctx = ssl.create_default_context(cafile=self.ca_file)
            op = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                NoRedirectHandler(),
                urllib.request.HTTPSHandler(context=ctx),
            )
            self._local_tls.opener = op
        return op

    def _es_headers(self, content_type: str | None = None) -> dict[str, str]:
        hdrs: dict[str, str] = {'Accept': 'application/json'}
        if content_type:
            hdrs['Content-Type'] = content_type
        if self.es_api_key:
            low = self.es_api_key.lower()
            if low.startswith(('apikey ', 'bearer ', 'basic ')):
                hdrs['Authorization'] = self.es_api_key
            else:
                hdrs['Authorization'] = f'ApiKey {self.es_api_key}'
        return hdrs

    def _es_request(self, path: str, body: bytes | dict | None = None, method: str | None = None, content_type: str = 'application/json') -> dict:
        if not self.es_base_url:
            raise RuntimeError('ES_BASE_URL_EMPTY')
        data = None
        if isinstance(body, bytes):
            data = body
        elif body is not None:
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
        eff_method = method or ('POST' if data is not None else 'GET')
        req = urllib.request.Request(
            f'{self.es_base_url}{path}',
            data=data,
            headers=self._es_headers(content_type if data is not None else None),
            method=eff_method,
        )
        with self._opener().open(req, timeout=self.es_timeout) as resp:
            raw = resp.read()
            return json.loads(raw.decode('utf-8')) if raw else {}

    def ensure_remote_index(self) -> str:
        req = urllib.request.Request(
            f'{self.es_base_url}/{self.es_index}',
            headers=self._es_headers(),
            method='HEAD',
        )
        try:
            with self._opener().open(req, timeout=self.es_timeout) as resp:
                if resp.status == 200:
                    return 'exists'
        except urllib.error.HTTPError as he:
            if he.code != 404:
                raise
        schema = json.loads(self.index_schema_path.read_text(encoding='utf-8')) if (self.index_schema_path and self.index_schema_path.is_file()) else self._default_index_mapping()
        self._es_request(f'/{self.es_index}', body=schema, method='PUT')
        return 'created'

    @staticmethod
    def _default_index_mapping() -> dict:
        return {
            'settings': {
                'index': {
                    'number_of_shards': 1,
                    'number_of_replicas': 0,
                    'analysis': {
                        'analyzer': {
                            'hx_name': {'type': 'custom', 'tokenizer': 'keyword', 'filter': ['lowercase']},
                        }
                    },
                }
            },
            'mappings': {
                'dynamic': 'strict',
                'properties': {
                    'entity_id': {'type': 'keyword'},
                    'entity_type': {'type': 'keyword'},
                    'name': {'type': 'text', 'analyzer': 'hx_name', 'fields': {'keyword': {'type': 'keyword', 'ignore_above': 512}}},
                    'short_name': {'type': 'keyword', 'ignore_above': 512},
                    'code': {'type': 'keyword', 'ignore_above': 256},
                    'aliases': {'type': 'text', 'analyzer': 'hx_name', 'fields': {'keyword': {'type': 'keyword', 'ignore_above': 512}}},
                    'codes': {'type': 'keyword'},
                    'version': {'type': 'integer'},
                    'reviewed': {'type': 'boolean'},
                    'status': {'type': 'keyword'},
                    'active': {'type': 'boolean'},
                    'sync_date': {'type': 'keyword'},
                    'source_file': {'type': 'keyword'},
                    'updated_at': {'type': 'date', 'format': 'strict_date_optional_time||yyyy-MM-dd HH:mm:ss.SSSSSS||yyyy-MM-dd HH:mm:ss'},
                    'metadata': {
                        'dynamic': 'strict',
                        'properties': {
                            'active': {'type': 'boolean'},
                            'institution_id': {'type': 'keyword'},
                            'product_id': {'type': 'keyword'},
                            'account_id': {'type': 'keyword'},
                            'plan_id': {'type': 'keyword'},
                            'institution_code': {'type': 'keyword'},
                            'bond_code': {'type': 'keyword'},
                            'plan_code': {'type': 'keyword'},
                            'account_code': {'type': 'keyword'},
                            'account_number': {'type': 'keyword'},
                            'product_code': {'type': 'keyword'},
                            'trader_code': {'type': 'keyword'},
                            'code': {'type': 'keyword'},
                            'short_name': {'type': 'keyword'},
                        },
                    },
                },
            },
        }

    def _push_docs_to_remote_es(self, docs: list[dict], delete_ids: list[str] | None = None) -> dict:
        idx_state = self.ensure_remote_index()
        action_units: list[str] = []
        for did in delete_ids or []:
            action_units.append(json.dumps({'delete': {'_index': self.es_index, '_id': did}}, ensure_ascii=False))
        for doc in docs:
            meta_json = json.dumps({'index': {'_index': self.es_index, '_id': doc['entity_id']}}, ensure_ascii=False)
            doc_json = json.dumps(doc, ensure_ascii=False)
            action_units.append(f'{meta_json}\n{doc_json}')
        if not action_units:
            return {'index_status': idx_state, 'bulk_actions': 0}
        # 按每批 1000 个完整动作单元拼装 NDJSON 提交 _bulk 并 refresh（严禁按行数切片劈裂 index 元数据与文档行）
        batch_units = 1000
        for i in range(0, len(action_units), batch_units):
            chunk = ('\n'.join(action_units[i : i + batch_units]) + '\n').encode('utf-8')
            resp = self._es_request('/_bulk?refresh=true', body=chunk, method='POST', content_type='application/x-ndjson')
            if resp.get('errors'):
                raise RuntimeError('ELASTICSEARCH_BULK_PARTIAL_ERROR')
        return {
            'index_status': idx_state,
            'bulk_actions': len(action_units),
            'bulk_indexed': len(docs),
            'bulk_deleted': len(delete_ids or []),
        }

    def _save_local_snapshot(self) -> None:
        if not self.storage_path:
            return
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            'updated_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'sync_history': self._sync_history,
            'documents': {t: list(dmap.values()) for t, dmap in self._docs.items()},
        }
        tmp = self.storage_path.with_name(self.storage_path.name + '.tmp')
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        tmp.replace(self.storage_path)

    def _load_local_snapshot(self) -> None:
        try:
            data = json.loads(self.storage_path.read_text(encoding='utf-8'))
            self._sync_history = data.get('sync_history') or {}
            docs_in = data.get('documents') or {}
            for t in ENABLED_ENTITY_TYPES:
                self._docs[t] = {d['entity_id']: d for d in (docs_in.get(t) or []) if isinstance(d, dict) and d.get('entity_id')}
                self._rebuild_inverted_index(t)
        except Exception:
            pass

    @staticmethod
    def _compute_dir_fingerprint(directory: Path, require_ok_file: bool = False) -> dict[str, tuple]:
        if not directory.is_dir():
            return {}
        discovered = discover_sync_txt_files(directory, require_ok_file=require_ok_file)
        fp: dict[str, tuple] = {}
        for kind, p in discovered.items():
            try:
                st = p.stat()
                fp[kind] = (p.name, st.st_size, st.st_mtime_ns, p.with_suffix('.ok').is_file())
            except OSError:
                continue
        return fp

    def start_auto_sync_scheduler(self) -> None:
        with self._lock:
            self._auto_start_scheduler = True
            if self._sched_thread is not None and self._sched_thread.is_alive():
                self._sched_wake.set()
                return
            self._sched_stop = False
            self._sched_wake.clear()
            t = threading.Thread(target=self._scheduler_loop, name='hx-es-auto-sync', daemon=True)
            self._sched_thread = t
            t.start()

    def stop_auto_sync_scheduler(self) -> None:
        with self._lock:
            self._sched_stop = True
            self._sched_wake.set()
            t = self._sched_thread
            self._sched_thread = None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.5)

    def run_scheduled_sync_once(
        self,
        *,
        force: bool = False,
        now_dt: datetime | None = None,
        reason: str = 'scheduled',
    ) -> dict:
        """执行单次计划文件抓取检查：仅当目录就绪且存在新文件或文件变更（或 force=True）时增量同步入库。"""
        now_str = (now_dt or datetime.now()).strftime('%Y-%m-%d %H:%M:%S')
        with self._lock:
            target_dir = self.sync_dir
            req_ok = self.require_ok_file
            push_rem = bool(self.es_base_url)
        if target_dir is None or not target_dir.is_dir():
            with self._lock:
                self._last_auto_sync_at = now_str
                self._last_auto_sync_status = 'waiting_for_dir'
                self._last_auto_sync_detail = f'目录尚未就绪: {target_dir}'
            return {'triggered': False, 'status': 'waiting_for_dir', 'sync_dir': str(target_dir or '')}

        cur_fp = self._compute_dir_fingerprint(target_dir, require_ok_file=req_ok)
        if not cur_fp:
            with self._lock:
                self._last_auto_sync_at = now_str
                self._last_auto_sync_status = 'no_ready_files'
                self._last_auto_sync_detail = '目录内暂无符合条件或已带 .ok 的同步文件'
            return {'triggered': False, 'status': 'no_ready_files', 'sync_dir': str(target_dir)}

        with self._lock:
            unchanged = bool(self._last_dir_fingerprint and cur_fp == self._last_dir_fingerprint)
        if unchanged and not force:
            with self._lock:
                self._last_auto_sync_at = now_str
                self._last_auto_sync_status = 'unchanged_skipped'
                self._last_auto_sync_detail = f'文件未变化，跳过重复同步 ({len(cur_fp)} 类)'
            return {'triggered': False, 'status': 'unchanged_skipped', 'files_checked': len(cur_fp)}

        try:
            res = self.sync_from_directory(target_dir, push_remote=push_rem, require_ok_file=req_ok)
            with self._lock:
                self._last_auto_sync_at = now_str
                self._last_auto_sync_status = 'synced'
                self._last_auto_sync_detail = f"[{reason}] 同步 {res['files_synced']} 类文件，入库 {res['total_indexed']} 条"
            return {'triggered': True, 'status': 'synced', 'result': res}
        except Exception as exc:
            with self._lock:
                self._last_auto_sync_at = now_str
                self._last_auto_sync_status = 'error'
                self._last_auto_sync_detail = f'{type(exc).__name__}:{exc}'
            return {'triggered': False, 'status': 'error', 'error': str(exc)}

    def _poll_daily_schedule_once(
        self,
        now_dt: datetime | None = None,
        *,
        grace_minutes: int = DAILY_SCHEDULE_GRACE_MINUTES,
    ) -> bool:
        """检查当前时刻是否落在任一定点槽位 `[HH:MM, HH:MM + grace_minutes)` 宽限补跑窗口内；若该槽位尚未执行过则立即触发。"""
        now = now_dt or datetime.now()
        grace_delta = timedelta(minutes=max(1, int(grace_minutes)))
        due_slots: list[tuple[int, int, int, int, int]] = []
        with self._lock:
            cfg = dict(self._schedule_cfg)
            if not cfg.get('enabled') or cfg.get('mode') != 'daily':
                return False
            times = cfg.get('times') or []
            cutoff_date = (now - timedelta(days=7)).date()
            self._executed_daily_slots = {
                s for s in self._executed_daily_slots if datetime(s[0], s[1], s[2]).date() >= cutoff_date
            }
            for day_offset in (-1, 0):
                d = (now + timedelta(days=day_offset)).date()
                for hh, mm in times:
                    anchor = datetime(d.year, d.month, d.day, hh, mm, 0)
                    elapsed = now - anchor
                    if timedelta(0) <= elapsed < grace_delta:
                        slot_key = (d.year, d.month, d.day, hh, mm)
                        if slot_key not in self._executed_daily_slots:
                            due_slots.append(slot_key)
            if not due_slots:
                return False
            for sk in due_slots:
                self._executed_daily_slots.add(sk)
            self._last_daily_slot = due_slots[-1]

        last_hh, last_mm = due_slots[-1][3], due_slots[-1][4]
        self.run_scheduled_sync_once(
            force=False,
            now_dt=now,
            reason=f'daily@{last_hh:02d}:{last_mm:02d}',
        )
        return True

    def _scheduler_loop(self) -> None:
        while True:
            with self._lock:
                if self._sched_stop:
                    return
                cfg = dict(self._schedule_cfg)
            if not cfg.get('enabled'):
                self._sched_wake.wait(timeout=30.0)
                self._sched_wake.clear()
                continue

            if cfg.get('mode') == 'interval':
                wait_s = max(1.0, float(cfg.get('interval_seconds') or 60))
                woke = self._sched_wake.wait(timeout=wait_s)
                self._sched_wake.clear()
                if woke:
                    continue
                with self._lock:
                    if self._sched_stop or self._schedule_cfg.get('mode') != 'interval':
                        continue
                self.run_scheduled_sync_once(force=False, reason=f"interval@{cfg.get('schedule_raw')}")
            elif cfg.get('mode') == 'daily':
                self._poll_daily_schedule_once()
                self._sched_wake.wait(timeout=15.0)
                self._sched_wake.clear()

    def update_config(
        self,
        *,
        es_base_url: str | None = None,
        es_index: str | None = None,
        es_api_key: str | None = None,
        sync_dir: str | Path | None = None,
        sync_schedule: str | None = None,
        require_ok_file: bool | None = None,
    ) -> dict:
        new_sched = parse_sync_schedule(sync_schedule) if sync_schedule is not None else None
        validated_es_url = (
            validate_outbound_http_url(es_base_url, allow_empty=True).rstrip('/')
            if es_base_url is not None
            else None
        )
        validated_sync_dir: Path | None = None
        clear_sync_dir = False
        if sync_dir is not None:
            s_raw = str(sync_dir)
            if any(ch in s_raw for ch in ('\x00', '\r', '\n')):
                raise ValueError('ES_SYNC_DIR_FORBIDDEN')
            if s_raw.strip():
                validated_sync_dir = validate_es_sync_dir(s_raw)
            else:
                clear_sync_dir = True

        with self._lock:
            old_origin = _url_origin_tuple(self.es_base_url)
            has_new_real_key = bool(
                es_api_key is not None
                and es_api_key.strip()
                and '...' not in es_api_key
                and not es_api_key.endswith('***')
            )
            if validated_es_url is not None:
                new_origin = _url_origin_tuple(validated_es_url)
                if validated_es_url and new_origin != old_origin and not has_new_real_key:
                    self.es_api_key = ''
                self.es_base_url = validated_es_url
            if es_index is not None and es_index.strip():
                self.es_index = es_index.strip()
            if es_api_key is not None and '...' not in es_api_key and not es_api_key.endswith('***'):
                self.es_api_key = es_api_key.strip()
            if validated_sync_dir is not None:
                if validated_sync_dir != self.sync_dir:
                    self.sync_dir = validated_sync_dir
                    self._last_dir_fingerprint = {}
            elif clear_sync_dir:
                self.sync_dir = None
                self._last_dir_fingerprint = {}
            if require_ok_file is not None:
                self.require_ok_file = bool(require_ok_file)
            if new_sched is not None:
                self._schedule_cfg = new_sched
                self._last_daily_slot = None
                self._executed_daily_slots.clear()
            should_start = bool(self._auto_start_scheduler and self._schedule_cfg.get('enabled'))
            self._sched_wake.set()
        if should_start:
            self.start_auto_sync_scheduler()
        return self.status_snapshot()

    def sync_files_payload(
        self,
        files: list[dict],
        *,
        replace_type: bool = True,
        push_remote: bool = True,
        enforce_ok_file: bool | None = None,
    ) -> dict:
        """同步一组解析文件（支持直接上传 `.txt`、`.txt+.ok` 组合或整包 `.zip` 压缩包）。"""
        t0 = time.perf_counter()
        expanded_files, ok_markers = expand_uploaded_sync_items(files)
        if not expanded_files:
            raise ValueError('NO_VALID_SYNC_TXT_FILES_IN_UPLOAD')
        parsed_summaries: list[dict] = []
        all_new_docs: list[dict] = []
        delete_ids: list[str] = []

        with self._lock:
            staged_docs_by_type: dict[str, dict[str, dict]] = {
                t: dict(self._docs[t]) for t in ENABLED_ENTITY_TYPES
            }
            staged_upserts_by_type: dict[str, dict[str, dict]] = {}
            staged_history: dict[str, dict] = {}
            touched_types: list[str] = []

            for item in expanded_files:
                fname = str(item.get('filename') or '').strip()
                raw_content = item.get('content', '')
                fkind = item.get('file_kind')
                sdate = item.get('sync_date')
                parsed = parse_es_sync_txt_content(raw_content, filename=fname, file_kind=fkind, sync_date=sdate)
                etype = parsed['entity_type']
                ok_present = bool(
                    item.get('ok_file_present')
                    or (parsed['file_kind'], parsed['sync_date']) in ok_markers
                )
                if enforce_ok_file is True and not ok_present:
                    raise ValueError(f'SYNC_OK_FILE_MISSING:{fname}')
                parsed['ok_file_present'] = ok_present
                new_map = {d['entity_id']: d for d in parsed['documents']}
                if etype not in touched_types:
                    touched_types.append(etype)
                if replace_type:
                    staged_docs_by_type[etype] = new_map
                    staged_upserts_by_type[etype] = new_map
                else:
                    staged_docs_by_type[etype].update(new_map)
                    staged_upserts_by_type.setdefault(etype, {}).update(new_map)

                meta_summary = {k: v for k, v in parsed.items() if k != 'documents'}
                staged_history[etype] = {
                    **meta_summary,
                    'synced_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                }
                parsed_summaries.append(meta_summary)

            for etype in touched_types:
                if replace_type:
                    old_ids = set(self._docs[etype].keys()) - set(staged_docs_by_type[etype].keys())
                    delete_ids.extend(sorted(old_ids))
                all_new_docs.extend(staged_upserts_by_type.get(etype, {}).values())

            remote_result = {'mode': 'local_index_only'}
            if push_remote and self.es_base_url:
                remote_result = {'mode': 'es_http_bulk', **self._push_docs_to_remote_es(all_new_docs, delete_ids)}

            for etype in touched_types:
                self._docs[etype] = staged_docs_by_type[etype]
                self._rebuild_inverted_index(etype)
            self._sync_history.update(staged_history)
            self._last_remote_sync_status = remote_result
            self._save_local_snapshot()

        return {
            'ok': True,
            'driver': 'es-http' if self.es_base_url else 'es-local-index',
            'es_index': self.es_index,
            'files_synced': len(parsed_summaries),
            'ok_markers_seen': len(ok_markers),
            'total_indexed': sum(s['indexed_count'] for s in parsed_summaries),
            'total_rejected': sum(s['rejected_count'] for s in parsed_summaries),
            'files': parsed_summaries,
            'remote_es': remote_result,
            'elapsed_ms': round((time.perf_counter() - t0) * 1000.0, 2),
            'counts_by_type': self.counts_by_type(),
        }

    def sync_from_directory(
        self,
        directory: Path | None = None,
        *,
        target_date: str | None = None,
        push_remote: bool = True,
        require_ok_file: bool = False,
    ) -> dict:
        raw_target = directory if directory is not None else self.sync_dir
        target_dir = validate_es_sync_dir(raw_target) if raw_target is not None else None
        if target_dir is None or not target_dir.is_dir():
            raise FileNotFoundError(f'ES_SYNC_DIR_NOT_FOUND:{target_dir}')
        discovered = discover_sync_txt_files(target_dir, target_date=target_date, require_ok_file=require_ok_file)
        if not discovered:
            raise FileNotFoundError(f'NO_SYNC_TXT_FILES_FOUND_IN:{target_dir}')
        files_payload = [
            {
                'filename': path.name,
                'content': path.read_bytes(),
                'file_kind': kind,
                'ok_file_present': path.with_suffix('.ok').is_file(),
            }
            for kind, path in discovered.items()
        ]
        res = self.sync_files_payload(
            files_payload,
            replace_type=True,
            push_remote=push_remote,
            enforce_ok_file=require_ok_file,
        )
        with self._lock:
            self._last_dir_fingerprint = self._compute_dir_fingerprint(target_dir, require_ok_file=require_ok_file)
        return res

    def counts_by_type(self) -> dict[str, int]:
        with self._lock:
            return {t: len(self._docs[t]) for t in ENABLED_ENTITY_TYPES}

    def status_snapshot(self, preview_per_type: int = 8) -> dict:
        with self._lock:
            previews: dict[str, list[dict]] = {}
            for t in ENABLED_ENTITY_TYPES:
                items = list(self._docs[t].values())[:preview_per_type]
                previews[t] = [
                    {
                        'entity_id': d['entity_id'],
                        'entity_type': t,
                        'entity_type_label': ENTITY_TYPE_LABELS[t],
                        'full_name': d['name'],
                        'short_name': d.get('short_name', ''),
                        'code': d.get('code', ''),
                        'sync_date': d.get('sync_date', ''),
                        'source_file': d.get('source_file', ''),
                    }
                    for d in items
                ]
            return {
                'driver': 'es-http' if self.es_base_url else 'es-local-index',
                'es_base_url': self.es_base_url,
                'es_index': self.es_index,
                'es_api_key_configured': bool(self.es_api_key),
                'sync_dir': str(self.sync_dir) if self.sync_dir else '',
                'sync_scheduler': {
                    'enabled': bool(self._schedule_cfg.get('enabled')),
                    'mode': self._schedule_cfg.get('mode', 'off'),
                    'schedule_raw': self._schedule_cfg.get('schedule_raw', ''),
                    'schedule_label': self._schedule_cfg.get('schedule_label', '手动触发'),
                    'require_ok_file': self.require_ok_file,
                    'next_scheduled_at': compute_next_scheduled_time(self._schedule_cfg),
                    'last_auto_sync_at': self._last_auto_sync_at,
                    'last_auto_sync_status': self._last_auto_sync_status,
                    'last_auto_sync_detail': self._last_auto_sync_detail,
                },
                'enabled_types': [
                    {'code': t, 'label': ENTITY_TYPE_LABELS[t], 'file_pattern': f'hx_yingmi_{ENTITY_TYPE_TO_FILE_KIND[t]}_es_sync_${{yyyymmdd}}.txt'}
                    for t in ENABLED_ENTITY_TYPES
                ],
                'enabled_fields': [
                    {'code': 'name', 'label': '全称'},
                    {'code': 'alias', 'label': '简称'},
                    {'code': 'code', 'label': '代码'},
                ],
                'counts_by_type': self.counts_by_type(),
                'total_documents': sum(len(v) for v in self._docs.values()),
                'sync_history': self._sync_history,
                'remote_sync': self._last_remote_sync_status,
                'previews': previews,
            }

    def fuzzy_match(self, payload: dict) -> dict:
        """执行分词 + 四类实体（机构/债券/资管计划/产品）三字段（全称/简称/代码）自动识别模糊匹配。"""
        t0 = time.perf_counter()
        if not isinstance(payload, dict):
            raise ValueError('MATCH_BODY_INVALID')
        text = payload.get('text')
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_QUERY_TEXT_LEN:
            raise ValueError('MATCH_TEXT_INVALID')
        if re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', text):
            raise ValueError('MATCH_TEXT_CONTROL_CHARS_INVALID')

        requested_types = normalize_requested_types(payload.get('entity_types'), ENABLED_ENTITY_TYPES)
        raw_size = payload.get('size')
        if raw_size is not None:
            if isinstance(raw_size, bool):
                raise ValueError('MATCH_SIZE_INVALID')
            if isinstance(raw_size, int):
                parsed_size = raw_size
            elif isinstance(raw_size, str) and raw_size.strip().lstrip('+-').isdigit():
                parsed_size = int(raw_size.strip())
            else:
                raise ValueError('MATCH_SIZE_INVALID')
            if parsed_size <= 0:
                raise ValueError('MATCH_SIZE_INVALID')
            top_k = max(1, min(parsed_size, 100))
        else:
            top_k = 50
        spans, truncated = segment_query_spans(text)

        if self.es_base_url:
            found = self._search_remote_es(spans, requested_types, size=min(max(top_k, 5), 20))
            driver_used = 'es-http'
        else:
            found = self._search_local_index(spans, requested_types)
            driver_used = 'es-local-index'

        collapsed = collapse_fuzzy_hits(found, requested_types)[:top_k]
        grouped = {
            t: {
                'entity_type': t,
                'entity_type_label': ENTITY_TYPE_LABELS[t],
                'count': 0,
                'items': [],
            }
            for t in ENABLED_ENTITY_TYPES
        }
        for hit in collapsed:
            et = hit['entity_type']
            if et in grouped:
                grouped[et]['items'].append(hit)
                grouped[et]['count'] += 1

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            'protocol': 'huaxia.entity-fuzzy.v1',
            'driver': driver_used,
            'es_index': self.es_index,
            'enabled_types': list(ENABLED_ENTITY_TYPES),
            'enabled_type_labels': [ENTITY_TYPE_LABELS[t] for t in ENABLED_ENTITY_TYPES],
            'searched_types': requested_types,
            'searched_type_labels': [ENTITY_TYPE_LABELS[t] for t in requested_types],
            'tokens': [
                {'text': sp['text'], 'start': sp['start'], 'end': sp['end'], 'code_token': bool(sp.get('code_token')), 'source': sp.get('source', 'window')}
                for sp in spans
                if sp.get('source') in ('composite_code', 'code_token', 'segment', 'clause') or len(spans) <= 36
            ][:60],
            'candidate_span_count': len(spans),
            'matches': collapsed,
            'grouped_matches': grouped,
            'match_count': len(collapsed),
            'truncated': truncated,
            'elapsed_ms': elapsed_ms,
            'score_semantics': 'ranking_only_not_probability',
        }

    def _build_hit_item(self, span: dict, entity_type: str, doc: dict, matched_on: str, matched_val: str, stage: str, score: float, es_score: float | None = None) -> dict:
        full_name, short_name, code = extract_entity_triplet(doc, entity_type)
        item = {
            'entity_type': entity_type,
            'entity_type_label': ENTITY_TYPE_LABELS[entity_type],
            'matched_category': ENTITY_TYPE_LABELS[entity_type],
            'matched_on': matched_on,
            'matched_field_label': MATCHED_FIELD_LABELS[matched_on],
            'matched_value': matched_val,
            'match_stage': stage,
            'match_stage_label': MATCH_STAGE_LABELS.get(stage, stage),
            'text': span['text'],
            'start': span['start'],
            'end': span['end'],
            'full_name': full_name,
            'short_name': short_name,
            'code': code,
            'standard_name': full_name,
            'aliases': doc.get('aliases') or ([short_name] if short_name else []),
            'codes': doc.get('codes') or ([code] if code else []),
            'entity_id': doc['entity_id'],
            'entity_version': doc.get('version', 1),
            'score': score,
        }
        if es_score is not None:
            item['es_score'] = round(float(es_score), 6)
        return item

    def _search_local_index(self, spans: list[dict], requested_types: list[str]) -> list[dict]:
        """在本地倒排内存索引中执行与 Elasticsearch 7.17 一致的 3 阶段（exact -> contains -> fuzzy）检索评分（支持20万+行毫秒级响应）。"""
        found: list[dict] = []
        with self._lock:
            inv_by_type = {t: self._inv[t] for t in requested_types}

        for span in spans:
            stext = span['text']
            is_code_tok = bool(span.get('code_token'))
            n_name = normalize_entity_name(stext)
            n_code = normalize_entity_code(stext).casefold()

            for etype in requested_types:
                inv = inv_by_type[etype]
                docs = inv['doc_list']
                if not docs:
                    continue

                # 阶段 1：O(1) 哈希精确匹配（全称、简称、代码并列同级）
                exact_by_doc: dict[int, tuple[float, str, str]] = {}
                if n_name and n_name in inv['exact_name']:
                    for doc_idx, kind, val in inv['exact_name'][n_name]:
                        prev = exact_by_doc.get(doc_idx)
                        if prev is None:
                            exact_by_doc[doc_idx] = (1.0, kind, val)
                if n_code and n_code in inv['exact_code']:
                    for doc_idx, kind, val in inv['exact_code'][n_code]:
                        if doc_idx not in exact_by_doc:
                            exact_by_doc[doc_idx] = (1.0, kind, val)

                exact_hits: list[dict] = [
                    self._build_hit_item(span, etype, docs[doc_idx], best[1], best[2], 'exact', best[0])
                    for doc_idx, best in exact_by_doc.items()
                ]
                if exact_hits:
                    found.extend(exact_hits)

                # 阶段 2：若为代码 Token 且无代码精确匹配，通过 4-gram 倒排快速定位连续代码子串包含 (如 110066 命中 110066.IB)
                if is_code_tok and not any(h['matched_on'] == 'code' for h in exact_hits):
                    if len(n_code) >= 4:
                        cand_indices = inv['code_4gram'].get(n_code[:4], ())
                        for doc_idx in cand_indices:
                            doc = docs[doc_idx]
                            _, _, code = extract_entity_triplet(doc, etype)
                            sc = align_span_to_field(stext, code, 'code', etype)
                            if sc is not None and sc < 1.0:
                                found.append(self._build_hit_item(span, etype, doc, 'code', code, 'contains', sc))

                if exact_hits or is_code_tok:
                    continue

                # 阶段 3：精确未命中时，利用 2-gram / 字符倒排召回候选集并执行子串及 OCR 编辑距离模糊匹配
                if not n_name or is_generic_boilerplate_span(stext):
                    continue
                if len(docs) <= 300:
                    cand_doc_indices = range(len(docs))
                else:
                    gram_map = inv['char_gram']
                    q_grams: list[str] = []
                    if len(n_name) >= 2:
                        q_grams = list(dict.fromkeys(n_name[i : i + 2] for i in range(len(n_name) - 1)))
                    if len(n_name) <= 4:
                        for ch in dict.fromkeys(n_name):
                            q_grams.append(ch)
                    hit_counts: Counter[int] = Counter()
                    for g in q_grams:
                        postings = gram_map.get(g)
                        if not postings:
                            continue
                        # 跳过在全库超过 35% 文档出现的极高频通用后缀 bigram（如 "有限"、"公司"），聚焦特征词根
                        if len(postings) > max(400, int(len(docs) * 0.35)):
                            continue
                        for didx in postings:
                            hit_counts[didx] += 2 if len(g) == 2 else 1
                    min_score = 2
                    cand_doc_indices = [didx for didx, sc_cnt in hit_counts.most_common(64) if sc_cnt >= min_score]

                for doc_idx in cand_doc_indices:
                    doc = docs[doc_idx]
                    full_name, short_name, _ = extract_entity_triplet(doc, etype)
                    best_fz = None
                    for kind, val in (('name', full_name), ('alias', short_name)):
                        if not val:
                            continue
                        sc = align_span_to_field(stext, val, kind, etype)
                        if sc is not None and sc < 1.0:
                            if best_fz is None or sc > best_fz[0]:
                                best_fz = (sc, kind, val)
                    if best_fz is not None:
                        found.append(self._build_hit_item(span, etype, doc, best_fz[1], best_fz[2], 'fuzzy', best_fz[0]))
        return found

    def lookup_best_entity(self, raw_mention: str, preferred_types: tuple[str, ...] = ENABLED_ENTITY_TYPES) -> dict | None:
        """针对语料已提取出的单个实体槽位（如本方产品户、对手资管户、质押债券代码/简称、对手机构），在 ES 中定位最优标准实体。"""
        mention = (raw_mention or '').strip()
        if not mention or len(mention) < 2 or is_generic_boilerplate_span(mention):
            return None
        try:
            res = self.fuzzy_match({'text': mention, 'entity_types': list(preferred_types), 'size': 20})
        except Exception:
            return None
        matches = res.get('matches') or []
        if not matches:
            return None
        prio = {t: idx for idx, t in enumerate(preferred_types)}
        best = max(
            matches,
            key=lambda m: (
                1 if m.get('match_stage') == 'exact' else 0,
                m.get('score', 0.0),
                m.get('end', 0) - m.get('start', 0),
                -prio.get(m.get('entity_type', ''), 99),
            ),
        )
        if best.get('match_stage') == 'exact':
            best_score = best.get('score', 0.0)
            best_len = best.get('end', 0) - best.get('start', 0)
            top_exact = {
                m['entity_id']
                for m in matches
                if m.get('match_stage') == 'exact'
                and m.get('score', 0.0) == best_score
                and (m.get('end', 0) - m.get('start', 0)) == best_len
            }
            if len(top_exact) == 1:
                match_status = 'matched'
                review_required = False
            else:
                match_status = 'ambiguous'
                review_required = True
        else:
            match_status = 'review_required'
            review_required = True

        return {
            'raw_mention': mention,
            'entity_id': best['entity_id'],
            'entity_type': best['entity_type'],
            'entity_type_label': best['entity_type_label'],
            'matched_on': best['matched_on'],
            'matched_field_label': best['matched_field_label'],
            'matched_value': best['matched_value'],
            'match_stage': best['match_stage'],
            'match_stage_label': best['match_stage_label'],
            'match_status': match_status,
            'review_required': review_required,
            'full_name': best['full_name'],
            'short_name': best['short_name'],
            'code': best['code'],
            'score': best['score'],
        }

    def resolve_corpus_entities(self, domain: str, message: dict, engine_out: dict) -> dict:
        """在语料解析（特别是资金语料与现券语料）完成后，自动联动 ES 识别对应的【产品（理财产品）、资管计划、债券、机构】及全称/简称/代码。"""
        t0 = time.perf_counter()
        recognitions: list[dict] = []
        seen_keys: set[tuple[str, str]] = set()
        slots: dict[str, dict | None] = {
            'our_account': None,
            'counterparty_account': None,
            'counterparty_institution': None,
            'focus_bond': None,
        }
        bond_lookup: dict[str, dict] = {}

        def _register(role_code: str, role_label: str, hit: dict | None, raw_override: str = '') -> dict | None:
            if not hit:
                return None
            rec = {
                **hit,
                'role_code': role_code,
                'role_label': role_label,
                'raw_mention': raw_override or hit.get('raw_mention') or hit.get('matched_value') or '',
            }
            dedup_key = (role_code, rec['entity_id'])
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                recognitions.append(rec)
            return rec

        raw_text = str(message.get('raw_text') or '').strip()

        if domain == 'money_market':
            cur_inqs = engine_out.get('current_results') or []
            state_inqs = (engine_out.get('state') or {}).get('inquiries') or []
            all_inqs = [*cur_inqs, *[x for x in state_inqs if x.get('inquiry_id') not in {c.get('inquiry_id') for c in cur_inqs}]]
            collaterals = engine_out.get('collateral_results') or []
            msg_items = engine_out.get('message_items') or []

            # 1. 识别本方账户（优先匹配理财产品 product / 资管计划 plan / 机构 institution）与对手账户（优先匹配资管计划 plan / 产品 product / 机构 institution）
            for inq in reversed(all_inqs):
                if inq.get('status') == 'cancelled':
                    continue
                inf = inq.get('fields') or {}
                our_raw = str(inf.get('our_account_raw') or '').strip()
                if our_raw:
                    hit = self.lookup_best_entity(our_raw, ('product', 'plan', 'institution'))
                    rec = _register('our_account', '本方产品/账户', hit, our_raw)
                    if rec and slots['our_account'] is None:
                        slots['our_account'] = rec

                cp_raw = str(inf.get('counterparty_account_raw') or '').strip()
                if cp_raw:
                    hit = self.lookup_best_entity(cp_raw, ('plan', 'product', 'institution'))
                    rec = _register('counterparty_account', '对手资管/产品户', hit, cp_raw)
                    if rec and slots['counterparty_account'] is None:
                        slots['counterparty_account'] = rec

                inst_raw = str(inf.get('counterparty_institution_raw') or '').strip()
                if inst_raw:
                    hit = self.lookup_best_entity(inst_raw, ('institution', 'plan', 'product'))
                    rec = _register('counterparty_institution', '对手机构', hit, inst_raw)
                    if rec and slots['counterparty_institution'] is None:
                        slots['counterparty_institution'] = rec

            # 2. 识别验券 / 对券与质押债券清单中的每一只债券（即使仅输入纯数字代码如 1105001 或简称如 11工行01 也能自动补齐 ES 全称/简称/代码.市场）
            for col in [*collaterals, *[x for x in msg_items if isinstance(x, dict) and x.get('bond_items')]]:
                b_acct = str(col.get('borrower_account_raw') or '').strip()
                if b_acct and slots['our_account'] is None:
                    rec = _register('our_account', '融入方产品/账户', self.lookup_best_entity(b_acct, ('product', 'plan', 'institution')), b_acct)
                    if rec:
                        slots['our_account'] = rec
                l_acct = str(col.get('lender_account_raw') or '').strip()
                if l_acct and slots['counterparty_account'] is None:
                    rec = _register('counterparty_account', '融出方资管/产品户', self.lookup_best_entity(l_acct, ('plan', 'product', 'institution')), l_acct)
                    if rec:
                        slots['counterparty_account'] = rec

                for b in (col.get('bond_items') or []):
                    b_code = str(b.get('bond_code') or '').strip()
                    b_mkt = str(b.get('market') or '').strip()
                    b_name = str(b.get('bond_name_raw') or '').strip()
                    combined = combine_bond_code(b_code, b_mkt) if b_code else ''
                    hit = None
                    if combined:
                        hit = self.lookup_best_entity(combined, ('bond',))
                    if hit is None and b_code:
                        hit = self.lookup_best_entity(b_code, ('bond',))
                    if hit is None and b_name:
                        hit = self.lookup_best_entity(b_name, ('bond',))
                    if hit:
                        raw_disp = combined or b_code or b_name
                        _register('collateral_bond', '质押/验券债券', hit, raw_disp)
                        raw_pair = f'{b_code}.{b_mkt}' if (b_code and b_mkt and '.' not in b_code) else ''
                        for k in (combined, raw_pair, b_code, b_name):
                            if k:
                                bond_lookup[k] = hit
        else:
            # 现券场景 (spot_bond)：识别询价/报价/成交中的目标现券、本方产品户、对手方与经纪商机构
            cur_inqs = engine_out.get('current_results') or []
            quotes = engine_out.get('quote_results') or []
            deals = engine_out.get('deal_results') or []

            for d in deals:
                df = d.get('fields') or {}
                d_code_raw = str(df.get('bond_code') or '').strip()
                d_mkt_raw = str(df.get('market') or '').strip()
                bc = combine_bond_code(d_code_raw, d_mkt_raw)
                bn = str(df.get('bond_name') or '').strip()
                hit = (self.lookup_best_entity(bc, ('bond',)) if bc else None) or (self.lookup_best_entity(bn, ('bond',)) if bn else None)
                if hit:
                    rec = _register('deal_bond', '成交现券', hit, bc or bn)
                    if slots['focus_bond'] is None:
                        slots['focus_bond'] = rec
                    raw_pair = f'{d_code_raw}.{d_mkt_raw}' if (d_code_raw and d_mkt_raw and '.' not in d_code_raw) else ''
                    for k in (bc, raw_pair, d_code_raw, bn):
                        if k:
                            bond_lookup[k] = hit
                for cp_fld, r_code, r_lbl in (
                    (df.get('counterparty_name'), 'counterparty_institution', '成交对手方'),
                    (df.get('our_party_name'), 'our_account', '成交本方机构/产品'),
                    (df.get('broker_raw'), 'broker_institution', '经纪商机构'),
                ):
                    s_val = str(cp_fld or '').strip()
                    if s_val:
                        _register(r_code, r_lbl, self.lookup_best_entity(s_val, ('institution', 'product', 'plan')), s_val)

            for inq in reversed(cur_inqs):
                inf = inq.get('fields') or {}
                i_code_raw = str(inf.get('bond_code') or '').strip()
                i_mkt_raw = str(inf.get('market') or '').strip()
                bc = combine_bond_code(i_code_raw, i_mkt_raw)
                bn = str(inf.get('bond_name') or '').strip()
                hit = (self.lookup_best_entity(bc, ('bond',)) if bc else None) or (self.lookup_best_entity(bn, ('bond',)) if bn else None)
                if hit:
                    rec = _register('inquiry_bond', '询价现券', hit, bc or bn)
                    if slots['focus_bond'] is None:
                        slots['focus_bond'] = rec
                    raw_pair = f'{i_code_raw}.{i_mkt_raw}' if (i_code_raw and i_mkt_raw and '.' not in i_code_raw) else ''
                    for k in (bc, raw_pair, i_code_raw, bn):
                        if k:
                            bond_lookup[k] = hit
                our_acct = str(inf.get('our_account_raw') or '').strip()
                if our_acct:
                    rec = _register('our_account', '本方产品/账户', self.lookup_best_entity(our_acct, ('product', 'plan', 'institution')), our_acct)
                    if rec and slots['our_account'] is None:
                        slots['our_account'] = rec

            for q in quotes[:100]:
                qf = q.get('fields') or {}
                q_code_raw = str(qf.get('bond_code') or '').strip()
                q_mkt_raw = str(qf.get('market') or '').strip()
                bc = combine_bond_code(q_code_raw, q_mkt_raw)
                bn = str(qf.get('bond_name') or '').strip()
                hit = (self.lookup_best_entity(bc, ('bond',)) if bc else None) or (self.lookup_best_entity(bn, ('bond',)) if bn else None)
                if hit:
                    rec = _register('quote_bond', '报价现券', hit, bc or bn)
                    if slots['focus_bond'] is None:
                        slots['focus_bond'] = rec
                    raw_pair = f'{q_code_raw}.{q_mkt_raw}' if (q_code_raw and q_mkt_raw and '.' not in q_code_raw) else ''
                    for k in (bc, raw_pair, q_code_raw, bn):
                        if k:
                            bond_lookup[k] = hit

        # 3. 对当前消息原文补充一次四类全自动分词扫描（捕捉尚未落槽位的资管产品/理财产品/债券/机构提及）
        if raw_text and len(raw_text) <= 600:
            try:
                raw_scan = self.fuzzy_match({'text': raw_text})
                scan_matches = raw_scan.get('matches') or []
                already_ids = {r['entity_id'] for r in recognitions}
                for m in scan_matches:
                    if m['entity_id'] in already_ids:
                        continue
                    already_ids.add(m['entity_id'])
                    if m.get('match_stage') == 'exact':
                        same_span_exact = {
                            x['entity_id']
                            for x in scan_matches
                            if x.get('match_stage') == 'exact'
                            and x.get('start') == m.get('start')
                            and x.get('end') == m.get('end')
                            and x.get('score') == m.get('score')
                        }
                        m_status = 'matched' if len(same_span_exact) == 1 else 'ambiguous'
                        m_review = m_status != 'matched'
                    else:
                        m_status = 'review_required'
                        m_review = True
                    _register(
                        'text_mention',
                        f"原文识别({m['entity_type_label']})",
                        {
                            'raw_mention': m['text'],
                            'entity_id': m['entity_id'],
                            'entity_type': m['entity_type'],
                            'entity_type_label': m['entity_type_label'],
                            'matched_on': m['matched_on'],
                            'matched_field_label': m['matched_field_label'],
                            'matched_value': m['matched_value'],
                            'match_stage': m['match_stage'],
                            'match_stage_label': m['match_stage_label'],
                            'match_status': m_status,
                            'review_required': m_review,
                            'full_name': m['full_name'],
                            'short_name': m['short_name'],
                            'code': m['code'],
                            'score': m['score'],
                        },
                        m['text'],
                    )
            except Exception:
                pass

        by_category_counts = {t: 0 for t in ENABLED_ENTITY_TYPES}
        seen_unique_entities: set[str] = set()
        for r in recognitions:
            if r['entity_id'] not in seen_unique_entities:
                seen_unique_entities.add(r['entity_id'])
                et = r.get('entity_type')
                if et in by_category_counts:
                    by_category_counts[et] += 1

        return {
            'driver': 'es-http' if self.es_base_url else 'es-local-index',
            'es_index': self.es_index,
            'count': len(recognitions),
            'counts_by_type': by_category_counts,
            'slots': slots,
            'bond_lookup': bond_lookup,
            'items': recognitions,
            'elapsed_ms': round((time.perf_counter() - t0) * 1000.0, 2),
        }

    def _search_remote_es(self, spans: list[dict], requested_types: list[str], size: int = 5) -> list[dict]:
        """在远端行内 Elasticsearch 7.17 集群通过 `_msearch` 执行 3 阶段（exact -> contains -> fuzzy）检索。"""
        from huaxia.es_sync_fuzzy import PRIMARY_CODE_META_KEY

        def _wildcard_lit(s: str) -> str:
            return ''.join('\\' + ch if ch in '*?\\' else ch for ch in s)

        def _ocr_patterns(s: str) -> list[str]:
            out: list[str] = []
            for cand in dict.fromkeys([s, unicodedata.normalize('NFKC', s)]):
                if 2 <= len(cand) <= 32:
                    out.append('*' + _wildcard_lit(cand) + '*')
                if 4 <= len(cand) <= 16:
                    chars = [_wildcard_lit(c) for c in cand]
                    for i in range(len(chars)):
                        out.append('*' + ''.join(chars[:i]) + '?' + ''.join(chars[i + 1 :]) + '*')
            return list(dict.fromkeys(out))

        def _msearch(bodies: list[dict]) -> list[dict]:
            if not bodies:
                return []
            all_res: list[dict] = []
            # 分批发送 _msearch，避免单次请求过大
            step = 80
            for i in range(0, len(bodies), step):
                sub = bodies[i : i + step]
                lines = []
                for b in sub:
                    lines.append(json.dumps({'index': self.es_index}, ensure_ascii=False))
                    lines.append(json.dumps(b, ensure_ascii=False))
                payload = ('\n'.join(lines) + '\n').encode('utf-8')
                resp = self._es_request('/_msearch', body=payload, method='POST', content_type='application/x-ndjson')
                rows = resp.get('responses')
                if not isinstance(rows, list) or len(rows) != len(sub):
                    raise RuntimeError('ELASTICSEARCH_MSEARCH_INVALID')
                all_res.extend(rows)
            return all_res

        exact_keys: list[tuple[dict, str]] = []
        exact_bodies: list[dict] = []
        for sp in spans:
            st = sp['text']
            st_nfkc = unicodedata.normalize('NFKC', st)
            name_variants = list(dict.fromkeys([st, st_nfkc]))
            code_variants = list(dict.fromkeys([st, st.upper(), st.lower(), st_nfkc, st_nfkc.upper(), st_nfkc.lower()]))
            for et in requested_types:
                mkey = PRIMARY_CODE_META_KEY[et]
                should: list[dict] = []
                for nv in name_variants:
                    should.append({'term': {'name.keyword': nv}})
                    should.append({'term': {'short_name': nv}})
                    should.append({'term': {'aliases.keyword': nv}})
                for cv in code_variants:
                    should.append({'term': {'code': cv}})
                    should.append({'term': {'codes': cv}})
                    should.append({'term': {f'metadata.{mkey}': cv}})
                exact_keys.append((sp, et))
                exact_bodies.append({
                    'size': size,
                    'track_total_hits': False,
                    'query': {'bool': {'filter': [{'term': {'entity_type': et}}], 'should': should, 'minimum_should_match': 1}},
                })

        found: list[dict] = []
        contains_keys: list[tuple[dict, str]] = []
        contains_bodies: list[dict] = []
        fuzzy_keys: list[tuple[dict, str]] = []
        fuzzy_bodies: list[dict] = []

        for (sp, et), row in zip(exact_keys, _msearch(exact_bodies)):
            hits = self._parse_es_row_hits(sp, et, row, 'exact')
            if hits:
                found.extend(hits)
            if sp.get('code_token') and not any(h['matched_on'] == 'code' for h in hits):
                needle = normalize_entity_code(sp['text'])
                if len(needle) >= 4:
                    pat = {'value': '*' + _wildcard_lit(needle) + '*', 'case_insensitive': True}
                    mkey = PRIMARY_CODE_META_KEY[et]
                    contains_keys.append((sp, et))
                    contains_bodies.append({
                        'size': size,
                        'track_total_hits': False,
                        'query': {
                            'bool': {
                                'filter': [{'term': {'entity_type': et}}],
                                'should': [
                                    {'wildcard': {'code': pat}},
                                    {'wildcard': {'codes': pat}},
                                    {'wildcard': {f'metadata.{mkey}': pat}},
                                ],
                                'minimum_should_match': 1,
                            }
                        },
                    })
            if hits or sp.get('code_token') or is_generic_boilerplate_span(sp['text']):
                continue
            pats = _ocr_patterns(sp['text'])
            fz_should: list[dict] = [
                {
                    'multi_match': {
                        'query': sp['text'],
                        'fields': ['name^3', 'aliases^2'],
                        'type': 'best_fields',
                        'fuzziness': 1 if len(sp['text']) <= 5 else 2,
                        'prefix_length': 0,
                        'max_expansions': 50,
                        'lenient': True,
                        'fuzzy_transpositions': True,
                    }
                }
            ]
            for p in pats:
                fz_should.append({'wildcard': {'name.keyword': {'value': p, 'case_insensitive': True}}})
                fz_should.append({'wildcard': {'aliases.keyword': {'value': p, 'case_insensitive': True}}})
                fz_should.append({'wildcard': {'short_name': {'value': p, 'case_insensitive': True}}})
            fuzzy_keys.append((sp, et))
            fuzzy_bodies.append({
                'size': size,
                'track_total_hits': False,
                'query': {'bool': {'filter': [{'term': {'entity_type': et}}], 'should': fz_should, 'minimum_should_match': 1}},
            })

        for (sp, et), row in zip(contains_keys, _msearch(contains_bodies)):
            found.extend(self._parse_es_row_hits(sp, et, row, 'contains'))
        for (sp, et), row in zip(fuzzy_keys, _msearch(fuzzy_bodies)):
            found.extend(self._parse_es_row_hits(sp, et, row, 'fuzzy'))
        return found

    def _parse_es_row_hits(self, span: dict, entity_type: str, row: dict, stage: str) -> list[dict]:
        hits_arr = ((row or {}).get('hits') or {}).get('hits') or []
        out: list[dict] = []
        for h in hits_arr:
            src = h.get('_source')
            if not isinstance(src, dict) or src.get('entity_type') != entity_type:
                continue
            if src.get('active', True) is False or src.get('reviewed', True) is False:
                continue
            full_name, short_name, code = extract_entity_triplet(src, entity_type)
            candidates = []
            if stage != 'contains':
                if full_name:
                    candidates.append(('name', full_name))
                if short_name:
                    candidates.append(('alias', short_name))
            if stage != 'fuzzy' and code:
                candidates.append(('code', code))
            best = None
            for kind, val in candidates:
                sc = align_span_to_field(span['text'], val, kind, entity_type)
                if sc is None:
                    continue
                if stage == 'exact' and sc < 1.0:
                    continue
                if best is None or sc > best[0]:
                    best = (sc, kind, val)
            if best is not None:
                eff_stage = 'exact' if best[0] >= 1.0 else stage
                es_sc = h.get('_score')
                out.append(self._build_hit_item(span, entity_type, src, best[1], best[2], eff_stage, best[0], es_sc if isinstance(es_sc, (int, float)) else None))
        return out
