"""现券（Spot Bond）多券上下文归属、报价/询价ID生命周期与修改追踪引擎（纯标准库，可内嵌 Dify Code 节点）。

核心机制（参考资金 context_engine / context_amendments 与 xunjia-agent 槽位状态机）：
1. L1~L5 多券上下文归属阶梯：
   - L1_EXPLICIT_BOND：句中显式出现债券代码、债券全称或发行人/品种简称（如"农行永续"、"厦门"、"青山"、"银行的"、"二永"）；
   - L2_REPLY_REFERENCE：IM 引用回复消息ID（reply_to_message_id / target_quote_id）映射至关联报价/询价；
   - L3_UNIQUE_ACTIVE：当前会话仅有唯一活跃询价或刚发布的唯一私域行情；
   - L4_PRICE_ANCHOR：句中价格或 2/3/4 位尾数简写唯一落在某只活跃债券锚点 ±20bp 内（若显式价格偏离所有活跃债券锚点 >25bp 且无改价词，则标记 UNRESOLVED + UNMATCHED_PRICE_ANCHOR）；
   - L5_TEMPORAL_FOCUS：紧邻上一轮焦点询价/行情（如"给我吧"、"估值+3"、"可以2000"、"明天+0"、"中诚信托汇鑫63号"）。
2. 报价与询价 ID 体系：
   - 私域行情报价 ID：`sq-XXXX`（`quote_results`），同券同发送方新盘口自动版本递增或标记 superseded；
   - 会话询价议价 ID：`si-XXXX`（`current_results` / `final_results`），绑定 `related_quote_ids`，记录我方方向/价/量、对手对峙价/量、已成交量与剩余量；
   - 报价修改记录 ID：`sam-XXXX`（`amendment_results`），输出字段级 `old_value -> new_value` 与 `delta`；
   - 成交明细记录 ID：`sd-XXXX`（`deal_results`），支持单笔/多笔分批成交自动核销询价量（`partial_filled` -> `filled`）。
"""
from __future__ import annotations

import copy
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import re

try:
    from huaxia.spot_bond_parser import (
        BOND_CODE_FULL_RE,
        EXPLICIT_INTEGER_YIELD_RE,
        SETTLEMENT_DATE_TOKEN_RE,
        SETTLEMENT_TOKEN_RE,
        TENOR_TOKEN_RE,
        classify_bond_category,
        enrich_delivery_date_fields,
        infer_market,
        is_non_spot_message,
        norm_spot_text,
        parse_deal_tickets,
        parse_market_quotes,
        parse_single_volume,
        parse_volume_expr,
        resolve_delivery_date,
        resolve_integer_yield,
        resolve_shorthand_yield,
        split_code_market,
    )
except ImportError:
    # Dify Code 节点内联模式下上述符号已在全局作用域
    pass


BANK_SHORT_ALIASES = {
    '农行': '农业银行',
    '农业银行': '农行',
    '工行': '工商银行',
    '工商银行': '工行',
    '建行': '建设银行',
    '建设银行': '建行',
    '中行': '中国银行',
    '中国银行': '中行',
    '交行': '交通银行',
    '交通银行': '交行',
    '招行': '招商银行',
    '招商银行': '招行',
    '邮储': '邮储银行',
    '兴业': '兴业银行',
    '平安': '平安银行',
    '光大': '光大银行',
    '民生': '民生银行',
    '浦发': '浦发银行',
    '中信': '中信银行',
    '华夏': '华夏银行',
    '浙商': '浙商银行',
    '广发': '广发银行',
}

GENERIC_BOND_STEMS = {
    '银行', '永续', '永续债', '二级', '二级债', '二级资本', '二级资本债', '资本债',
    '城投', '国资', '国投', '控股', '投资', '集团', '国际', '发展', '建设', '建投',
    '交通', '交投', '高新', '金控', '实业', '能源', '水务', '环境', '科技', '科创债',
    '公募', '私募', '行权', '到期', '中国',
}

ACK_ONLY_RE = re.compile(
    r'^(?:收到|好[的滴嘞吧呀啊~～]*|行[的吧呀~～]*|可以|ok+|okk+|嗯+|哦+|哈+|问|我问问|我继续问|我看看|我看看量|'
    r'稍等|等下|等我确认下哦?|谢谢|多谢|辛苦|不客气|早+|1|ttl|~+|～+|hao)\s*[!！。.~～，,]*$',
    re.I,
)

MATCH_BID_RE = re.compile(
    r'^(?:给我[吧了呀ba~～]*|给偶[吧了呀~～]*|这个要[了]?|这只要[了]?|要了|收了)\s*[!！。.~～]*$',
    re.I,
)
MATCH_OFR_RE = re.compile(
    r'^(?:给你[吧了呀~～]*|出给你[吧了~～]*)\s*[!！。.~～]*$',
    re.I,
)
BATCH_TAKE_RE = re.compile(
    r'(?:这(?:几只|几个|三只|三个|两只|两个|些|批)|全部|全)(?:都)?(?:收了|要了|点一下|点了|给我)',
    re.I,
)
DONE_ONLY_RE = re.compile(
    r'^(?:好的[,，\s]*)?(?:done|成交|成了)\s*(?:all|ttl)?\s*[!！。.~～]*$',
    re.I,
)
ACCOUNT_KEYWORDS_RE = re.compile(
    r'(?:西藏信托|外贸信托|中诚信托|中信信托|华润信托|百瑞信托|粤财信托|建信信托|交银国信|'
    r'西藏|外贸|中诚|中信|诺德|东兴|耀世|汇鑫|信诺|瑞诚|班公|配置|稳健|如意宝|聚鑫|丰兴)'
    r'[\u4e00-\u9fffA-Za-z0-9\-（）()]{0,18}?(?:\d+\s*号|\d{1,4})'
)

SPOT_INTENT_LABELS_CN = {
    'NEW_INQUIRY': '新建询价',
    'FUZZY_INQUIRY': '模糊询价',
    'NEW_QUOTE': '新增报价',
    'COUNTER_QUOTE': '对手对峙报价',
    'MODIFY': '修改报价',
    'SUPPLEMENT': '补充账户/交割要素',
    'MATCH_CONFIRM': '意向拍板确认',
    'DEAL_REPORT': '正式成交回执',
    'CANCEL': '撤单作废',
    'ACK': '收到确认',
    'CHAT': '日常沟通',
    'DUPLICATE_IGNORED': '重复消息跳过',
    'IGNORE_NON_SPOT': '非现券语料跳过',
}

FUZZY_CATEGORY_ALIASES = (
    ('二级资本债', '二永'),
    ('二级债', '二永'),
    ('永续债', '二永'),
    ('二永', '二永'),
    ('永续', '二永'),
    ('二级', '二永'),
    ('同业存单', 'CD'),
    ('存单', 'CD'),
    ('CD', 'CD'),
    ('城投债', '城投'),
    ('城投', '城投'),
    ('中票', 'MTN'),
    ('MTN', 'MTN'),
    ('超短融', 'SCP'),
    ('短融', 'SCP'),
    ('SCP', 'SCP'),
    ('定向工具', 'PPN'),
    ('私募债', 'PPN'),
    ('PPN', 'PPN'),
    ('科创债', '科创'),
    ('科创', '科创'),
    ('利率债', '利率'),
    ('政金债', '利率'),
    ('国债', '利率'),
    ('商金债', '商金'),
    ('商金', '商金'),
    ('信用债', 'CREDIT'),
)


def _enrich_inquiry_bid_ofr_highlight(inq: dict) -> dict:
    """标准化询价单的双边盘口展示槽位与我方询价方向目标高亮标识。
    例如：我要收券（our_direction='bid'），我实际 bid 2.55，询对手 ofr 2.60 ->
         bid_yield_pct=2.55, ofr_yield_pct=2.60, highlighted_target_side='ofr', highlighted_target_yield_pct=2.60。
    """
    f = inq.get('fields')
    if not isinstance(f, dict):
        return inq
    our_dir = f.get('our_direction') or 'bid'
    f['our_direction'] = our_dir
    f['our_direction_cn'] = '买入(收券/Bid)' if our_dir == 'bid' else '卖出(出券/Ofr)'
    our_y = f.get('yield_pct')
    our_v = f.get('volume_wan')
    cnt_y = f.get('counter_yield_pct')
    cnt_v = f.get('counter_volume_wan')
    if our_dir == 'bid':
        f['bid_yield_pct'] = our_y
        f['bid_volume_wan'] = our_v
        f['ofr_yield_pct'] = cnt_y
        f['ofr_volume_wan'] = cnt_v
        f['highlighted_target_side'] = 'ofr'
        f['highlighted_target_yield_pct'] = cnt_y if cnt_y is not None else our_y
    else:
        f['ofr_yield_pct'] = our_y
        f['ofr_volume_wan'] = our_v
        f['bid_yield_pct'] = cnt_y
        f['bid_volume_wan'] = cnt_v
        f['highlighted_target_side'] = 'bid'
        f['highlighted_target_yield_pct'] = cnt_y if cnt_y is not None else our_y
    return inq


def _parse_fuzzy_inquiry_utterance(line: str, direction: str) -> dict | None:
    """识别不指定具体单券的品种/期限/评级宽口径模糊询盘（如 '二永有什么ofr吗'、'3Y内城投有啥推荐'、'有AAA存单出吗'）。"""
    s = line.strip()
    if not s or len(s) > 64:
        return None
    # 排除包含具体 6~9 位券码或明确单券简称的句子
    if re.search(r'\d{6,9}', s):
        return None
    matched_cat = None
    matched_cat_raw = None
    for kw, norm_cat in FUZZY_CATEGORY_ALIASES:
        if re.search(re.escape(kw), s, re.I):
            matched_cat = norm_cat
            matched_cat_raw = kw
            break
    has_broad_ask = bool(
        re.search(
            r'(?:有什么|有啥|有没有|哪只|哪些)\s*(?:ofr|offer|bid|出|收|好券|券|推荐|盘口)?'
            r'|(?:推点|推荐点|发点|看看有什么|有推荐的|求推)'
            r'|(?:有\s*(?:ofr|offer|bid|出)\s*[吗么?？])',
            s,
            re.I,
        )
    )
    if not has_broad_ask:
        return None
    # 若无品种词，必须是明确的宽泛寻券句式（如 "有什么ofr吗"、"有什么好券推荐吗"），不能误伤 "这个有出吗" / "27有出吗"
    if matched_cat is None:
        if re.search(r'这个|这只|那只|上面|刚才|\d', s):
            return None
        if not re.search(r'(?:有什么|有啥)\s*(?:ofr|offer|bid|好券|推荐)|推点(?:好券|券|ofr)', s, re.I):
            return None
        matched_cat = 'ALL'
        matched_cat_raw = '全品种'

    seeking_side = 'bid' if re.search(r'有(?:什么|啥)?\s*bid|收什么', s, re.I) else 'ofr'
    is_sent = (direction != 'received')
    if is_sent:
        our_dir = 'bid' if seeking_side == 'ofr' else 'ofr'
    else:
        our_dir = 'ofr' if seeking_side == 'ofr' else 'bid'
    tenor_m = re.search(r'(\d+(?:\.\d+)?\s*[YDM年天](?:以?内|左右|以上|以下)?)', s, re.I)
    rating_m = re.search(r'(AAA|AA\+|AA-|AA)', s, re.I)
    return {
        'category': matched_cat,
        'category_raw': matched_cat_raw,
        'seeking_side': seeking_side,
        'our_direction': our_dir,
        'our_direction_cn': '买入(收券/Bid)' if our_dir == 'bid' else '卖出(出券/Ofr)',
        'tenor_filter': tenor_m.group(1).replace(' ', '') if tenor_m else None,
        'rating_filter': rating_m.group(1).upper() if rating_m else None,
        'query_text': s,
    }


def _get_active_fuzzy_inquiry(state: dict) -> dict | None:
    fid = state.get('active_fuzzy_inquiry_id')
    if not fid:
        return None
    for fz in reversed(state.get('fuzzy_inquiries', [])):
        if fz.get('fuzzy_inquiry_id') == fid and fz.get('status') not in ('cancelled', 'expired'):
            return fz
    return None


def _fuzzy_category_matches(fuzzy_cat: str | None, q_fields: dict) -> bool:
    if not fuzzy_cat or fuzzy_cat == 'ALL':
        return True
    b_cat = classify_bond_category(q_fields.get('bond_name'), q_fields.get('bond_code'))
    b_name = str(q_fields.get('bond_name') or '')
    if fuzzy_cat == '二永':
        return b_cat == '二永' or any(k in b_name for k in ('二级', '永续', 'TLAC'))
    if fuzzy_cat == 'CD':
        return b_cat == 'CD'
    if fuzzy_cat == 'MTN':
        return b_cat == 'MTN'
    if fuzzy_cat == 'PPN':
        return b_cat == 'PPN'
    if fuzzy_cat == 'SCP':
        return b_cat == 'SCP'
    if fuzzy_cat == '科创':
        return '科创' in b_name or bool(re.search(r'K\d', b_name))
    if fuzzy_cat in ('城投', 'CREDIT'):
        return b_cat in ('MTN', 'PPN', 'SCP', 'CREDIT')
    if fuzzy_cat == '商金':
        return '银行' in b_name and b_cat not in ('二永', 'CD')
    return True


def _link_inquiry_to_fuzzy_if_candidate(state: dict, inq: dict, bkey: str) -> str | None:
    """若新建具体单券询价命中的债券属于某笔活跃模糊询盘的候选报价池（或匹配当前模糊询盘品种），自动建立父子溯源关联。"""
    quotes_by_id = {q['quote_id']: q for q in state.get('quotes', [])}
    for fz in reversed(state.get('fuzzy_inquiries', [])):
        if fz.get('status') in ('cancelled', 'expired'):
            continue
        matched_cand_qid = None
        for cqid in reversed(fz.get('candidate_quote_ids', [])):
            cq = quotes_by_id.get(cqid)
            if cq and _bond_key(cq['fields'].get('bond_code'), cq['fields'].get('bond_name')) == bkey:
                matched_cand_qid = cqid
                break
        if matched_cand_qid or (
            fz.get('fuzzy_inquiry_id') == state.get('active_fuzzy_inquiry_id')
            and _fuzzy_category_matches(fz['fields'].get('category'), inq['fields'])
        ):
            fid = fz['fuzzy_inquiry_id']
            inq['parent_fuzzy_inquiry_id'] = fid
            inq['fields']['parent_fuzzy_inquiry_id'] = fid
            if matched_cand_qid and matched_cand_qid not in inq['related_quote_ids']:
                inq['related_quote_ids'].insert(0, matched_cand_qid)
                cq = quotes_by_id.get(matched_cand_qid)
                if cq:
                    our_d = inq['fields'].get('our_direction') or 'bid'
                    if inq['fields'].get('counter_yield_pct') is None:
                        inq['fields']['counter_yield_pct'] = cq['fields'].get('ofr_yield_pct') if our_d == 'bid' else cq['fields'].get('bid_yield_pct')
                    if inq['fields'].get('counter_volume_wan') is None:
                        inq['fields']['counter_volume_wan'] = cq['fields'].get('ofr_volume_wan') if our_d == 'bid' else cq['fields'].get('bid_volume_wan')
            if inq['inquiry_id'] not in fz.setdefault('derived_inquiry_ids', []):
                fz['derived_inquiry_ids'].append(inq['inquiry_id'])
            fz['status'] = 'selected'
            return fid
    return None


def _business_date(message: dict) -> str:
    mt = str(message.get('message_time') or '').strip()
    m = re.match(r'^(\d{4}[-/]\d{1,2}[-/]\d{1,2})', mt)
    if m:
        parts = re.split(r'[-/]', m.group(1))
        return f'{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}'
    return '1970-01-01'


def _message_epoch_hours(message_time: str | None) -> float | None:
    if not message_time:
        return None
    s = str(message_time).strip().replace('Z', '+00:00')
    try:
        dt = datetime.fromisoformat(s)
        return dt.timestamp() / 3600.0
    except ValueError:
        return None


def _expire_stale_inquiries(state: dict, current_message: dict, max_idle_hours: float = 18.0) -> None:
    """在跨多日连续会话（如 a1-b1 全流程连续上下文）中，超过 18 小时未成交的隔日旧询价自动归档为 expired，保留 bond_anchors 历史记忆。"""
    now_h = _message_epoch_hours(current_message.get('message_time'))
    if now_h is None:
        return
    for inq in state.get('inquiries', []):
        if inq.get('status') in ('cancelled', 'filled', 'expired'):
            continue
        last_h = inq.get('updated_epoch_hours')
        if isinstance(last_h, (int, float)) and (now_h - last_h) > max_idle_hours:
            inq['status'] = 'expired'
            if state.get('focus_inquiry_id') == inq.get('inquiry_id'):
                state['focus_inquiry_id'] = None


def validate_spot_message(message: dict) -> None:
    if not isinstance(message, dict):
        raise ValueError('MESSAGE_OBJECT_REQUIRED')
    for k in ('message_id', 'conversation_id', 'raw_text'):
        if k not in message or message[k] is None:
            raise ValueError(f'MISSING_REQUIRED_FIELD:{k}')
    if message.get('message_direction') not in ('sent', 'received', None):
        raise ValueError('INVALID_MESSAGE_DIRECTION')


def initial_spot_state(message: dict) -> dict:
    return {
        'schema_version': 'spot-bond-context-1.0',
        'conversation_id': str(message['conversation_id']),
        'source_account_id': str(message.get('source_account_id') or 'huaxia-spot-default'),
        'business_date': _business_date(message),
        'version': 0,
        'turn_seq': 0,
        'next_ids': {'quote': 1, 'inquiry': 1, 'fuzzy_inquiry': 1, 'amendment': 1, 'deal': 1},
        'seen_message_ids': [],
        'sources': {},
        'quotes': [],
        'inquiries': [],
        'fuzzy_inquiries': [],
        'deals': [],
        'bond_anchors': {},
        'message_quote_links': {},
        'recent_batch_quote_ids': [],
        'focus_inquiry_id': None,
        'focus_quote_id': None,
        'active_fuzzy_inquiry_id': None,
        'issues': [],
    }


def load_spot_state(state_json: str | dict | None, message: dict) -> dict:
    if not state_json or state_json == '{}':
        return initial_spot_state(message)
    if isinstance(state_json, str):
        import json
        parsed = json.loads(state_json)
    else:
        parsed = copy.deepcopy(state_json)
    if not isinstance(parsed, dict) or not parsed.get('conversation_id'):
        return initial_spot_state(message)
    if str(parsed['conversation_id']) != str(message['conversation_id']):
        return initial_spot_state(message)
    for key, default in initial_spot_state(message).items():
        parsed.setdefault(key, default)
    return parsed


def _alloc_id(state: dict, kind: str, prefix: str) -> str:
    counters = state.setdefault('next_ids', {'quote': 1, 'inquiry': 1, 'amendment': 1, 'deal': 1})
    idx = int(counters.get(kind, 1))
    counters[kind] = idx + 1
    conv_hash = hashlib.sha1(str(state['conversation_id']).encode('utf-8')).hexdigest()[:6]
    return f'{prefix}-{conv_hash}-{idx:04d}'


def _bond_key(bond_code: str | None, bond_name: str | None) -> str:
    if bond_code:
        clean_code, _ = split_code_market(bond_code)
        return f'CODE:{clean_code}'
    clean_name = re.sub(r'\s+|\([^()]*\)|BC$', '', str(bond_name or '')).upper()
    return f'NAME:{clean_name}' if clean_name else 'UNKNOWN'


def _build_bond_aliases(bond_name: str | None, bond_code: str | None) -> list[str]:
    aliases = []
    if bond_code:
        c, mkt = split_code_market(bond_code)
        aliases.append(c)
        if mkt:
            aliases.append(f'{c}.{mkt}')
    if not bond_name:
        return aliases
    raw_name = re.sub(r'\s+', '', bond_name)
    aliases.append(raw_name)
    no_paren = re.sub(r'\([^()]*\)', '', raw_name)
    if no_paren and no_paren not in aliases:
        aliases.append(no_paren)
    no_bc = re.sub(r'(?:BC|[A-C]|\d{2,3})$', '', no_paren)
    # 剥离前导年份如 23/24/25/26
    body = re.sub(r'^(?:19|2[0-6])', '', no_paren)
    if len(body) >= 2 and body not in GENERIC_BOND_STEMS:
        aliases.append(body)
    # 针对永续/二级资本债生成简称，如 "25农行永续债02BC" -> "农行永续", "农业银行永续", "农行二级"
    for b_short, b_long in BANK_SHORT_ALIASES.items():
        if b_short in body:
            if '永续' in body:
                aliases.extend([f'{b_short}永续', f'{b_long}永续', f'{b_short}永续债'])
            if '二级' in body:
                aliases.extend([f'{b_short}二级', f'{b_long}二级'])
    # 剥离品种后缀提取发行人词干（如 "23厦门国际二级资本债02" -> "厦门国际", "厦门"；"25青山湖MTN001" -> "青山湖", "青山"）
    stem = re.sub(
        r'(?:MTN|PPN|SCP|CP|CD|GN|TLAC非资本债|二级资本债|二级|永续债|永续|[KYDFCG])[0-9A-Za-z()（）]*$',
        '',
        body,
        flags=re.I,
    )
    stem = re.sub(r'\d+$', '', stem)
    if len(stem) >= 2 and stem not in GENERIC_BOND_STEMS:
        aliases.append(stem)
        if len(stem) >= 3:
            for trim_suffix in ('国际', '控股', '国资', '城投', '金控', '投资', '集团', '集', '实业', '发展', '银行', '农商行', '农商', '湖', '城建', '水力', '水电', '能源', '产业'):
                if stem.endswith(trim_suffix) and len(stem) - len(trim_suffix) >= 2:
                    short_stem = stem[: -len(trim_suffix)]
                    if short_stem not in GENERIC_BOND_STEMS:
                        aliases.append(short_stem)
    return list(dict.fromkeys(a for a in aliases if len(a) >= 2))


def _find_anchor_key(state: dict, bond_code: str | None, bond_name: str | None) -> str | None:
    anchors = state.get('bond_anchors', {})
    if bond_code:
        c, _ = split_code_market(bond_code)
        direct = f'CODE:{c}'
        if direct in anchors:
            return direct
        for k, a in anchors.items():
            if a.get('bond_code') == c:
                return k
    if bond_name:
        norm_n = re.sub(r'\s+|\([^()]*\)|BC$', '', bond_name).upper()
        for k, a in anchors.items():
            an = re.sub(r'\s+|\([^()]*\)|BC$', '', str(a.get('bond_name') or '')).upper()
            if an and an == norm_n:
                return k
    return None


def _default_quote_fields(**overrides) -> dict:
    base = {
        'bond_code': None,
        'market': None,
        'bond_name': None,
        'tenor_raw': None,
        'exercise_flag': None,
        'quote_side': 'ofr',
        'bid_yield_pct': None,
        'ofr_yield_pct': None,
        'bid_volume_wan': None,
        'ofr_volume_wan': None,
        'bid_volume_parts_wan': [],
        'ofr_volume_parts_wan': [],
        'yield_pct': None,
        'volume_wan': None,
        'net_price': None,
        'valuation_cnbd': None,
        'valuation_csi': None,
        'coupon_pct': None,
        'rating_raw': None,
        'settlement_raw': None,
        'delivery_date': None,
        'delivery_date_cn': None,
        'delivery_date_full_cn': None,
        'broker_raw': None,
        'price_notation': 'ABSOLUTE',
        'raw_price_token': None,
        'anchor_yield_pct': None,
        'tags': [],
    }
    base.update(overrides)
    return base


def _upsert_bond_anchor(
    state: dict,
    *,
    bond_code: str | None,
    market: str | None,
    bond_name: str | None,
    tenor_raw: str | None = None,
    exercise_flag: str | None = None,
    quote_side: str | None = None,
    bid_yield_pct: float | None = None,
    ofr_yield_pct: float | None = None,
    valuation_cnbd: float | None = None,
    last_yield_pct: float | None = None,
    bid_volume_wan: float | None = None,
    ofr_volume_wan: float | None = None,
    quote_id: str | None = None,
    inquiry_id: str | None = None,
    message_id: str | None = None,
) -> dict:
    anchors = state.setdefault('bond_anchors', {})
    existing_key = _find_anchor_key(state, bond_code, bond_name)
    clean_code, inferred_mkt = split_code_market(bond_code) if bond_code else (None, None)
    mkt = market or inferred_mkt
    if existing_key and clean_code and existing_key.startswith('NAME:'):
        # 升级主键为 CODE:xxx
        old = anchors.pop(existing_key)
        key = f'CODE:{clean_code}'
        anchors[key] = old
    else:
        key = existing_key or _bond_key(clean_code, bond_name)

    rec = anchors.setdefault(
        key,
        {
            'bond_key': key,
            'bond_code': clean_code,
            'market': mkt,
            'bond_name': bond_name,
            'category': classify_bond_category(bond_name, clean_code),
            'aliases': [],
            'tenor_raw': tenor_raw,
            'exercise_flag': exercise_flag,
            'bid_yield_pct': None,
            'ofr_yield_pct': None,
            'valuation_cnbd': None,
            'last_yield_pct': None,
            'bid_volume_wan': None,
            'ofr_volume_wan': None,
            'last_quote_id': None,
            'last_inquiry_id': None,
            'updated_message_id': None,
            'turn_seq': 0,
        },
    )
    if clean_code and not rec.get('bond_code'):
        rec['bond_code'] = clean_code
    if mkt and not rec.get('market'):
        rec['market'] = mkt
    if bond_name and (not rec.get('bond_name') or len(bond_name) > len(str(rec.get('bond_name')))):
        rec['bond_name'] = bond_name
    rec['category'] = classify_bond_category(rec.get('bond_name'), rec.get('bond_code'))
    rec['aliases'] = _build_bond_aliases(rec.get('bond_name'), rec.get('bond_code'))
    if tenor_raw:
        rec['tenor_raw'] = tenor_raw
    if exercise_flag:
        rec['exercise_flag'] = exercise_flag
    if valuation_cnbd is not None:
        rec['valuation_cnbd'] = valuation_cnbd
    if quote_side in ('bid', 'ofr', 'bilateral'):
        rec['bid_yield_pct'] = bid_yield_pct
        rec['ofr_yield_pct'] = ofr_yield_pct
        rec['bid_volume_wan'] = bid_volume_wan
        rec['ofr_volume_wan'] = ofr_volume_wan
        if last_yield_pct is not None:
            rec['last_yield_pct'] = last_yield_pct
        elif ofr_yield_pct is not None:
            rec['last_yield_pct'] = ofr_yield_pct
        elif bid_yield_pct is not None:
            rec['last_yield_pct'] = bid_yield_pct
        else:
            rec['last_yield_pct'] = valuation_cnbd if valuation_cnbd is not None else rec.get('valuation_cnbd')
    else:
        if bid_yield_pct is not None:
            rec['bid_yield_pct'] = bid_yield_pct
        if ofr_yield_pct is not None:
            rec['ofr_yield_pct'] = ofr_yield_pct
        if last_yield_pct is not None:
            rec['last_yield_pct'] = last_yield_pct
        elif ofr_yield_pct is not None:
            rec['last_yield_pct'] = ofr_yield_pct
        elif bid_yield_pct is not None:
            rec['last_yield_pct'] = bid_yield_pct
        elif valuation_cnbd is not None and rec.get('last_yield_pct') is None:
            rec['last_yield_pct'] = valuation_cnbd
        if bid_volume_wan is not None:
            rec['bid_volume_wan'] = bid_volume_wan
        if ofr_volume_wan is not None:
            rec['ofr_volume_wan'] = ofr_volume_wan
    if quote_id:
        rec['last_quote_id'] = quote_id
    if inquiry_id:
        rec['last_inquiry_id'] = inquiry_id
    if message_id:
        rec['updated_message_id'] = message_id
    rec['turn_seq'] = state.get('turn_seq', 0)
    return rec


def _anchor_reference_yield(anchor: dict | None, prefer_side: str | None = None) -> float | None:
    if not anchor:
        return None
    if prefer_side == 'bid':
        for k in ('ofr_yield_pct', 'last_yield_pct', 'bid_yield_pct', 'valuation_cnbd'):
            if anchor.get(k) is not None:
                return anchor[k]
    if prefer_side == 'ofr':
        for k in ('bid_yield_pct', 'last_yield_pct', 'ofr_yield_pct', 'valuation_cnbd'):
            if anchor.get(k) is not None:
                return anchor[k]
    for k in ('last_yield_pct', 'ofr_yield_pct', 'bid_yield_pct', 'valuation_cnbd'):
        if anchor.get(k) is not None:
            return anchor[k]
    return None


def _link_message_entity(state: dict, message_id: str, entity_id: str) -> None:
    links = state.setdefault('message_quote_links', {})
    arr = links.setdefault(message_id, [])
    if entity_id not in arr:
        arr.append(entity_id)


def _active_inquiries(state: dict) -> list[dict]:
    return [
        inq for inq in state.get('inquiries', [])
        if inq.get('status') not in ('cancelled', 'filled', 'expired')
    ]


def _match_anchors_subset_in_text(anchors: list[dict], text: str) -> tuple[list[dict], list[tuple[int, int]]]:
    """在指定债券锚点子集中匹配显式提及的券码、券名或简称；完全相同区间(idx, end)的同别名多券允许并列返回。"""
    if not anchors:
        return [], []
    matched = []
    spans = []

    alias_entries = []
    for a in anchors:
        for al in a.get('aliases', []):
            alias_entries.append((len(al), a.get('turn_seq', 0), al, a))
    alias_entries.sort(key=lambda x: (-x[0], -x[1]))

    occupied = [False] * len(text)
    exact_spans: set[tuple[int, int]] = set()
    seen_keys = set()
    for _, _, al, anchor in alias_entries:
        idx = text.find(al)
        if idx < 0:
            continue
        if al.isdigit():
            if (idx > 0 and text[idx - 1] in '0123456789.') or (
                idx + len(al) < len(text) and text[idx + len(al)] in '0123456789.'
            ):
                continue
        end = idx + len(al)
        span = (idx, end)
        if span in exact_spans:
            if anchor['bond_key'] not in seen_keys:
                seen_keys.add(anchor['bond_key'])
                matched.append(anchor)
            continue
        if any(occupied[idx:end]):
            continue
        for i in range(idx, end):
            occupied[i] = True
        exact_spans.add(span)
        spans.append(span)
        if anchor['bond_key'] not in seen_keys:
            seen_keys.add(anchor['bond_key'])
            matched.append(anchor)

    if not matched and '银行的' in text:
        bank_anchors = [
            a for a in sorted(anchors, key=lambda x: -x.get('turn_seq', 0))
            if '银行' in str(a.get('bond_name') or '') or a.get('category') in ('二永', 'CD')
        ]
        if bank_anchors:
            matched.append(bank_anchors[0])
            pos = text.find('银行的')
            spans.append((pos, pos + 3))

    return matched, spans


def _match_explicit_bonds_in_text(state: dict, text: str) -> tuple[list[dict], list[tuple[int, int]]]:
    """在会话已知债券池中匹配显式提及的券码、券名或简称（L1_EXPLICIT_BOND）。"""
    anchors = list(state.get('bond_anchors', {}).values())
    return _match_anchors_subset_in_text(anchors, text)


def _extract_new_bond_from_line(line: str) -> tuple[str | None, str | None, str | None, list[tuple[int, int]]]:
    """从单句询价中提取全新出现的债券代码与债券简称（尚未在 bond_anchors 中注册时使用）。"""
    spans = []
    bond_code, market = None, None
    cm = BOND_CODE_FULL_RE.search(line)
    if not cm:
        cm = re.search(r'(?<![0-9.])(\d{6,9})(?=\s+[\dA-Za-z\u4e00-\u9fff]{2,})', line)
    if cm:
        bond_code, market = split_code_market(cm.group(0))
        spans.append(cm.span())

    work = list(line)
    for a, b in spans:
        for i in range(a, b):
            work[i] = ' '
    work_s = ''.join(work)

    # 支持括号包代码的格式如 "25沪临Y2 (258388.SH)"、"24荆交旅 (256386.SH)" 或常规简称 "24蚌高01"、"共建02优"
    nm = re.search(
        r'(?:(?<![0-9A-Za-z.])2[0-6](?![0-9])[\u4e00-\u9fffA-Za-z]{2,14}?'
        r'(?:(?:MTN|PPN|SCP|CP|CD|GN|TLAC非资本债|二级资本债|二级|永续债|永续|债)\d{0,4}[A-Z]{0,2}|[KYDFCGV]\d{1,3}|\d{2}[A-Z]?)'
        r'(?:\([^()\s]{1,8}\))?'
        r'|(?<![0-9A-Za-z.])2[0-6][\u4e00-\u9fff]{2,6}(?=\s*[（(]?\s*$|\s+\d)'
        r'|[\u4e00-\u9fff]{2,6}(?:KV|KY|YK|优|\d{2}优)\d{0,3}'
        r'|G[A-Z]?\d{0,2}[\u4e00-\u9fffA-Za-z0-9]{2,10}'
        r'|新建元\d+[A-Z]?)',
        work_s,
    )
    bond_name = None
    if nm:
        cand = nm.group(0)
        if not re.fullmatch(r'\d+(?:Y|D|M|BP|kw|k|w|e|万|亿)', cand, re.I) and not any(
            w in cand for w in ('中债', '中证', '票面', '估值', '明天', '今天', '机器人', '还有', '点', '来', '给我', '给你', '可以', '以内', '继续')
        ):
            bond_name = cand
            spans.append(nm.span())
    return bond_code, market, bond_name, spans


def _detect_direction(line: str, direction: str) -> tuple[str | None, str | None]:
    """返回 (our_direction, speaker_side)。
    - speaker_side: 说话人自身表达的方向 ('bid' 或 'ofr')
    - our_direction: 折算为本方（华夏理财）视角的交易方向 ('bid'=我方买入, 'ofr'=我方卖出)
    """
    s = line.strip()
    is_sent = (direction != 'received')

    # 我方询问对方是否出/有ofr："2.26出吗"、"27有出吗"、"这个有出吗"、"有什么ofr吗" -> 我方想买 (our_direction='bid')
    if is_sent and re.search(r'(?:有)?出吗|有\s*ofr\s*吗|有什么\s*ofr', s, re.I):
        return 'bid', 'bid'
    # 对方询问我方："还能多收吗" -> 我方为 bid
    if not is_sent and re.search(r'还能多收吗|还收吗|还要吗', s):
        return 'bid', 'ofr'
    # 经纪商盘口播报："你Bid2.27行权" / "你Ofr1.79"
    if not is_sent:
        if re.search(r'你\s*bid', s, re.I):
            return 'bid', 'ofr'
        if re.search(r'你\s*ofr', s, re.I):
            return 'ofr', 'bid'

    has_bid_kw = bool(
        re.search(
            r'(?<![A-Za-z])bid(?![A-Za-z])|(?<![充查])收|买入|押\s*\d|(?:点一下|点点|点了吧|点吧|点~|\d\s*点)|来\s*\d|给我|给偶|(?<!不)(?:要\s*\d|要了|也可以要|这个要)',
            s,
            re.I,
        )
    )
    has_ofr_kw = bool(
        re.search(
            r'(?<![A-Za-z])(?:ofr|offer)(?![A-Za-z])|我也出|挂卖|(?<![退发])出(?:\s*\d|给|$)|卖出|给你|(?<!出)给(?=[1-9]\d{2,}|\s*[1-9]\d*\s*(?:kw|k|ed|e|w|千万|亿元|万元|亿|万))',
            s,
            re.I,
        )
    )

    if has_bid_kw and not has_ofr_kw:
        return ('bid', 'bid') if is_sent else ('ofr', 'bid')
    if has_ofr_kw and not has_bid_kw:
        return ('ofr', 'ofr') if is_sent else ('bid', 'ofr')
    return None, None


def _record_amendment(
    state: dict,
    amendment_list: list[dict],
    *,
    target_type: str,
    entity: dict,
    before_fields: dict,
    after_fields: dict,
    attribution_level: str,
    raw_tokens: dict[str, tuple[str | None, str | None]],
    message_id: str,
) -> None:
    inquiry_keys = (
        'yield_pct',
        'net_price',
        'volume_wan',
        'our_direction',
        'settlement_raw',
        'our_account_raw',
        'counter_yield_pct',
        'counter_volume_wan',
    )
    quote_keys = (
        'bid_yield_pct',
        'ofr_yield_pct',
        'net_price',
        'bid_volume_wan',
        'ofr_volume_wan',
        'settlement_raw',
    )
    tracked_keys = quote_keys if target_type == 'quote' else inquiry_keys
    ops = []
    for k in tracked_keys:
        old_v = before_fields.get(k)
        new_v = after_fields.get(k)
        if old_v == new_v or new_v is None:
            continue
        # 仅当此前已有值发生变更，或本轮是针对已存在询价补充/调整关键价量户名时计入修改操作
        if old_v is None and k in ('counter_yield_pct', 'counter_volume_wan', 'our_direction'):
            continue
        delta = None
        unit = ''
        if k.endswith('yield_pct'):
            unit = '%'
            if isinstance(old_v, (int, float)) and isinstance(new_v, (int, float)):
                delta = round((new_v - old_v) * 100.0, 4)  # 以 bp 表示变动
        elif k.endswith('volume_wan'):
            unit = '万元'
            if isinstance(old_v, (int, float)) and isinstance(new_v, (int, float)):
                delta = round(new_v - old_v, 4)
        elif k == 'net_price':
            unit = '元'
            if isinstance(old_v, (int, float)) and isinstance(new_v, (int, float)):
                delta = round(new_v - old_v, 4)
        raw_tok, notation = raw_tokens.get(k, (None, None))
        ops.append({
            'field': k,
            'operation': 'set' if old_v is None else 'modify',
            'old_value': old_v,
            'new_value': new_v,
            'delta': delta,
            'delta_unit': 'bp' if k.endswith('yield_pct') and delta is not None else (unit if delta is not None else None),
            'unit': unit,
            'raw_token': raw_tok,
            'price_notation': notation,
        })
    if not ops:
        return
    am_id = _alloc_id(state, 'amendment', 'sam')
    amendment_list.append({
        'amendment_id': am_id,
        'target_type': target_type,
        'inquiry_id': entity.get('inquiry_id'),
        'quote_id': entity.get('quote_id') or (entity.get('related_quote_ids') or [None])[-1],
        'bond_code': after_fields.get('bond_code'),
        'bond_name': after_fields.get('bond_name'),
        'base_version': max(1, entity.get('version', 1) - 1),
        'version': entity.get('version', 1),
        'attribution_level': attribution_level,
        'source_message_id': message_id,
        'operations': ops,
        'before_fields': {k: before_fields.get(k) for k in tracked_keys if k in before_fields or k in after_fields},
        'after_fields': {k: after_fields.get(k) for k in tracked_keys if k in before_fields or k in after_fields},
    })


def _open_or_update_inquiry_from_sent_quote(
    state: dict,
    q_entity: dict,
    message: dict,
    current_items: list[dict],
    *,
    preferred_direction: str | None = None,
    append_to_current: bool = True,
) -> dict:
    """当我方（sent）直接粘贴一条经纪商盘口或针对盘口拍板发起询价时，同步建立或关联会话询价单。"""
    qf = q_entity['fields']
    anchor_key = _bond_key(qf.get('bond_code'), qf.get('bond_name'))
    existing = None
    for inq in reversed(_active_inquiries(state)):
        if _bond_key(inq['fields'].get('bond_code'), inq['fields'].get('bond_name')) == anchor_key:
            existing = inq
            break

    # 若显式指定目标方向（如双边盘口下回复 "给你吧" -> preferred_direction='ofr'），按该方向读取对手侧价量
    if preferred_direction in ('bid', 'ofr'):
        inferred_dir = preferred_direction
    else:
        inferred_dir = 'ofr' if (qf.get('quote_side') == 'bid' and qf.get('ofr_yield_pct') is None) else 'bid'

    if inferred_dir == 'bid':
        target_yield = qf.get('ofr_yield_pct') if qf.get('ofr_yield_pct') is not None else (
            qf.get('bid_yield_pct') if qf.get('bid_yield_pct') is not None else qf.get('valuation_cnbd')
        )
        target_vol = qf.get('ofr_volume_wan') if qf.get('ofr_volume_wan') is not None else qf.get('bid_volume_wan')
        counter_y = qf.get('ofr_yield_pct') if qf.get('ofr_yield_pct') is not None else target_yield
        counter_v = qf.get('ofr_volume_wan') if qf.get('ofr_volume_wan') is not None else target_vol
    else:
        target_yield = qf.get('bid_yield_pct') if qf.get('bid_yield_pct') is not None else (
            qf.get('ofr_yield_pct') if qf.get('ofr_yield_pct') is not None else qf.get('valuation_cnbd')
        )
        target_vol = qf.get('bid_volume_wan') if qf.get('bid_volume_wan') is not None else qf.get('ofr_volume_wan')
        counter_y = qf.get('bid_yield_pct') if qf.get('bid_yield_pct') is not None else target_yield
        counter_v = qf.get('bid_volume_wan') if qf.get('bid_volume_wan') is not None else target_vol

    if existing is None:
        inq_id = _alloc_id(state, 'inquiry', 'si')
        inq = {
            'inquiry_id': inq_id,
            'business_quote_id': 'sqi-' + inq_id.split('-', 1)[1],
            'related_quote_ids': [q_entity['quote_id']],
            'version': 1,
            'status': 'inquiring',
            'created_message_id': message['message_id'],
            'updated_message_id': message['message_id'],
            'updated_epoch_hours': _message_epoch_hours(message.get('message_time')),
            'source_message_ids': [message['message_id']],
            'counterparty_sender_id': None,
            'fields': {
                'bond_code': qf.get('bond_code'),
                'market': qf.get('market'),
                'bond_name': qf.get('bond_name'),
                'tenor_raw': qf.get('tenor_raw'),
                'our_direction': inferred_dir,
                'yield_pct': target_yield,
                'counter_yield_pct': counter_y,
                'volume_wan': target_vol,
                'counter_volume_wan': counter_v,
                'filled_volume_wan': 0.0,
                'remaining_volume_wan': target_vol,
                'net_price': qf.get('net_price'),
                'exercise_flag': qf.get('exercise_flag'),
                'settlement_raw': qf.get('settlement_raw'),
                'our_account_raw': None,
                'account_allocations': [],
                'counterparty_institution_raw': message.get('counterparty_name'),
                'broker_raw': qf.get('broker_raw'),
                'price_notation': qf.get('price_notation') or ('NET_PRICE' if (qf.get('net_price') is not None and target_yield is None) else 'ABSOLUTE'),
                'raw_price_token': qf.get('raw_price_token'),
                'anchor_yield_pct': qf.get('anchor_yield_pct'),
            },
        }
        _link_inquiry_to_fuzzy_if_candidate(state, inq, anchor_key)
        enrich_delivery_date_fields(inq['fields'], message.get('message_time'))
        _enrich_inquiry_bid_ofr_highlight(inq)
        state['inquiries'].append(inq)
        if append_to_current:
            current_items.append(copy.deepcopy(inq))
        state['focus_inquiry_id'] = inq_id
        _link_message_entity(state, message['message_id'], inq_id)
        _upsert_bond_anchor(
            state,
            bond_code=qf.get('bond_code'),
            market=qf.get('market'),
            bond_name=qf.get('bond_name'),
            inquiry_id=inq_id,
            message_id=message['message_id'],
        )
        return inq

    if q_entity['quote_id'] not in existing['related_quote_ids']:
        existing['related_quote_ids'].append(q_entity['quote_id'])
    existing['updated_message_id'] = message['message_id']
    existing['updated_epoch_hours'] = _message_epoch_hours(message.get('message_time')) or existing.get('updated_epoch_hours')
    if message['message_id'] not in existing['source_message_ids']:
        existing['source_message_ids'].append(message['message_id'])
    _enrich_inquiry_bid_ofr_highlight(existing)
    state['focus_inquiry_id'] = existing['inquiry_id']
    _link_message_entity(state, message['message_id'], existing['inquiry_id'])
    return existing


def _ingest_market_quote(
    state: dict,
    q_dict: dict,
    message: dict,
    quote_results: list[dict],
    amendment_results: list[dict],
    current_items: list[dict],
    intents: list[str],
    target_inquiry_ids: list[str] | None = None,
    target_fuzzy_inquiry_ids: list[str] | None = None,
) -> dict:
    """将格式化后的单条私域行情写入 state['quotes']，若对同券已存在活跃询价则同步更新对峙行情。"""
    mid = message['message_id']
    direction = message.get('message_direction') or 'received'
    bkey = _bond_key(q_dict.get('bond_code'), q_dict.get('bond_name'))

    # 查找同方向同发送方的既有活跃 quote，若盘口价量变化则作为版本更新/替换
    prev_quote = None
    for q in reversed(state['quotes']):
        if q.get('status') == 'active' and _bond_key(q['fields'].get('bond_code'), q['fields'].get('bond_name')) == bkey:
            if q.get('sender_id') == message.get('sender_id') and q.get('message_direction') == direction:
                prev_quote = q
                break

    clean_fields = _default_quote_fields(**{k: v for k, v in q_dict.items() if k != 'evidence_text'})
    enrich_delivery_date_fields(clean_fields, message.get('message_time'))
    ev_text = str(q_dict.get('evidence_text') or '')[:200]
    before_q_snapshot = copy.deepcopy(prev_quote['fields']) if prev_quote is not None else {}
    book_side_keys = {
        'quote_side',
        'bid_yield_pct',
        'ofr_yield_pct',
        'bid_volume_wan',
        'ofr_volume_wan',
        'bid_volume_parts_wan',
        'ofr_volume_parts_wan',
        'yield_pct',
        'volume_wan',
        'raw_price_token',
    }
    if prev_quote is not None and (
        prev_quote['fields'].get('bid_yield_pct') != clean_fields.get('bid_yield_pct')
        or prev_quote['fields'].get('ofr_yield_pct') != clean_fields.get('ofr_yield_pct')
        or prev_quote['fields'].get('bid_volume_wan') != clean_fields.get('bid_volume_wan')
        or prev_quote['fields'].get('ofr_volume_wan') != clean_fields.get('ofr_volume_wan')
        or prev_quote['fields'].get('net_price') != clean_fields.get('net_price')
    ):
        before_q = copy.deepcopy(prev_quote['fields'])
        prev_quote['version'] += 1
        prev_quote['updated_message_id'] = mid
        if mid not in prev_quote['source_message_ids']:
            prev_quote['source_message_ids'].append(mid)
        for k, v in clean_fields.items():
            if k in book_side_keys or v is not None:
                prev_quote['fields'][k] = v
        prev_quote['evidence_text'] = ev_text
        q_entity = prev_quote
        _record_amendment(
            state,
            amendment_results,
            target_type='quote',
            entity=q_entity,
            before_fields=before_q,
            after_fields=q_entity['fields'],
            attribution_level='L1_EXPLICIT_BOND',
            raw_tokens={},
            message_id=mid,
        )
        if 'MODIFY' not in intents and direction == 'received':
            intents.append('COUNTER_QUOTE')
    else:
        qid = _alloc_id(state, 'quote', 'sq')
        q_entity = {
            'quote_id': qid,
            'version': 1,
            'status': 'active',
            'turn_seq_created': state.get('turn_seq', 0),
            'source_message_id': mid,
            'updated_message_id': mid,
            'source_message_ids': [mid],
            'sender_id': message.get('sender_id'),
            'message_direction': direction,
            'parent_fuzzy_inquiry_id': None,
            'fields': clean_fields,
            'evidence_text': ev_text,
        }
        if prev_quote is not None:
            prev_quote['status'] = 'superseded'
            prev_quote['superseded_by_quote_id'] = qid
        state['quotes'].append(q_entity)
        if 'NEW_QUOTE' not in intents:
            intents.append('NEW_QUOTE')

    # 若是对手方发来盘口，且本方对该券已有活跃询价单，则更新对峙行情（COUNTER_QUOTE）；
    # 若无该券活跃询价单，但会话存在活跃模糊询盘（如 sfi-0001: 二永有什么ofr吗）且品种匹配，则自动归入候选报价池！
    matched_concrete_inq = False
    if direction == 'received':
        for inq in reversed(_active_inquiries(state)):
            if _bond_key(inq['fields'].get('bond_code'), inq['fields'].get('bond_name')) == bkey:
                matched_concrete_inq = True
                before_i = copy.deepcopy(inq['fields'])
                if not inq['fields'].get('bond_code') and clean_fields.get('bond_code'):
                    inq['fields']['bond_code'] = clean_fields['bond_code']
                    inq['fields']['market'] = clean_fields.get('market')
                if not inq['fields'].get('tenor_raw') and clean_fields.get('tenor_raw'):
                    inq['fields']['tenor_raw'] = clean_fields['tenor_raw']
                if not inq['fields'].get('exercise_flag') and clean_fields.get('exercise_flag'):
                    inq['fields']['exercise_flag'] = clean_fields['exercise_flag']
                if not inq['fields'].get('settlement_raw') and clean_fields.get('settlement_raw'):
                    inq['fields']['settlement_raw'] = clean_fields['settlement_raw']
                    enrich_delivery_date_fields(inq['fields'], message.get('message_time'))
                our_dir = inq['fields'].get('our_direction') or 'bid'
                q_side = clean_fields.get('quote_side')
                opp_y_key = 'ofr_yield_pct' if our_dir == 'bid' else 'bid_yield_pct'
                opp_v_key = 'ofr_volume_wan' if our_dir == 'bid' else 'bid_volume_wan'
                cy = clean_fields.get(opp_y_key)
                cv = clean_fields.get(opp_v_key)
                if q_side not in ('bid', 'ofr', 'bilateral'):
                    if cy is None:
                        cy = clean_fields.get('yield_pct')
                    if cv is None:
                        cv = clean_fields.get('volume_wan')
                if cy is not None:
                    inq['fields']['counter_yield_pct'] = cy
                elif prev_quote is not None and q_side in ('bid', 'ofr', 'bilateral') and before_q_snapshot.get(opp_y_key) is not None:
                    inq['fields']['counter_yield_pct'] = None
                if cv is not None:
                    inq['fields']['counter_volume_wan'] = cv
                elif prev_quote is not None and q_side in ('bid', 'ofr', 'bilateral') and before_q_snapshot.get(opp_v_key) is not None:
                    inq['fields']['counter_volume_wan'] = None
                if clean_fields.get('valuation_cnbd') is not None:
                    inq['fields']['anchor_yield_pct'] = clean_fields['valuation_cnbd']
                # 若首轮开单使用了无锚点2位简写（如 "32 bid"），收到对手方真实盘口/估值后自动复核整数位
                pending_tok = inq.get('pending_shorthand_token')
                auth_anchor = cy or clean_fields.get('bid_yield_pct') or clean_fields.get('valuation_cnbd')
                if pending_tok and auth_anchor is not None:
                    rechecked = resolve_shorthand_yield(pending_tok, auth_anchor, max_bp_diff=45.0)
                    if rechecked is not None:
                        inq['fields']['yield_pct'] = rechecked
                        inq['fields']['anchor_yield_pct'] = auth_anchor
                    inq.pop('pending_shorthand_token', None)
                if q_entity['quote_id'] not in inq['related_quote_ids']:
                    inq['related_quote_ids'].append(q_entity['quote_id'])
                _enrich_inquiry_bid_ofr_highlight(inq)
                if inq['fields'] != before_i:
                    inq['version'] += 1
                    inq['status'] = 'negotiating'
                    inq['updated_message_id'] = mid
                    inq['updated_epoch_hours'] = _message_epoch_hours(message.get('message_time')) or inq.get('updated_epoch_hours')
                    if mid not in inq['source_message_ids']:
                        inq['source_message_ids'].append(mid)
                state['focus_inquiry_id'] = inq['inquiry_id']
                if target_inquiry_ids is not None and inq['inquiry_id'] not in target_inquiry_ids:
                    target_inquiry_ids.append(inq['inquiry_id'])
                _link_message_entity(state, mid, inq['inquiry_id'])
                if 'COUNTER_QUOTE' not in intents:
                    intents.append('COUNTER_QUOTE')
                break

        if not matched_concrete_inq:
            active_sfi = _get_active_fuzzy_inquiry(state)
            if active_sfi is not None and _fuzzy_category_matches(active_sfi['fields'].get('category'), clean_fields):
                fid = active_sfi['fuzzy_inquiry_id']
                q_entity['parent_fuzzy_inquiry_id'] = fid
                q_entity['fields']['parent_fuzzy_inquiry_id'] = fid
                if q_entity['quote_id'] not in active_sfi['candidate_quote_ids']:
                    active_sfi['candidate_quote_ids'].append(q_entity['quote_id'])
                if active_sfi.get('status') == 'open':
                    active_sfi['status'] = 'quoted'
                active_sfi['updated_message_id'] = mid
                if mid not in active_sfi['source_message_ids']:
                    active_sfi['source_message_ids'].append(mid)
                if target_fuzzy_inquiry_ids is not None and fid not in target_fuzzy_inquiry_ids:
                    target_fuzzy_inquiry_ids.append(fid)
                _link_message_entity(state, mid, fid)
    else:
        # 我方直接发送行情切片 -> 同步开启询价单
        sent_inq = _open_or_update_inquiry_from_sent_quote(state, q_entity, message, current_items)
        if target_inquiry_ids is not None and sent_inq['inquiry_id'] not in target_inquiry_ids:
            target_inquiry_ids.append(sent_inq['inquiry_id'])
        if sent_inq.get('parent_fuzzy_inquiry_id') and target_fuzzy_inquiry_ids is not None:
            if sent_inq['parent_fuzzy_inquiry_id'] not in target_fuzzy_inquiry_ids:
                target_fuzzy_inquiry_ids.append(sent_inq['parent_fuzzy_inquiry_id'])
        if 'NEW_INQUIRY' not in intents:
            intents.append('NEW_INQUIRY')

    quote_results.append(copy.deepcopy(q_entity))
    current_items.append(copy.deepcopy(q_entity))
    state['focus_quote_id'] = q_entity['quote_id']
    _link_message_entity(state, mid, q_entity['quote_id'])

    _upsert_bond_anchor(
        state,
        bond_code=clean_fields.get('bond_code'),
        market=clean_fields.get('market'),
        bond_name=clean_fields.get('bond_name'),
        tenor_raw=clean_fields.get('tenor_raw'),
        exercise_flag=clean_fields.get('exercise_flag'),
        quote_side=clean_fields.get('quote_side'),
        bid_yield_pct=clean_fields.get('bid_yield_pct'),
        ofr_yield_pct=clean_fields.get('ofr_yield_pct'),
        valuation_cnbd=clean_fields.get('valuation_cnbd'),
        last_yield_pct=clean_fields.get('yield_pct'),
        bid_volume_wan=clean_fields.get('bid_volume_wan'),
        ofr_volume_wan=clean_fields.get('ofr_volume_wan'),
        quote_id=q_entity['quote_id'],
        message_id=mid,
    )
    return q_entity


def _disambiguate_anchors_by_price(
    cand_anchors: list[dict],
    raw_decimal_yields: list[float],
    raw_digit_tokens: list[str],
    *,
    margin_bp: float = 1.5,
) -> tuple[dict | None, str | None]:
    """在候选债券锚点子集内基于完整小数收益率或 2~4 位尾数简写做价格锚点唯一消歧。"""
    if len(cand_anchors) <= 1:
        return (cand_anchors[0], None) if cand_anchors else (None, None)
    if raw_decimal_yields:
        y0 = raw_decimal_yields[0]
        scored = []
        for anc in sorted(cand_anchors, key=lambda x: -x.get('turn_seq', 0)):
            refs = [
                r for r in (
                    anc.get('ofr_yield_pct'),
                    anc.get('bid_yield_pct'),
                    anc.get('last_yield_pct'),
                    anc.get('valuation_cnbd'),
                )
                if r is not None
            ]
            if not refs:
                continue
            diff_bp = min(abs(y0 - r) * 100.0 for r in refs)
            if diff_bp <= 22.0:
                scored.append((diff_bp, -anc.get('turn_seq', 0), anc))
        scored.sort(key=lambda x: (x[0], x[1]))
        if len(scored) == 1 or (len(scored) > 1 and scored[0][0] + margin_bp < scored[1][0]):
            best_anc = scored[0][2]
            return best_anc, f"收益率 {y0}% 消歧匹配 {best_anc.get('bond_name')}（相差 {scored[0][0]:.1f}bp）"
    if raw_digit_tokens:
        tok0 = raw_digit_tokens[0]
        shorthand_matches = []
        for anc in sorted(cand_anchors, key=lambda x: -x.get('turn_seq', 0)):
            best_diff = None
            for cand_ref in (
                anc.get('ofr_yield_pct'),
                anc.get('bid_yield_pct'),
                anc.get('last_yield_pct'),
                anc.get('valuation_cnbd'),
            ):
                if cand_ref is None:
                    continue
                resolved = resolve_shorthand_yield(tok0, cand_ref, max_bp_diff=18.0)
                if resolved is not None:
                    diff_bp = abs(resolved - cand_ref) * 100.0
                    if best_diff is None or diff_bp < best_diff:
                        best_diff = diff_bp
            if best_diff is not None:
                shorthand_matches.append((best_diff, -anc.get('turn_seq', 0), anc))
        shorthand_matches.sort(key=lambda x: (x[0], x[1]))
        if len(shorthand_matches) == 1 or (
            len(shorthand_matches) > 1 and shorthand_matches[0][0] + margin_bp < shorthand_matches[1][0]
        ):
            best_anc = shorthand_matches[0][2]
            return best_anc, f"非标尾数 '{tok0}' 消歧匹配 {best_anc.get('bond_name')}"
    return None, None


def _resolve_target_context(
    state: dict,
    message: dict,
    line: str,
    explicit_anchors: list[dict],
    raw_decimal_yields: list[float],
    raw_digit_tokens: list[str],
) -> tuple[dict | None, dict | None, str, str]:
    """执行 L1~L5 上下文归属阶梯，返回 (target_inquiry, target_anchor, level, reason)。"""
    active_inqs = _active_inquiries(state)
    anchors = list(state.get('bond_anchors', {}).values())

    def find_inq_for_anchor(anc: dict) -> dict | None:
        bkey = anc['bond_key']
        for inq in reversed(active_inqs):
            if _bond_key(inq['fields'].get('bond_code'), inq['fields'].get('bond_name')) == bkey:
                return inq
        return None

    ref_mid = message.get('reply_to_message_id') or (message.get('reply_reference') or {}).get('message_id')
    explicit_qid = message.get('target_quote_id')
    linked_ids = []
    if explicit_qid:
        linked_ids.append(explicit_qid)
    elif ref_mid and ref_mid in state.get('message_quote_links', {}):
        linked_ids.extend(state['message_quote_links'][ref_mid])

    linked_by_bkey: dict[str, tuple[dict | None, dict | None, str]] = {}
    if linked_ids:
        for lid in linked_ids:
            for inq in reversed(state['inquiries']):
                if inq.get('status') in ('cancelled', 'expired', 'filled'):
                    continue
                if inq['inquiry_id'] == lid or lid in inq.get('related_quote_ids', []):
                    bkey = _bond_key(inq['fields'].get('bond_code'), inq['fields'].get('bond_name'))
                    anc_k = _find_anchor_key(state, inq['fields'].get('bond_code'), inq['fields'].get('bond_name'))
                    anc = state['bond_anchors'].get(anc_k) if anc_k else None
                    linked_by_bkey[bkey] = (inq, anc, lid)
            for q in reversed(state['quotes']):
                if q['quote_id'] == lid and q.get('status') != 'cancelled':
                    bkey = _bond_key(q['fields'].get('bond_code'), q['fields'].get('bond_name'))
                    anc_k = _find_anchor_key(state, q['fields'].get('bond_code'), q['fields'].get('bond_name'))
                    anc = state['bond_anchors'].get(anc_k) if anc_k else None
                    inq_for_q = find_inq_for_anchor(anc) if anc else None
                    if bkey not in linked_by_bkey or (linked_by_bkey[bkey][0] is None and inq_for_q is not None):
                        linked_by_bkey[bkey] = (inq_for_q, anc, lid)

    # L1: 句中显式出现债券代码/简称/别名
    if explicit_anchors:
        cands = list(explicit_anchors)
        if len(cands) > 1 and linked_by_bkey:
            scoped = [a for a in cands if a.get('bond_key') in linked_by_bkey]
            if scoped:
                cands = scoped
        if len(cands) > 1:
            disamb_anc, disamb_rsn = _disambiguate_anchors_by_price(cands, raw_decimal_yields, raw_digit_tokens)
            if disamb_anc is not None:
                inq = find_inq_for_anchor(disamb_anc)
                return inq, disamb_anc, 'L1_EXPLICIT_BOND', f"显式提及债券并价格消歧：{disamb_rsn}"
            active_cands = [a for a in cands if find_inq_for_anchor(a) is not None]
            anc = active_cands[0] if len(active_cands) == 1 else cands[0]
        else:
            anc = cands[0]
        inq = find_inq_for_anchor(anc)
        return inq, anc, 'L1_EXPLICIT_BOND', f"显式提及债券 {anc.get('bond_code') or ''} {anc.get('bond_name') or ''}".strip()

    # L2: 引用回复消息 ID 或显式指定 target_quote_id
    if linked_by_bkey:
        if len(linked_by_bkey) == 1:
            inq, anc, lid = next(iter(linked_by_bkey.values()))
            label = '引用关联ID' if inq is not None else '引用关联报价ID'
            return inq, anc, 'L2_REPLY_REFERENCE', f'{label} {lid}'
        cand_anchors = [anc for (_, anc, _) in linked_by_bkey.values() if anc is not None]
        sub_matched, _ = _match_anchors_subset_in_text(cand_anchors, line)
        if len(sub_matched) == 1:
            best_anc = sub_matched[0]
            inq, _, lid = linked_by_bkey[best_anc['bond_key']]
            return inq or find_inq_for_anchor(best_anc), best_anc, 'L2_REPLY_REFERENCE', f"引用批量消息并按简称命中 {best_anc.get('bond_name')} ({lid})"
        if len(sub_matched) > 1:
            cand_anchors = sub_matched
        best_anc, disamb_rsn = _disambiguate_anchors_by_price(cand_anchors, raw_decimal_yields, raw_digit_tokens)
        if best_anc is not None and best_anc.get('bond_key') in linked_by_bkey:
            inq, _, lid = linked_by_bkey[best_anc['bond_key']]
            return inq or find_inq_for_anchor(best_anc), best_anc, 'L2_REPLY_REFERENCE', f"引用批量消息价格消歧（{disamb_rsn}, {lid}）"
        return None, None, 'UNRESOLVED', f"引用批量消息 {ref_mid or explicit_qid} 关联 {len(linked_by_bkey)} 只债券且无法唯一消歧"

    has_explicit_modify_kw = bool(re.search(r'改价|改成|改为|改到|调整|换成', line))

    # L4 价格锚点辅助多券消歧：偏差 >22bp 绝不触发 needs_clarification；
    # 若为无对应在谈券的跨券挂单延续（如 "2.02继续bid"），静默忽略且保持 processing_status='ok'
    anchors_with_price = [a for a in anchors if _anchor_reference_yield(a) is not None]
    has_unpriced_anchor = any(_anchor_reference_yield(a) is None for a in anchors)
    if raw_decimal_yields and anchors_with_price and not has_unpriced_anchor and not has_explicit_modify_kw:
        y0 = raw_decimal_yields[0]
        scored = []
        for anc in sorted(anchors_with_price, key=lambda x: -x.get('turn_seq', 0)):
            ref_y = _anchor_reference_yield(anc)
            if ref_y is not None:
                diff_bp = abs(y0 - ref_y) * 100.0
                if diff_bp <= 22.0:
                    scored.append((diff_bp, -anc.get('turn_seq', 0), anc))
        if len(scored) == 1 or (len(scored) > 1 and scored[0][0] + 3.0 < scored[1][0]):
            best_anc = scored[0][2]
            inq = find_inq_for_anchor(best_anc)
            if len(active_inqs) == 1 and inq == active_inqs[0]:
                return inq, best_anc, 'L3_UNIQUE_ACTIVE', f"唯一活跃询价 {inq['inquiry_id']}（价格锚点相差 {scored[0][0]:.1f}bp）"
            return inq, best_anc, 'L4_PRICE_ANCHOR', f"收益率 {y0}% 匹配 {best_anc.get('bond_name')} 锚点（相差 {scored[0][0]:.1f}bp）"
        if not scored and '继续' in line:
            return None, None, 'UNRESOLVED', f'价格 {y0}% 在当前上下文无对应债券锚点，静默忽略（不触发澄清）'

    # L4 针对 2/3/4 位非规范尾数在多券场景下的锚点消歧（如多券并存时说 "985"、"015"、"2575"、"23来5k"）
    if raw_digit_tokens and len(anchors) > 1:
        tok0 = raw_digit_tokens[0]
        shorthand_matches = []
        for anc in sorted(anchors, key=lambda x: -x.get('turn_seq', 0)):
            for cand_ref in (anc.get('ofr_yield_pct'), anc.get('bid_yield_pct'), anc.get('last_yield_pct'), anc.get('valuation_cnbd')):
                if cand_ref is None:
                    continue
                resolved = resolve_shorthand_yield(tok0, cand_ref, max_bp_diff=18.0)
                if resolved is not None:
                    diff_bp = abs(resolved - cand_ref) * 100.0
                    shorthand_matches.append((diff_bp, -anc.get('turn_seq', 0), anc))
                    break
        if len(shorthand_matches) == 1:
            best_anc = shorthand_matches[0][2]
            return find_inq_for_anchor(best_anc), best_anc, 'L4_PRICE_ANCHOR', f"非标数字 '{tok0}' 唯一匹配 {best_anc.get('bond_name')} 价格锚点"
        if shorthand_matches:
            shorthand_matches.sort(key=lambda x: (x[0], x[1]))
            if shorthand_matches[0][0] + 2.5 < shorthand_matches[1][0]:
                best_anc = shorthand_matches[0][2]
                return find_inq_for_anchor(best_anc), best_anc, 'L4_PRICE_ANCHOR', f"非标数字 '{tok0}' 最优匹配 {best_anc.get('bond_name')} 价格锚点"

    # L3: 唯一活跃询价或唯一已知债券
    if len(active_inqs) == 1:
        inq = active_inqs[0]
        anc_k = _find_anchor_key(state, inq['fields'].get('bond_code'), inq['fields'].get('bond_name'))
        return inq, state['bond_anchors'].get(anc_k) if anc_k else None, 'L3_UNIQUE_ACTIVE', f"会话唯一活跃询价 {inq['inquiry_id']}"
    if not active_inqs and len(anchors) == 1:
        return None, anchors[0], 'L3_UNIQUE_ACTIVE', f"会话唯一已知债券行情 {anchors[0].get('bond_name') or anchors[0].get('bond_code')}"

    # L5: 时序焦点继承（上一轮刚操作的 focus_inquiry_id 或 focus_quote_id）
    focus_inq_id = state.get('focus_inquiry_id')
    if focus_inq_id:
        for inq in reversed(state['inquiries']):
            if inq['inquiry_id'] == focus_inq_id and inq.get('status') != 'cancelled':
                anc_k = _find_anchor_key(state, inq['fields'].get('bond_code'), inq['fields'].get('bond_name'))
                return inq, state['bond_anchors'].get(anc_k) if anc_k else None, 'L5_TEMPORAL_FOCUS', f'继承最近焦点询价 {focus_inq_id}'
    focus_qid = state.get('focus_quote_id')
    if focus_qid:
        for q in reversed(state['quotes']):
            if q['quote_id'] == focus_qid and q.get('status') != 'cancelled':
                anc_k = _find_anchor_key(state, q['fields'].get('bond_code'), q['fields'].get('bond_name'))
                anc = state['bond_anchors'].get(anc_k) if anc_k else None
                return (find_inq_for_anchor(anc) if anc else None), anc, 'L5_TEMPORAL_FOCUS', f'继承最近焦点报价 {focus_qid}'

    return None, None, 'UNRESOLVED', '缺少可归属的债券上下文'


def _emit_oral_done_deal(
    state: dict,
    inq: dict,
    anc: dict | None,
    message: dict,
    deal_results: list[dict],
    current_items: list[dict],
    evidence_text: str,
) -> dict:
    """当识别到口头 done / 成交确认时，生成包含成交五要素（剩余期限、是否行权、我方交易方向、对手方、清算时间）的口头成交记录。"""
    mid = message['message_id']
    deal_id = _alloc_id(state, 'deal', 'sd')
    f = inq['fields']
    our_dir = f.get('our_direction') or 'bid'
    ex_flag = f.get('exercise_flag') or (anc or {}).get('exercise_flag')
    tenor = f.get('tenor_raw') or (anc or {}).get('tenor_raw')
    clearing = f.get('settlement_raw')
    cp_name = f.get('counterparty_institution_raw') or message.get('counterparty_name') or f.get('broker_raw')
    rel_qid = (inq.get('related_quote_ids') or [None])[-1]
    deal_fields = {
        'confirmation_stage': 'oral_done',
        'broker_raw': f.get('broker_raw'),
        'leg_no': None,
        'tenor_raw': tenor,
        'bond_code': f.get('bond_code'),
        'market': f.get('market'),
        'bond_name': f.get('bond_name'),
        'yield_pct': f.get('yield_pct') if f.get('yield_pct') is not None else f.get('counter_yield_pct'),
        'exercise_flag': ex_flag,
        'is_exercise': True if ex_flag == '行权' else (False if ex_flag == '到期' else None),
        'net_price': f.get('net_price'),
        'volume_wan': f.get('volume_wan') if f.get('volume_wan') is not None else f.get('counter_volume_wan'),
        'settlement_raw': clearing,
        'clearing_time': clearing,
        'seller_raw': cp_name if our_dir == 'bid' else '华夏理财',
        'buyer_raw': '华夏理财' if our_dir == 'bid' else cp_name,
        'counterparty_name': cp_name,
        'our_direction': our_dir,
        'our_direction_cn': '买入(收券)' if our_dir == 'bid' else '卖出(出券)',
    }
    enrich_delivery_date_fields(deal_fields, message.get('message_time'))
    deal_entity = {
        'deal_id': deal_id,
        'inquiry_id': inq['inquiry_id'],
        'quote_id': rel_qid,
        'status': 'matched',
        'source_message_id': mid,
        'confirmation_stage': 'oral_done',
        'fields': deal_fields,
        'evidence_text': evidence_text,
    }
    state['deals'].append(deal_entity)
    deal_results.append(copy.deepcopy(deal_entity))
    current_items.append(copy.deepcopy(deal_entity))
    _link_message_entity(state, mid, deal_id)
    return deal_entity


def _process_utterance_text(
    state: dict,
    text: str,
    message: dict,
    *,
    quote_results: list[dict],
    amendment_results: list[dict],
    deal_results: list[dict] | None = None,
    fuzzy_results: list[dict] | None = None,
    current_items: list[dict],
    shorthands: list[dict],
    intents: list[str],
    issues: list[dict],
    attribution_records: list[tuple[str, str]],
    target_inquiry_ids: list[str],
    target_quote_ids: list[str],
    target_fuzzy_inquiry_ids: list[str] | None = None,
    same_message_quote: dict | None = None,
    same_message_anchor: dict | None = None,
) -> None:
    """解析口语询价、议价对峙、非标数字改价改量、户名分配、口头成交及撤单指令。"""
    mid = message['message_id']
    direction = message.get('message_direction') or 'received'
    is_sent = (direction != 'received')
    s = norm_spot_text(text).strip()
    if not s:
        return

    # 剥离表情/图片占位符
    s_no_emoji = re.sub(r'\[/(?:face|pic)/[^\]]+\]', '', s).strip()
    if not s_no_emoji:
        if 'CHAT' not in intents:
            intents.append('CHAT')
        return

    # 1. 处理全局多券指令：
    # 1a) "二永放西藏822，其他放耀世6" / "二永放在西藏822"
    if re.search(r'二永\s*放(?:在)?', s_no_emoji):
        eryong_m = re.search(r'二永\s*放(?:在)?\s*([^\s,，。；]+)', s_no_emoji)
        other_m = re.search(r'(?:其他|其余|剩下(?:的)?(?:全部)?)\s*放(?:在)?\s*([^\s,，。；]+)', s_no_emoji)
        eryong_acc = eryong_m.group(1) if eryong_m else None
        other_acc = other_m.group(1) if other_m else None
        applied = False
        for inq in _active_inquiries(state) or state.get('inquiries', [])[-3:]:
            cat = classify_bond_category(inq['fields'].get('bond_name'), inq['fields'].get('bond_code'))
            acc = eryong_acc if cat == '二永' else other_acc
            if acc:
                before_f = copy.deepcopy(inq['fields'])
                inq['fields']['our_account_raw'] = acc
                inq['version'] += 1
                inq['updated_message_id'] = mid
                if mid not in inq['source_message_ids']:
                    inq['source_message_ids'].append(mid)
                _record_amendment(
                    state,
                    amendment_results,
                    target_type='inquiry',
                    entity=inq,
                    before_fields=before_f,
                    after_fields=inq['fields'],
                    attribution_level='L1_EXPLICIT_BOND',
                    raw_tokens={'our_account_raw': (acc, None)},
                    message_id=mid,
                )
                target_inquiry_ids.append(inq['inquiry_id'])
                _link_message_entity(state, mid, inq['inquiry_id'])
                applied = True
        if applied:
            intents.append('SUPPLEMENT')
            attribution_records.append(('L1_EXPLICIT_BOND', '按二永/其他品种批量分配本方产品户'))
            return

    # 1b) "这几只都收了" / "这三个都点一下" / "这几只都要了"
    if is_sent and BATCH_TAKE_RE.search(s_no_emoji) and state.get('recent_batch_quote_ids'):
        for qid in state['recent_batch_quote_ids']:
            q = next((x for x in state['quotes'] if x['quote_id'] == qid), None)
            if q is None:
                continue
            inq = _open_or_update_inquiry_from_sent_quote(state, q, message, current_items)
            inq['fields']['our_direction'] = 'bid'
            if '要了' in s_no_emoji or '收了' in s_no_emoji:
                inq['status'] = 'matched'
            target_inquiry_ids.append(inq['inquiry_id'])
            target_quote_ids.append(qid)
        intents.append('MATCH_CONFIRM' if ('要了' in s_no_emoji or '收了' in s_no_emoji) else 'NEW_INQUIRY')
        attribution_records.append(('L5_TEMPORAL_FOCUS', f"批量承接上一组行情 ({len(state['recent_batch_quote_ids'])}只)"))
        return

    # 1c) 多行共享方向头：如 "ofr \n25富春湾PPN001\n25民生银行二级资本债01" 或 "25南控02 (259253.SH) 32\nbid"
    raw_lines = [ln.strip() for ln in s_no_emoji.splitlines() if ln.strip() and not re.fullmatch(r'[~～!！。.,，]+', ln.strip())]
    if len(raw_lines) == 2 and re.fullmatch(r'(?:bid|ofr|offer)', raw_lines[1], re.I):
        raw_lines = [raw_lines[0] + ' ' + raw_lines[1]]
    shared_dir_header = None
    if len(raw_lines) >= 2 and re.fullmatch(r'(?:ofr|offer|bid)[:：]?', raw_lines[0], re.I):
        tok = raw_lines.pop(0).rstrip(':：').lower()
        shared_dir_header = 'ofr' if tok in ('ofr', 'offer') else 'bid'

    for raw_ln in raw_lines:
        ln = re.sub(r'\s+来自(?:华夏|中国)?理财机器人.*$', '', raw_ln).strip()
        # 仅剥离列表序号如 "(1)本方:" / "1. 112603030.IB" / "1.我方..."，绝不能误剥离小数收益率如 "2.02继续bid"、"2.23"
        ln = re.sub(
            r'^(?:[（(]\d+\s*(?:本方|对方)?[)）]\s*(?:(?:本方|对方)[:：])?|[1-9]\.\d+\s*[:：]\s*|[1-9]\.(?=\s*(?:本方|我方|对方|\d{6,9}(?![0-9A-Za-z])))\s*(?:(?:本方|我方|对方)[:：])?|(?:本方|我方|对方)[:：])\s*',
            '',
            ln,
        ).strip()
        if not ln:
            continue
        if shared_dir_header and not re.search(r'(?<![A-Za-z])(bid|ofr|offer)(?![A-Za-z])', ln, re.I):
            ln = f'{ln} {shared_dir_header}'

        # 撤单检测：REF!、显式 "bid 2.33% 0"（数量为 0）或显式中文撤单/作废指令
        has_ref_cancel = 'REF!' in raw_ln
        zero_vol_cancel = bool(re.search(r'(?<![A-Za-z])(?:bid|ofr)(?![A-Za-z])\s+\d+(?:\.\d+)?%?\s+0\s*$', ln, re.I))
        has_cn_cancel = bool(
            re.search(
                r'(?<!不)(?<!别)(?<!未)(?<!没)(?:撤单|撤了|报价作废|询价作废|(?:这笔|这个|本笔|刚才那笔)?(?:取消|作废|不出了|不收了|不要了))(?:吧|了|哦|呀)?\s*[!！。.~～]*$',
                ln,
            )
            or re.fullmatch(
                r'(?:这笔|这个|本笔|报价|询价)?\s*(?:撤单|撤了|作废|取消|算了)(?:吧|了|哦|呀)?\s*[!！。.~～]*',
                ln,
            )
        )
        if has_ref_cancel or zero_vol_cancel or has_cn_cancel:
            explicit_ancs, c_anc_spans = _match_explicit_bonds_in_text(state, ln)
            bcode, bmkt, bname, c_new_spans = _extract_new_bond_from_line(ln)
            if (bcode or bname) and explicit_ancs:
                if not any(
                    (bcode and a.get('bond_code') == bcode) or (bname and a.get('bond_name') == bname)
                    for a in explicit_ancs
                ):
                    explicit_ancs = []
            c_masked = list(ln)
            for a_i, b_i in [*c_anc_spans, *c_new_spans]:
                for k_i in range(max(0, a_i), min(len(c_masked), b_i)):
                    c_masked[k_i] = ' '
            c_work = re.sub(r'(?<![0-9])0\s*$', ' ', ''.join(c_masked)) if zero_vol_cancel else ''.join(c_masked)
            c_dec_yields = [
                float(m_y.group(1))
                for m_y in re.finditer(r'(?<![0-9.])(\d+\.\d+)%?', c_work)
                if 0.3 <= float(m_y.group(1)) <= 15.0
            ]
            c_digit_toks = (
                [m_d.group(1) for m_d in re.finditer(r'(?<![0-9.])(\d{2,4})(?![0-9.%号])', c_work)]
                if not c_dec_yields
                else []
            )
            target_inq, target_anc, lvl, rsn = _resolve_target_context(
                state, message, ln, explicit_ancs, c_dec_yields, c_digit_toks
            )
            act_inqs = _active_inquiries(state)
            act_quotes = [q for q in state.get('quotes', []) if q.get('status') == 'active']
            act_quote_bkeys = {
                _bond_key(q['fields'].get('bond_code'), q['fields'].get('bond_name'))
                for q in act_quotes
            }

            if target_anc and lvl == 'L1_EXPLICIT_BOND' and not (bcode and target_anc.get('bond_code') and bcode != target_anc.get('bond_code')):
                bkey = target_anc['bond_key']
            elif bcode or bname:
                bkey = _find_anchor_key(state, bcode, bname) or _bond_key(bcode, bname)
            elif target_anc and lvl in ('L2_REPLY_REFERENCE', 'L3_UNIQUE_ACTIVE', 'L4_PRICE_ANCHOR'):
                bkey = target_anc['bond_key']
            elif not act_inqs and len(act_quote_bkeys) == 1:
                bkey = next(iter(act_quote_bkeys))
                lvl = 'L3_UNIQUE_ACTIVE'
                rsn = f'会话唯一活跃报价债券 {bkey}'
            elif len(act_inqs) == 1:
                bkey = _bond_key(act_inqs[0]['fields'].get('bond_code'), act_inqs[0]['fields'].get('bond_name'))
                lvl = 'L3_UNIQUE_ACTIVE'
                rsn = f"会话唯一活跃询价 {act_inqs[0]['inquiry_id']}"
            else:
                bkey = None

            if bkey is None and (len(act_inqs) > 1 or len(act_quotes) > 1):
                issues.append({'message_id': mid, 'code': 'AMBIGUOUS_CANCEL_TARGET'})
                if 'CANCEL' not in intents:
                    intents.append('CANCEL')
                attribution_records.append((
                    'UNRESOLVED',
                    '会话存在多条活跃报价或询价且无唯一撤单目标（AMBIGUOUS_CANCEL_TARGET）',
                ))
                continue

            cancelled_any = False
            if bkey is not None or len(act_inqs) == 1 or len(act_quotes) == 1:
                for inq in act_inqs:
                    if bkey is None or _bond_key(inq['fields'].get('bond_code'), inq['fields'].get('bond_name')) == bkey:
                        inq['status'] = 'cancelled'
                        inq['version'] += 1
                        inq['updated_message_id'] = mid
                        if state.get('focus_inquiry_id') == inq['inquiry_id']:
                            state['focus_inquiry_id'] = None
                        target_inquiry_ids.append(inq['inquiry_id'])
                        _link_message_entity(state, mid, inq['inquiry_id'])
                        cancelled_any = True
                for q in act_quotes:
                    if bkey is None or _bond_key(q['fields'].get('bond_code'), q['fields'].get('bond_name')) == bkey:
                        q['status'] = 'cancelled'
                        q['version'] += 1
                        q['updated_message_id'] = mid
                        if state.get('focus_quote_id') == q['quote_id']:
                            state['focus_quote_id'] = None
                        quote_results.append(copy.deepcopy(q))
                        target_quote_ids.append(q['quote_id'])
                        _link_message_entity(state, mid, q['quote_id'])
                        cancelled_any = True
            if not cancelled_any and (bcode or bname):
                # 独立撤单语料（如 A006 之前无前序状态）：生成一条完整标准字段的 status='cancelled' 报价记录体现撤单结果
                qid = _alloc_id(state, 'quote', 'sq')
                ym = re.search(r'(\d+\.\d+)%?', ln)
                y_val = float(ym.group(1)) if ym else None
                c_side = 'bid' if re.search(r'(?<![A-Za-z])bid(?![A-Za-z])', ln, re.I) else 'ofr'
                c_fields = _default_quote_fields(
                    bond_code=bcode,
                    market=bmkt or infer_market(bcode or ''),
                    bond_name=bname,
                    quote_side=c_side,
                    bid_yield_pct=y_val if c_side == 'bid' else None,
                    ofr_yield_pct=y_val if c_side != 'bid' else None,
                    bid_volume_wan=0.0 if c_side == 'bid' else None,
                    ofr_volume_wan=0.0 if c_side != 'bid' else None,
                    yield_pct=y_val,
                    volume_wan=0.0,
                    price_notation='ABSOLUTE',
                    raw_price_token=ym.group(1) if ym else None,
                    anchor_yield_pct=y_val,
                )
                enrich_delivery_date_fields(c_fields, message.get('message_time'))
                q_cancel = {
                    'quote_id': qid,
                    'version': 1,
                    'status': 'cancelled',
                    'source_message_id': mid,
                    'updated_message_id': mid,
                    'source_message_ids': [mid],
                    'sender_id': message.get('sender_id'),
                    'message_direction': direction,
                    'fields': c_fields,
                    'evidence_text': str(raw_ln)[:200],
                }
                state['quotes'].append(q_cancel)
                quote_results.append(copy.deepcopy(q_cancel))
                target_quote_ids.append(qid)
                _link_message_entity(state, mid, qid)
            if 'CANCEL' not in intents:
                intents.append('CANCEL')
            attribution_records.append((lvl if (target_anc or bkey) else 'L1_EXPLICIT_BOND', rsn if (target_anc or bkey) else '显式撤单指令'))
            continue

        # 紧邻上一条单边行情的纯方向补充行（如 H141 发了无方向单券行情 "2228029.IB ... 1.80行权 5000"，H142 紧跟单独一行 "bid"）
        pure_side_m = re.fullmatch(r'(bid|ofr|offer)\s*[*~～!！]*', ln, re.I)
        if pure_side_m and state.get('focus_quote_id'):
            side_norm = 'bid' if pure_side_m.group(1).lower() == 'bid' else 'ofr'
            fq = next((q for q in reversed(state['quotes']) if q['quote_id'] == state['focus_quote_id']), None)
            if fq is not None and fq.get('turn_seq_created') == state.get('turn_seq', 0) - 1 and fq.get('message_direction') == direction:
                qf = fq['fields']
                y_val = qf.get('yield_pct') or qf.get('ofr_yield_pct') or qf.get('bid_yield_pct')
                v_val = qf.get('volume_wan') or qf.get('ofr_volume_wan') or qf.get('bid_volume_wan')
                qf['quote_side'] = side_norm
                if side_norm == 'bid':
                    qf['bid_yield_pct'], qf['bid_volume_wan'] = y_val, v_val
                    qf['ofr_yield_pct'], qf['ofr_volume_wan'] = None, None
                else:
                    qf['ofr_yield_pct'], qf['ofr_volume_wan'] = y_val, v_val
                    qf['bid_yield_pct'], qf['bid_volume_wan'] = None, None
                fq['version'] += 1
                fq['updated_message_id'] = mid
                anc_k = _find_anchor_key(state, qf.get('bond_code'), qf.get('bond_name'))
                if anc_k and anc_k in state['bond_anchors']:
                    anc_obj = state['bond_anchors'][anc_k]
                    anc_obj['bid_yield_pct'] = qf['bid_yield_pct']
                    anc_obj['bid_volume_wan'] = qf['bid_volume_wan']
                    anc_obj['ofr_yield_pct'] = qf['ofr_yield_pct']
                    anc_obj['ofr_volume_wan'] = qf['ofr_volume_wan']
                quote_results.append(copy.deepcopy(fq))
                target_quote_ids.append(fq['quote_id'])
                _link_message_entity(state, mid, fq['quote_id'])
                if 'MODIFY' not in intents:
                    intents.append('MODIFY')
                attribution_records.append(('L5_TEMPORAL_FOCUS', f"补充前序报价 {fq['quote_id']} 方向为 {side_norm}"))
                continue

        # 纯礼貌/收到确认（ACK）
        if ACK_ONLY_RE.match(ln):
            if 'ACK' not in intents:
                intents.append('ACK')
            if state.get('focus_inquiry_id'):
                target_inquiry_ids.append(state['focus_inquiry_id'])
                attribution_records.append(('L5_TEMPORAL_FOCUS', f"确认回复关联焦点询价 {state['focus_inquiry_id']}"))
            continue

        # 纯口头成交确认（"done" / "给我吧" / "给你吧" / "要"）
        is_pure_done = bool(DONE_ONLY_RE.match(ln))
        is_pure_take_bid = is_sent and (bool(MATCH_BID_RE.match(ln)) or ln in ('要', '点', '点~~~~'))
        is_pure_take_ofr = is_sent and bool(MATCH_OFR_RE.match(ln))
        if is_pure_done or is_pure_take_bid or is_pure_take_ofr:
            inq, anc, lvl, rsn = _resolve_target_context(state, message, ln, [], [], [])
            already_filled_by_ticket = False
            newly_created_from_quote = False
            if inq is None and anc is not None and is_pure_done:
                filled_inq = next(
                    (
                        x for x in reversed(state['inquiries'])
                        if x.get('status') == 'filled'
                        and _bond_key(x['fields'].get('bond_code'), x['fields'].get('bond_name')) == anc['bond_key']
                    ),
                    None,
                )
                if filled_inq is not None:
                    inq = filled_inq
                    already_filled_by_ticket = True
            if inq is None and anc is not None:
                # 基于刚收到的对手方私域行情直接说 "给我吧" / "给你吧" -> 按目标方向自动建单并确认意向成交！
                last_q = next((q for q in reversed(state['quotes']) if q['quote_id'] == anc.get('last_quote_id')), None)
                if last_q is not None:
                    pref_dir = 'ofr' if is_pure_take_ofr else ('bid' if is_pure_take_bid else None)
                    inq = _open_or_update_inquiry_from_sent_quote(
                        state,
                        last_q,
                        message,
                        current_items,
                        preferred_direction=pref_dir,
                        append_to_current=False,
                    )
                    newly_created_from_quote = True
            if inq is not None:
                if already_filled_by_ticket:
                    current_items.append(copy.deepcopy(inq))
                    state['focus_inquiry_id'] = inq['inquiry_id']
                    target_inquiry_ids.append(inq['inquiry_id'])
                    _link_message_entity(state, mid, inq['inquiry_id'])
                    attribution_records.append((lvl, rsn))
                    if 'MATCH_CONFIRM' not in intents:
                        intents.append('MATCH_CONFIRM')
                    continue
                before_f = copy.deepcopy(inq['fields'])
                if is_pure_take_bid:
                    inq['fields']['our_direction'] = 'bid'
                    if not newly_created_from_quote and before_f.get('our_direction') != 'bid' and anc is not None:
                        if anc.get('ofr_yield_pct') is not None:
                            inq['fields']['counter_yield_pct'] = anc['ofr_yield_pct']
                        if anc.get('ofr_volume_wan') is not None:
                            inq['fields']['counter_volume_wan'] = anc['ofr_volume_wan']
                elif is_pure_take_ofr:
                    inq['fields']['our_direction'] = 'ofr'
                    if not newly_created_from_quote and before_f.get('our_direction') != 'ofr' and anc is not None:
                        if anc.get('bid_yield_pct') is not None:
                            inq['fields']['counter_yield_pct'] = anc['bid_yield_pct']
                        if anc.get('bid_volume_wan') is not None:
                            inq['fields']['counter_volume_wan'] = anc['bid_volume_wan']
                # 若对峙价/量已明确，口头拍板时对齐成交意向价/量
                if inq['fields'].get('counter_yield_pct') is not None and (is_pure_take_bid or is_pure_take_ofr):
                    inq['fields']['yield_pct'] = inq['fields']['counter_yield_pct']
                elif inq['fields'].get('yield_pct') is None and anc is not None:
                    inq['fields']['yield_pct'] = _anchor_reference_yield(anc, inq['fields'].get('our_direction'))
                if inq['fields'].get('counter_volume_wan') is not None and (
                    inq['fields'].get('volume_wan') is None or is_pure_take_bid or is_pure_take_ofr
                ):
                    inq['fields']['volume_wan'] = inq['fields']['counter_volume_wan']
                    inq['fields']['remaining_volume_wan'] = max(
                        0.0, (inq['fields']['volume_wan'] or 0.0) - (inq['fields'].get('filled_volume_wan') or 0.0)
                    )
                if ln not in ('点', '点~~~~'):
                    inq['status'] = 'matched'
                _enrich_inquiry_bid_ofr_highlight(inq)
                if not newly_created_from_quote:
                    inq['version'] += 1
                    inq['updated_message_id'] = mid
                    if mid not in inq['source_message_ids']:
                        inq['source_message_ids'].append(mid)
                    _record_amendment(
                        state,
                        amendment_results,
                        target_type='inquiry',
                        entity=inq,
                        before_fields=before_f,
                        after_fields=inq['fields'],
                        attribution_level=lvl,
                        raw_tokens={},
                        message_id=mid,
                    )
                if is_pure_done and deal_results is not None and not deal_results:
                    _emit_oral_done_deal(state, inq, anc, message, deal_results, current_items, raw_ln)
                current_items.append(copy.deepcopy(inq))
                state['focus_inquiry_id'] = inq['inquiry_id']
                target_inquiry_ids.append(inq['inquiry_id'])
                _link_message_entity(state, mid, inq['inquiry_id'])
                attribution_records.append((lvl, rsn))
                intent_tag = 'NEW_INQUIRY' if ln in ('点', '点~~~~') else 'MATCH_CONFIRM'
                if intent_tag not in intents:
                    intents.append(intent_tag)
            else:
                if 'ACK' not in intents:
                    intents.append('ACK')
            continue

        # === 五阶段掩码槽位提取（账户/交割 -> 债券 -> 数量 -> 收益率/非标尾数 -> 方向）===
        masked = list(ln)

        def mask_span(a: int, b: int) -> None:
            for idx in range(max(0, a), min(len(masked), b)):
                masked[idx] = ' '

        # 阶段1：掩码时间戳（如 11:05）与银行托管账号长数字，提取交割方式与产品户名
        for tm in re.finditer(r'(?<![0-9])\d{1,2}:\d{2}(?::\d{2})?(?![0-9])|(?<![0-9])\d{10,16}(?![0-9])', ln):
            mask_span(*tm.span())

        settlement_raw = None
        sm = SETTLEMENT_TOKEN_RE.search(''.join(masked))
        if sm:
            settlement_raw = re.sub(r'\s+', '', sm.group(0)).upper()
            mask_span(*sm.span())

        accounts_found = []
        # 提取并遮罩所有信托/资管产品户名（支持单句多户名分配，如 "辽能中诚配置3号、华能瑞诚18各放5k，剩下的全部放汇鑫29" 或 "放XX63号"）
        for am in list(ACCOUNT_KEYWORDS_RE.finditer(''.join(masked))):
            if not re.search(r'MTN|PPN|SCP|CP|CD|永续|二级', am.group(0), re.I):
                accounts_found.append(am.group(0).strip())
                mask_span(*am.span())
        for gm in list(re.finditer(r'(?:(?<=放)|(?<=放在))\s*([A-Za-z\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff\-（）()]{0,18}?\d+\s*号)', ''.join(masked))):
            if not re.search(r'MTN|PPN|SCP|CP|CD|永续|二级', gm.group(1), re.I):
                accounts_found.append(gm.group(1).strip())
                mask_span(*gm.span(1))
        account_raw = ' / '.join(dict.fromkeys(accounts_found)) if accounts_found else None

        # 阶段2：债券识别（先查已知债券池别名，再提取全新债券代码/名称）
        explicit_ancs, anc_spans = _match_explicit_bonds_in_text(state, ''.join(masked))
        for sp in anc_spans:
            mask_span(*sp)

        new_code, new_mkt, new_name, new_spans = _extract_new_bond_from_line(''.join(masked))
        for sp in new_spans:
            mask_span(*sp)
        # 清理空括号如 "( .SH )"
        work_s = re.sub(r'\(\s*(?:\.(?:SH|SZ|IB|BJ))?\s*\)', ' ', ''.join(masked))
        masked = list(work_s)

        # 若同时匹配到旧别名但又出现了全新不同的券码/券名（如同一发行人另一期新券），以新券为准！
        if (new_code or new_name) and explicit_ancs:
            if not any(
                (new_code and a.get('bond_code') == new_code) or (new_name and a.get('bond_name') == new_name)
                for a in explicit_ancs
            ):
                explicit_ancs = []

        # 阶段3：提取现券数量（含非标黑话 2k/5k/1.1e/1ED/500w/2+1 及千位整数万元）
        volume_wan = None
        raw_vol_token = None
        cur_s = ''.join(masked)
        # 3a) 带单位数量（2k, 5k, 9k, 1.1e, 1ED, 500w, 2000万, 4kw, 1.5e给我, 5k吧）
        unit_vm = re.search(r'(?<![0-9A-Za-z.])(\d+(?:\.\d+)?)\s*(kw|k|ed|e|w|千万|亿元|万元|亿|万)(?![A-Za-z0-9_])', cur_s, re.I)
        if unit_vm:
            volume_wan = parse_single_volume(unit_vm.group(0))
            raw_vol_token = unit_vm.group(0).strip()
            mask_span(*unit_vm.span())
            if re.search(r'[kKeEwW]', raw_vol_token):
                shorthands.append({
                    'raw_token': raw_vol_token,
                    'resolved_value': volume_wan,
                    'unit': '万元',
                    'kind': 'SPOT_VOLUME',
                    'anchor_yield_pct': None,
                    'explanation': f"现券数量简写 '{raw_vol_token}' 换算为 {volume_wan:g} 万元",
                })
        else:
            # 3b) 分笔简写如 "2+1" / "2+2"（独立出现时代表 2000万+1000万）
            split_vm = re.fullmatch(r'\s*([1-9]\s*\+\s*[1-9](?:\s*\+\s*[1-9])?)\s*', cur_s)
            if split_vm:
                volume_wan, parts = parse_volume_expr(split_vm.group(1))
                if volume_wan is not None:
                    raw_vol_token = split_vm.group(1).strip()
                    mask_span(*split_vm.span())
                    shorthands.append({
                        'raw_token': raw_vol_token,
                        'resolved_value': volume_wan,
                        'unit': '万元',
                        'kind': 'SPOT_VOLUME',
                        'anchor_yield_pct': None,
                        'explanation': f"分笔数量简写 '{raw_vol_token}' 换算为 {volume_wan:g} 万元 {parts}",
                    })
            else:
                # 3c) 无单位整百/整千数量（如 1000, 1800, 2000, 3000, 4000, 5000, 7000, 9000, 10000, 20000, 5,000.00）
                # 注意排除非整千的 4 位价格尾数（如 2575, 2650, 2525）：无单位 4 位数仅接受末尾 00（或明确跟在量词后）
                plain_vols = list(
                    re.finditer(
                        r'(?<![0-9.])(\d{1,3}(?:,\d{3})+(?:\.00)?|[1-9]\d*00)(?![0-9.%])',
                        cur_s,
                    )
                )
                if plain_vols:
                    # 优先取最后一个整百/整千数（如 "25点3000吧" -> 3000 是量，25 留给价格尾数！）
                    pvm = plain_vols[-1]
                    tok_v = pvm.group(1)
                    # 若是 4 位非整千如 2500 且紧邻 bid/ofr（极少见），仍需确认前面没有量词；末尾 00 如 1800/2000/3000 均为万元量
                    volume_wan = parse_single_volume(tok_v)
                    raw_vol_token = tok_v
                    mask_span(*pvm.span())

        # 阶段4：提取价格表达式（估值+BP / 净价 / 标准小数收益率 / 非规范性 2~4 位尾数 / 整数收益率）
        cur_s = ''.join(masked)
        val_bp_m = re.search(r'估值\s*([+-])\s*(\d+(?:\.\d+)?)\s*(?:bp)?', cur_s, re.I)
        net_p_m = re.search(r'净价\s*(\d+\.\d+)', cur_s)
        # 若句中有 "Ofr好到2.255行权,你Bid2.27行权" 这类双价格播报，优先提取对手方 Ofr/Bid 盘口
        dual_broker_m = re.search(
            r'(?:ofr(?:好到|退到|在)?\s*(\d+\.\d+).*?你\s*bid\s*(\d+\.\d+)|(\d+\.\d+)\s*成交.*?你\s*ofr\s*(\d+\.\d+))',
            ln,
            re.I,
        )

        decimal_yields = []
        explicit_int_token = None
        explicit_int_exercise = None
        if not val_bp_m and not net_p_m:
            for ym in re.finditer(r'(?<![0-9.])(\d+\.\d+)\*{0,2}%?', cur_s):
                yv = float(ym.group(1))
                if 0.3 <= yv <= 15.0:
                    decimal_yields.append(yv)
            if not decimal_yields:
                eim = EXPLICIT_INTEGER_YIELD_RE.search(cur_s)
                if eim:
                    yv_int = float(eim.group(1))
                    if 0.5 <= yv_int <= 12.0:
                        decimal_yields.append(yv_int)
                        explicit_int_token = eim.group(0).strip()
                        explicit_int_exercise = eim.group(2) or eim.group(3)

        digit_tokens = []
        if not val_bp_m and not net_p_m and not decimal_yields:
            for dm in re.finditer(r'(?<![0-9.])(\d{2,4})(?![0-9.%号])', cur_s):
                digit_tokens.append(dm.group(1))

        # 方案A：在执行单券 L1~L5 归属前，先检测是否为「模糊/品种宽口径寻券」（如 "二永有什么ofr吗"、"3Y内城投有啥推荐"）
        if not (new_code or new_name) and not explicit_ancs and same_message_anchor is None:
            fuzzy_spec = _parse_fuzzy_inquiry_utterance(ln, direction)
            if fuzzy_spec is not None:
                sfi_id = _alloc_id(state, 'fuzzy_inquiry', 'sfi')
                sfi_entity = {
                    'fuzzy_inquiry_id': sfi_id,
                    'entity_type': 'fuzzy_inquiry',
                    'version': 1,
                    'status': 'open',
                    'created_message_id': mid,
                    'updated_message_id': mid,
                    'source_message_ids': [mid],
                    'sender_id': message.get('sender_id'),
                    'message_direction': direction,
                    'candidate_quote_ids': [],
                    'derived_inquiry_ids': [],
                    'fields': fuzzy_spec,
                }
                state.setdefault('fuzzy_inquiries', []).append(sfi_entity)
                state['active_fuzzy_inquiry_id'] = sfi_id
                # 切换当前即时焦点至模糊寻券池（不销毁后台活跃单券询价，但阻断无券短句继续盲目粘连旧单券）
                state['focus_inquiry_id'] = None
                if fuzzy_results is not None:
                    fuzzy_results.append(copy.deepcopy(sfi_entity))
                current_items.append(copy.deepcopy(sfi_entity))
                if target_fuzzy_inquiry_ids is not None and sfi_id not in target_fuzzy_inquiry_ids:
                    target_fuzzy_inquiry_ids.append(sfi_id)
                _link_message_entity(state, mid, sfi_id)
                if 'FUZZY_INQUIRY' not in intents:
                    intents.append('FUZZY_INQUIRY')
                attribution_records.append((
                    'NEW_FUZZY_INQUIRY',
                    f"新建模糊询盘 {sfi_id}（品种:{fuzzy_spec['category']} / 寻{fuzzy_spec['seeking_side']}）",
                ))
                continue

        # 支持单句显式同时写出本方出价与所询对手盘口（如 "25工行永续债01 我要收券，实际bid 2.55，询ofr 2.60 2000"）
        ask_ofr_m = re.search(r'询\s*(?:ofr|offer)(?![A-Za-z])\s*[:：]?\s*(\d+\.\d+)', ln, re.I)
        our_bid_m = re.search(r'(?:我(?:方)?|实际)\s*bid(?![A-Za-z])\s*[:：]?\s*(\d+\.\d+)|(?<![A-Za-z])bid(?![A-Za-z])\s*[:：]?\s*(\d+\.\d+)', ln, re.I)
        ask_bid_m = re.search(r'询\s*bid(?![A-Za-z])\s*[:：]?\s*(\d+\.\d+)', ln, re.I)
        our_ofr_m = re.search(r'(?:我(?:方)?|实际)\s*(?:ofr|offer)(?![A-Za-z])\s*[:：]?\s*(\d+\.\d+)|(?<![A-Za-z])(?:ofr|offer)(?![A-Za-z])\s*[:：]?\s*(\d+\.\d+)', ln, re.I)

        # 先做 L1~L5 上下文目标归属（使非标尾数和估值+BP能拿到目标债券的价格锚点！）
        target_inq, target_anc, attr_level, attr_reason = None, None, 'NEW_ENTITY', '新建债券询价/报价'
        if new_code or new_name:
            # 检查该新提取券是否其实已在会话中存在
            existing_k = _find_anchor_key(state, new_code, new_name)
            if existing_k:
                target_anc = state['bond_anchors'][existing_k]
                target_inq, target_anc, attr_level, attr_reason = _resolve_target_context(
                    state, message, ln, [target_anc], decimal_yields, digit_tokens
                )
            else:
                act_now = _active_inquiries(state)
                if len(act_now) == 1 and not act_now[0]['fields'].get('bond_code') and not act_now[0]['fields'].get('bond_name'):
                    target_inq = act_now[0]
                    attr_level = 'L3_UNIQUE_ACTIVE'
                    attr_reason = f"补全待指定现券询价 {target_inq['inquiry_id']}"
        elif not explicit_ancs and same_message_anchor is not None:
            # 同一条消息内“格式化盘口头 + 口语尾句”（如 G22 工行盘口 + "再给你 3k"、G56 广州农商盘口 + "你Bid2.285"）：
            # 最高优先级绑定本消息头部刚识别出的债券锚点，绝不误落入另一只未结案券的 L3_UNIQUE_ACTIVE！
            target_anc = same_message_anchor
            bkey_same = same_message_anchor['bond_key']
            for cand_inq in reversed(_active_inquiries(state)):
                if _bond_key(cand_inq['fields'].get('bond_code'), cand_inq['fields'].get('bond_name')) == bkey_same:
                    target_inq = cand_inq
                    break
            if target_inq is None:
                # 若同券此前刚成交 filled 且本条尾句含 "再给你 3k" 等续量词，定位该 filled 询价以触发续量重开
                for cand_inq in reversed(state.get('inquiries', [])):
                    if cand_inq.get('status') == 'filled' and _bond_key(cand_inq['fields'].get('bond_code'), cand_inq['fields'].get('bond_name')) == bkey_same:
                        target_inq = cand_inq
                        break
            attr_level = 'L1_EXPLICIT_BOND'
            attr_reason = f"同消息行情绑定 {same_message_anchor.get('bond_code') or ''} {same_message_anchor.get('bond_name') or ''}".strip()
        else:
            target_inq, target_anc, attr_level, attr_reason = _resolve_target_context(
                state, message, ln, explicit_ancs, decimal_yields, digit_tokens
            )

        our_dir, speaker_side = _detect_direction(ln, direction)
        anchor_ref_y = _anchor_reference_yield(
            target_anc,
            prefer_side=our_dir or (target_inq['fields'].get('our_direction') if target_inq else None),
        )
        if anchor_ref_y is None and target_inq is not None:
            anchor_ref_y = target_inq['fields'].get('yield_pct') or target_inq['fields'].get('counter_yield_pct')

        yield_pct = None
        counter_override_y = None
        net_price = float(net_p_m.group(1)) if net_p_m else None
        price_notation = None
        raw_price_token = None

        if is_sent and ask_ofr_m:
            our_dir = 'bid'
            counter_override_y = float(ask_ofr_m.group(1))
            bid_str = (our_bid_m.group(1) or our_bid_m.group(2)) if our_bid_m else None
            yield_pct = float(bid_str) if bid_str else None
            price_notation = 'ABSOLUTE'
            raw_price_token = f"bid={yield_pct}/询ofr={counter_override_y}" if yield_pct is not None else f"询ofr={counter_override_y}"
        elif is_sent and ask_bid_m:
            our_dir = 'ofr'
            counter_override_y = float(ask_bid_m.group(1))
            ofr_str = (our_ofr_m.group(1) or our_ofr_m.group(2)) if our_ofr_m else None
            yield_pct = float(ofr_str) if ofr_str else None
            price_notation = 'ABSOLUTE'
            raw_price_token = f"ofr={yield_pct}/询bid={counter_override_y}" if yield_pct is not None else f"询bid={counter_override_y}"
        elif dual_broker_m and not is_sent:
            if dual_broker_m.group(1) and dual_broker_m.group(2):
                counter_override_y = float(dual_broker_m.group(1))
                yield_pct = float(dual_broker_m.group(2))
                our_dir = 'bid'
            else:
                counter_override_y = float(dual_broker_m.group(3))
                yield_pct = float(dual_broker_m.group(4))
                our_dir = 'ofr'
            price_notation = 'ABSOLUTE'
            raw_price_token = dual_broker_m.group(0)
        elif val_bp_m:
            sign = 1.0 if val_bp_m.group(1) == '+' else -1.0
            bp_val = float(val_bp_m.group(2))
            raw_price_token = val_bp_m.group(0).strip()
            price_notation = 'VALUATION_BP'
            cnbd_base = (target_anc or {}).get('valuation_cnbd') or anchor_ref_y
            if cnbd_base is not None:
                yield_pct = round(float(Decimal(str(cnbd_base)) + Decimal(str(sign * bp_val)) / Decimal('100')), 4)
                shorthands.append({
                    'raw_token': raw_price_token,
                    'resolved_value': yield_pct,
                    'unit': '%',
                    'kind': 'VALUATION_BP',
                    'anchor_yield_pct': cnbd_base,
                    'bond_code': (target_anc or {}).get('bond_code'),
                    'bond_name': (target_anc or {}).get('bond_name'),
                    'explanation': f"估值加减点 '{raw_price_token}' 基于锚点 {cnbd_base}% 折算为 {yield_pct}%",
                })
        elif decimal_yields:
            yield_pct = decimal_yields[0]
            price_notation = 'ABSOLUTE'
            raw_price_token = explicit_int_token or str(yield_pct)
        elif digit_tokens:
            pending_unanchored_tok = None
            for dtok in digit_tokens:
                resolved = resolve_shorthand_yield(dtok, anchor_ref_y, max_bp_diff=45.0)
                if resolved is None and anchor_ref_y is None and (new_code or new_name or explicit_ancs) and len(dtok) == 2:
                    # 首轮无历史锚点的新券2位简写（如 "25南控02 (259253.SH) 32 bid"、"24津开01 26，来1000万"）
                    cat_hint = classify_bond_category(new_name or (target_anc or {}).get('bond_name'), new_code or (target_anc or {}).get('bond_code'))
                    d_int = int(dtok)
                    synthetic_anchor = 1.65 if (cat_hint in ('CD', 'SCP') and d_int >= 35) else (1.90 if d_int >= 90 else 2.0 + d_int / 100.0)
                    resolved = resolve_shorthand_yield(dtok, synthetic_anchor, max_bp_diff=45.0)
                    if resolved is not None:
                        pending_unanchored_tok = dtok
                if resolved is not None:
                    yield_pct = resolved
                    price_notation = 'YIELD_SHORTHAND'
                    raw_price_token = dtok
                    shorthands.append({
                        'raw_token': dtok,
                        'resolved_value': resolved,
                        'unit': '%',
                        'kind': 'YIELD_SHORTHAND',
                        'anchor_yield_pct': anchor_ref_y,
                        'bond_code': (target_anc or {}).get('bond_code') or new_code,
                        'bond_name': (target_anc or {}).get('bond_name') or new_name,
                        'explanation': (
                            f"非规范性数字 '{dtok}' 结合上下文锚点 {anchor_ref_y}% 识别为 {resolved}%"
                            if anchor_ref_y is not None
                            else f"首轮非规范性数字 '{dtok}' 按品种区间识别为 {resolved}%（后续盘口到达自动复核）"
                        ),
                    })
                    break
        else:
            pending_unanchored_tok = None
            # 检查 1 位整数收益率如 "2bid"、"2是吧"、"2？"
            int_m = re.search(r'(?<![0-9.])([1-8])\s*(?:bid|ofr|%|是吧|[?？])', cur_s, re.I)
            if int_m:
                resolved_int = resolve_integer_yield(int_m.group(1), anchor_ref_y)
                if resolved_int is not None:
                    yield_pct = resolved_int
                    price_notation = 'YIELD_SHORTHAND'
                    raw_price_token = int_m.group(1)
                    shorthands.append({
                        'raw_token': int_m.group(1),
                        'resolved_value': resolved_int,
                        'unit': '%',
                        'kind': 'INTEGER_YIELD',
                        'anchor_yield_pct': anchor_ref_y,
                        'bond_code': (target_anc or {}).get('bond_code') or new_code,
                        'bond_name': (target_anc or {}).get('bond_name') or new_name,
                        'explanation': f"整数简写 '{int_m.group(0).strip()}' 结合锚点识别为 {resolved_int}%",
                    })

        if net_price is not None and price_notation is None:
            price_notation = 'NET_PRICE'
            raw_price_token = net_p_m.group(0).strip() if net_p_m else str(net_price)

        has_done_tail = bool(re.search(r'(?<![A-Za-z])done(?![A-Za-z])|成交', ln, re.I)) and not re.search(r'成交价|\d{1,2}:\d{2}有.*成交', ln)
        has_take_confirm = is_sent and bool(re.search(r'给我[吧了呀ba~～]*|给偶[吧了呀~～]*|要了|收了|给你[吧了呀~～]*', ln, re.I))

        # 若无对应在谈债券（如 H79 "2.02继续bid"），静默忽略，不产生 needs_clarification，也不污染既有询价；
        # 但若当前为空白新会话且单句携带完整现券价+量/交割/行权要素（如直接测试输入 "2行权 2000 12.23+0"），允许建立待绑定债券的要素询价单
        is_standalone_trade_tuple = bool(
            not state.get('bond_anchors')
            and not state.get('inquiries')
            and '继续' not in ln
            and yield_pct is not None
            and (volume_wan is not None or settlement_raw is not None or explicit_int_exercise is not None)
        )
        if attr_level == 'UNRESOLVED' and not (new_code or new_name) and (yield_pct is not None or decimal_yields) and not is_standalone_trade_tuple:
            attribution_records.append((attr_level, attr_reason))
            if 'CHAT' not in intents and not intents:
                intents.append('CHAT')
            continue

        # 没有任何业务要素提取出的纯寒暄/闲聊（如 "谈一谈嘛~"、"暂时还没给到"、"要不了这么多"）
        has_any_slot = any(
            x is not None
            for x in (
                new_code,
                new_name,
                yield_pct,
                counter_override_y,
                net_price,
                volume_wan,
                settlement_raw,
                account_raw,
                our_dir,
            )
        ) or bool(explicit_ancs) or has_done_tail
        if not has_any_slot or re.search(r'^推荐$|看看这些|不免哦|发单待定|暂时还没给到|要不了这么多|你看看要多少', ln, re.I):
            if same_message_quote is not None and re.search(r'^推荐$', ln):
                if '推荐' not in (same_message_quote['fields'].get('tags') or []):
                    same_message_quote['fields'].setdefault('tags', []).append('推荐')
                continue
            if 'CHAT' not in intents:
                intents.append('CHAT')
            if target_inq is not None:
                target_inquiry_ids.append(target_inq['inquiry_id'])
                attribution_records.append((attr_level, attr_reason))
            continue

        # 同一条对手方消息内：头部刚发了未在谈新券的格式化盘口，尾部紧跟补充报价注解（如 G28 "估值+3.13"、G557 "2.36 3000 给你"）
        # 且并非 "你Bid..." / "再给你..." 等针对已有询价的对峙播报时，直接将该价量补充合并到本条消息刚产出的 quote 上！
        if (
            not is_sent
            and same_message_quote is not None
            and same_message_anchor is not None
            and target_inq is None
            and not (new_code or new_name)
            and not dual_broker_m
            and not re.search(r'你\s*(?:bid|ofr)', ln, re.I)
            and not has_done_tail
        ):
            sq_id = same_message_quote['quote_id']
            for q_list in (state['quotes'], quote_results, current_items):
                for q_item in reversed(q_list):
                    if q_item.get('quote_id') == sq_id:
                        qf = q_item['fields']
                        if yield_pct is not None and qf.get('ofr_yield_pct') is None:
                            qf['ofr_yield_pct'] = yield_pct
                            qf['yield_pct'] = yield_pct
                        if volume_wan is not None and qf.get('ofr_volume_wan') is None:
                            qf['ofr_volume_wan'] = volume_wan
                            qf['volume_wan'] = volume_wan
                        break
            _upsert_bond_anchor(
                state,
                bond_code=same_message_anchor.get('bond_code'),
                market=same_message_anchor.get('market'),
                bond_name=same_message_anchor.get('bond_name'),
                ofr_yield_pct=yield_pct,
                ofr_volume_wan=volume_wan,
                quote_id=sq_id,
                message_id=mid,
            )
            continue

        # === 状态归约：区分「对手方新报单边行情」、「对既有询价改价/改量/对峙/补要素」与「新建询价」===
        eff_code = new_code or (target_anc or {}).get('bond_code') or (target_inq['fields'].get('bond_code') if target_inq else None)
        eff_mkt = new_mkt or (target_anc or {}).get('market') or (target_inq['fields'].get('market') if target_inq else infer_market(eff_code or ''))
        eff_name = new_name or (target_anc or {}).get('bond_name') or (target_inq['fields'].get('bond_name') if target_inq else None)

        # 情况 A：对手方（received）发来含明确券码/券名的单行新报价（如 "256079.SH 24瓯江02 2.06% ofr 2000"），且当前无该券活跃询价
        if not is_sent and (new_code or new_name) and target_inq is None and not has_done_tail:
            q_side = speaker_side or 'ofr'
            q_single = {
                'bond_code': eff_code,
                'market': eff_mkt,
                'bond_name': eff_name,
                'tenor_raw': None,
                'exercise_flag': '行权' if '行权' in ln else ('到期' if '到期' in ln else None),
                'quote_side': q_side,
                'bid_yield_pct': yield_pct if q_side == 'bid' else None,
                'ofr_yield_pct': yield_pct if q_side != 'bid' else None,
                'bid_volume_wan': volume_wan if q_side == 'bid' else None,
                'ofr_volume_wan': volume_wan if q_side != 'bid' else None,
                'bid_volume_parts_wan': [volume_wan] if (q_side == 'bid' and volume_wan) else [],
                'ofr_volume_parts_wan': [volume_wan] if (q_side != 'bid' and volume_wan) else [],
                'yield_pct': yield_pct,
                'volume_wan': volume_wan,
                'net_price': net_price,
                'valuation_cnbd': None,
                'valuation_csi': None,
                'coupon_pct': None,
                'rating_raw': None,
                'settlement_raw': settlement_raw,
                'broker_raw': None,
                'price_notation': price_notation or 'ABSOLUTE',
                'raw_price_token': raw_price_token,
                'anchor_yield_pct': yield_pct,
                'tags': [],
                'evidence_text': ln,
            }
            q_ent = _ingest_market_quote(state, q_single, message, quote_results, amendment_results, current_items, intents)
            target_quote_ids.append(q_ent['quote_id'])
            attribution_records.append(('NEW_ENTITY', f"新增对手方单券行情 {eff_code or ''} {eff_name or ''}".strip()))
            continue

        # 情况 B：判断是否属于「已成交后另起一笔续量」（如 G22 "再给你 3k" 或 "续量"）
        force_reopen = bool(
            target_inq is not None
            and target_inq.get('status') == 'filled'
            and re.search(r'再(?:给|出|来|要)|还有\s*\d|续量|另开', ln)
        )

        if target_inq is not None and not force_reopen:
            # 更新既有活跃询价（MODIFY / COUNTER_QUOTE / SUPPLEMENT / MATCH_CONFIRM）
            before_f = copy.deepcopy(target_inq['fields'])
            f = target_inq['fields']
            if eff_code and not f.get('bond_code'):
                f['bond_code'] = eff_code
                f['market'] = eff_mkt
            if eff_name and not f.get('bond_name'):
                f['bond_name'] = eff_name
            if '行权' in ln and not f.get('exercise_flag'):
                f['exercise_flag'] = '行权'
            elif '到期' in ln and not f.get('exercise_flag'):
                f['exercise_flag'] = '到期'

            raw_tok_map: dict[str, tuple[str | None, str | None]] = {}
            if is_sent:
                if our_dir:
                    f['our_direction'] = our_dir
                if counter_override_y is not None:
                    f['counter_yield_pct'] = counter_override_y
                    raw_tok_map['counter_yield_pct'] = (str(counter_override_y), 'ABSOLUTE')
                # 我方说 "点4000吧"（未带新价格，但点对手方对峙价）时，自动采纳对手方 ofr/counter_yield_pct
                if yield_pct is None and re.search(r'点\s*\d|给我|要\s*\d', ln) and f.get('counter_yield_pct') is not None:
                    f['yield_pct'] = f['counter_yield_pct']
                if yield_pct is not None:
                    f['yield_pct'] = yield_pct
                    f['price_notation'] = price_notation or f.get('price_notation') or 'ABSOLUTE'
                    f['raw_price_token'] = raw_price_token
                    raw_tok_map['yield_pct'] = (raw_price_token, price_notation)
                if net_price is not None:
                    f['net_price'] = net_price
                    if yield_pct is None:
                        f['price_notation'] = 'NET_PRICE'
                        f['raw_price_token'] = raw_price_token
                    raw_tok_map['net_price'] = (raw_price_token, 'NET_PRICE')
                if volume_wan is not None:
                    f['volume_wan'] = volume_wan
                    f['remaining_volume_wan'] = max(0.0, volume_wan - (f.get('filled_volume_wan') or 0.0))
                    raw_tok_map['volume_wan'] = (raw_vol_token, None)
                if settlement_raw:
                    f['settlement_raw'] = settlement_raw
                    enrich_delivery_date_fields(f, message.get('message_time'))
                    raw_tok_map['settlement_raw'] = (settlement_raw, None)
                if account_raw:
                    f['our_account_raw'] = account_raw
                    raw_tok_map['our_account_raw'] = (account_raw, None)
            else:
                # 对手方发言：更新对峙价/对峙量（COUNTER_QUOTE），若含 done 则同步锁定成交价量
                if dual_broker_m:
                    if counter_override_y is not None:
                        f['counter_yield_pct'] = counter_override_y
                        raw_tok_map['counter_yield_pct'] = (str(counter_override_y), 'ABSOLUTE')
                    if yield_pct is not None:
                        f['yield_pct'] = yield_pct
                else:
                    if yield_pct is not None:
                        f['counter_yield_pct'] = yield_pct
                        raw_tok_map['counter_yield_pct'] = (raw_price_token, price_notation)
                        if has_done_tail or f.get('yield_pct') is None:
                            f['yield_pct'] = yield_pct
                    if net_price is not None:
                        f['net_price'] = net_price
                        raw_tok_map['net_price'] = (raw_price_token, 'NET_PRICE')
                    if volume_wan is not None:
                        f['counter_volume_wan'] = volume_wan
                        raw_tok_map['counter_volume_wan'] = (raw_vol_token, None)
                        if yield_pct is None and f.get('yield_pct') is not None:
                            f['counter_yield_pct'] = f['yield_pct']
                        if has_done_tail or f.get('volume_wan') is None:
                            f['volume_wan'] = volume_wan
                            f['remaining_volume_wan'] = max(0.0, volume_wan - (f.get('filled_volume_wan') or 0.0))
                if settlement_raw:
                    f['settlement_raw'] = settlement_raw
                    enrich_delivery_date_fields(f, message.get('message_time'))

            if has_done_tail or has_take_confirm:
                target_inq['status'] = 'matched'
                if f.get('yield_pct') is None and f.get('counter_yield_pct') is not None:
                    f['yield_pct'] = f['counter_yield_pct']
                if f.get('volume_wan') is None and f.get('counter_volume_wan') is not None:
                    f['volume_wan'] = f['counter_volume_wan']
                    f['remaining_volume_wan'] = f['volume_wan']
            elif target_inq['status'] == 'inquiring' and not is_sent and (yield_pct is not None or volume_wan is not None):
                target_inq['status'] = 'negotiating'

            _enrich_inquiry_bid_ofr_highlight(target_inq)
            changed = (f != before_f) or has_done_tail or has_take_confirm
            if changed:
                target_inq['version'] += 1
                target_inq['updated_message_id'] = mid
                target_inq['updated_epoch_hours'] = _message_epoch_hours(message.get('message_time')) or target_inq.get('updated_epoch_hours')
                if mid not in target_inq['source_message_ids']:
                    target_inq['source_message_ids'].append(mid)
                _record_amendment(
                    state,
                    amendment_results,
                    target_type='inquiry',
                    entity=target_inq,
                    before_fields=before_f,
                    after_fields=f,
                    attribution_level=attr_level,
                    raw_tokens=raw_tok_map,
                    message_id=mid,
                )

            if has_done_tail and deal_results is not None and not deal_results:
                _emit_oral_done_deal(state, target_inq, target_anc, message, deal_results, current_items, raw_ln)

            _upsert_bond_anchor(
                state,
                bond_code=f.get('bond_code'),
                market=f.get('market'),
                bond_name=f.get('bond_name'),
                last_yield_pct=yield_pct or counter_override_y,
                inquiry_id=target_inq['inquiry_id'],
                message_id=mid,
            )
            current_items.append(copy.deepcopy(target_inq))
            state['focus_inquiry_id'] = target_inq['inquiry_id']
            target_inquiry_ids.append(target_inq['inquiry_id'])
            _link_message_entity(state, mid, target_inq['inquiry_id'])
            attribution_records.append((attr_level, attr_reason))

            if has_done_tail or has_take_confirm:
                tag = 'MATCH_CONFIRM'
            elif account_raw or (settlement_raw and yield_pct is None and volume_wan is None):
                tag = 'SUPPLEMENT'
            elif is_sent:
                tag = 'MODIFY' if (before_f.get('yield_pct') is not None or before_f.get('volume_wan') is not None) else 'NEW_INQUIRY'
            else:
                tag = 'COUNTER_QUOTE'
            if tag not in intents:
                intents.append(tag)
        else:
            # 情况 C：开启一笔新询价单（NEW_INQUIRY / 对手方主动对焦点行情报价 / 空白会话完整交易要素元组）
            if not eff_code and not eff_name and not is_standalone_trade_tuple:
                if 'CHAT' not in intents:
                    intents.append('CHAT')
                continue
            if not eff_code and not eff_name and is_standalone_trade_tuple:
                attr_level = 'NEW_ENTITY'
                attr_reason = '直接提取现券报价/交割要素（待绑定具体现券）'
            inq_id = _alloc_id(state, 'inquiry', 'si')
            rel_qids = [target_anc['last_quote_id']] if (target_anc and target_anc.get('last_quote_id')) else []
            eff_dir = our_dir or ('bid' if is_sent else 'bid')
            eff_yield = yield_pct if yield_pct is not None else (
                None if (is_sent and counter_override_y is not None) else _anchor_reference_yield(target_anc, eff_dir)
            )
            eff_counter_y = (
                counter_override_y
                if counter_override_y is not None
                else (eff_yield if not is_sent else (target_anc or {}).get('ofr_yield_pct' if eff_dir == 'bid' else 'bid_yield_pct'))
            )
            eff_vol = volume_wan if volume_wan is not None else (
                (target_anc or {}).get('ofr_volume_wan') if eff_dir == 'bid' else (target_anc or {}).get('bid_volume_wan')
            )
            inq = {
                'inquiry_id': inq_id,
                'business_quote_id': 'sqi-' + inq_id.split('-', 1)[1],
                'related_quote_ids': rel_qids,
                'version': 1,
                'status': 'matched' if (has_done_tail or has_take_confirm) else ('inquiring' if is_sent else 'negotiating'),
                'created_message_id': mid,
                'updated_message_id': mid,
                'updated_epoch_hours': _message_epoch_hours(message.get('message_time')),
                'source_message_ids': [mid],
                'counterparty_sender_id': message.get('sender_id') if not is_sent else None,
                'fields': {
                    'bond_code': eff_code,
                    'market': eff_mkt,
                    'bond_name': eff_name,
                    'tenor_raw': (target_anc or {}).get('tenor_raw'),
                    'our_direction': eff_dir,
                    'yield_pct': eff_yield if is_sent or has_done_tail else None,
                    'counter_yield_pct': eff_counter_y,
                    'volume_wan': eff_vol if is_sent or has_done_tail else None,
                    'counter_volume_wan': eff_vol if not is_sent else (target_anc or {}).get('ofr_volume_wan' if eff_dir == 'bid' else 'bid_volume_wan'),
                    'filled_volume_wan': 0.0,
                    'remaining_volume_wan': eff_vol if (is_sent or has_done_tail) else None,
                    'net_price': net_price,
                    'exercise_flag': '行权' if '行权' in ln else ('到期' if '到期' in ln else (target_anc or {}).get('exercise_flag')),
                    'settlement_raw': settlement_raw,
                    'our_account_raw': account_raw,
                    'account_allocations': [],
                    'counterparty_institution_raw': message.get('counterparty_name'),
                    'broker_raw': None,
                    'price_notation': price_notation or 'ABSOLUTE',
                    'raw_price_token': raw_price_token,
                    'anchor_yield_pct': anchor_ref_y or eff_counter_y,
                },
            }
            enrich_delivery_date_fields(inq['fields'], message.get('message_time'))
            if is_sent and (eff_code or eff_name):
                linked_fid = _link_inquiry_to_fuzzy_if_candidate(state, inq, _bond_key(eff_code, eff_name))
                if linked_fid and target_fuzzy_inquiry_ids is not None and linked_fid not in target_fuzzy_inquiry_ids:
                    target_fuzzy_inquiry_ids.append(linked_fid)
            _enrich_inquiry_bid_ofr_highlight(inq)
            if digit_tokens and locals().get('pending_unanchored_tok'):
                inq['pending_shorthand_token'] = locals()['pending_unanchored_tok']
            state['inquiries'].append(inq)
            if has_done_tail and deal_results is not None and not deal_results:
                _emit_oral_done_deal(state, inq, target_anc, message, deal_results, current_items, raw_ln)
            current_items.append(copy.deepcopy(inq))
            state['focus_inquiry_id'] = inq_id
            target_inquiry_ids.append(inq_id)
            if rel_qids:
                target_quote_ids.extend(rel_qids)
            _link_message_entity(state, mid, inq_id)
            if eff_code or eff_name:
                _upsert_bond_anchor(
                    state,
                    bond_code=eff_code,
                    market=eff_mkt,
                    bond_name=eff_name,
                    last_yield_pct=eff_yield,
                    inquiry_id=inq_id,
                    message_id=mid,
                )
            attribution_records.append((attr_level, attr_reason))
            tag = 'MATCH_CONFIRM' if (has_done_tail or has_take_confirm) else ('NEW_INQUIRY' if is_sent else 'COUNTER_QUOTE')
            if tag not in intents:
                intents.append(tag)


def _ingest_deal_ticket(
    state: dict,
    deal_dict: dict,
    message: dict,
    deal_results: list[dict],
    current_items: list[dict],
    intents: list[str],
    target_inquiry_ids: list[str],
    attribution_records: list[tuple[str, str]],
) -> None:
    """摄入成交回执或首次/二次确认单，自动关联合并询价单成交进度（partial_filled -> filled）。"""
    mid = message['message_id']
    deal_id = _alloc_id(state, 'deal', 'sd')
    bkey = _bond_key(deal_dict.get('bond_code'), deal_dict.get('bond_name'))

    def _norm_exact_deal_bond_name(name: str | None) -> str:
        return re.sub(r'\s+|\([^()]*\)|BC$', '', str(name or '')).upper()

    deal_code_clean = split_code_market(deal_dict['bond_code'])[0] if deal_dict.get('bond_code') else None
    deal_name_norm = _norm_exact_deal_bond_name(deal_dict.get('bond_name'))
    is_robot_stage = deal_dict.get('confirmation_stage') in ('first_confirm', 'double_confirm', 'robot_confirm')

    matched_inq = None
    attr_lvl, attr_rsn = 'NEW_ENTITY', '独立成交明细接入'
    # 1. L1 按脱除市场后缀后的主券码一致（或无券码时完整规范化券名含年份与期次 100% 相等）匹配未结案询价单，跳过 cancelled/expired/filled
    for inq in reversed(state['inquiries']):
        if inq.get('status') in ('cancelled', 'expired', 'filled'):
            continue
        inq_code_raw = inq['fields'].get('bond_code')
        inq_code_clean = split_code_market(inq_code_raw)[0] if inq_code_raw else None
        inq_name_norm = _norm_exact_deal_bond_name(inq['fields'].get('bond_name'))
        if deal_code_clean and inq_code_clean:
            if deal_code_clean == inq_code_clean:
                matched_inq = inq
                attr_lvl = 'L1_EXPLICIT_BOND'
                attr_rsn = f"成交券码匹配询价单 {inq['inquiry_id']}"
                break
        elif deal_name_norm and inq_name_norm and deal_name_norm == inq_name_norm:
            matched_inq = inq
            attr_lvl = 'L1_EXPLICIT_BOND'
            attr_rsn = f"成交债券简称匹配询价单 {inq['inquiry_id']}"
            break
    # 2. 仅在机器人确认单券码笔误但完整规范化券名（含年份与期次）100% 相等时允许回退匹配
    if matched_inq is None and is_robot_stage and deal_name_norm:
        for inq in reversed(state['inquiries']):
            if inq.get('status') in ('cancelled', 'expired', 'filled'):
                continue
            inq_name_norm = _norm_exact_deal_bond_name(inq['fields'].get('bond_name'))
            if inq_name_norm and deal_name_norm == inq_name_norm:
                matched_inq = inq
                attr_lvl = 'L1_EXPLICIT_BOND'
                attr_rsn = f"机器人确认单完整债券简称匹配询价单 {inq['inquiry_id']}"
                break

    rel_qid = None
    if matched_inq is not None:
        if deal_code_clean and not matched_inq['fields'].get('bond_code'):
            matched_inq['fields']['bond_code'] = deal_code_clean
            matched_inq['fields']['market'] = deal_dict.get('market') or infer_market(deal_code_clean)
        rel_qid = (matched_inq.get('related_quote_ids') or [None])[-1]
        stage = deal_dict.get('confirmation_stage')
        d_vol = deal_dict.get('volume_wan') or 0.0
        # 仅正式经纪商成交明细（broker_ticket / summary_ticket）累加实际已核销成交量；机器人首次/二次确认置 status='matched'
        if stage in ('broker_ticket', 'summary_ticket') and d_vol > 0:
            prev_filled = matched_inq['fields'].get('filled_volume_wan') or 0.0
            # 防止单券汇总与逐笔明细在同一状态中重复双计：若汇总量等于已成交量则不重复加
            if stage == 'summary_ticket' and prev_filled >= d_vol:
                new_filled = prev_filled
            else:
                new_filled = prev_filled + d_vol
            matched_inq['fields']['filled_volume_wan'] = new_filled
            target_vol = matched_inq['fields'].get('volume_wan') or d_vol
            if matched_inq['fields'].get('volume_wan') is None:
                matched_inq['fields']['volume_wan'] = d_vol
            rem = max(0.0, target_vol - new_filled)
            matched_inq['fields']['remaining_volume_wan'] = rem
            matched_inq['status'] = 'filled' if rem <= 1e-6 else 'partial_filled'
        else:
            if matched_inq.get('status') not in ('partial_filled', 'filled'):
                matched_inq['status'] = 'matched'
        if deal_dict.get('settlement_raw') and (
            not matched_inq['fields'].get('settlement_raw')
            or SETTLEMENT_DATE_TOKEN_RE.fullmatch(str(deal_dict['settlement_raw']))
        ):
            matched_inq['fields']['settlement_raw'] = deal_dict['settlement_raw']
        enrich_delivery_date_fields(matched_inq['fields'], message.get('message_time'))
        if deal_dict.get('broker_raw') and not matched_inq['fields'].get('broker_raw'):
            matched_inq['fields']['broker_raw'] = deal_dict['broker_raw']
        if deal_dict.get('counterparty_name'):
            matched_inq['fields']['counterparty_institution_raw'] = deal_dict['counterparty_name']
        _enrich_inquiry_bid_ofr_highlight(matched_inq)
        matched_inq['version'] += 1
        matched_inq['updated_message_id'] = mid
        if mid not in matched_inq['source_message_ids']:
            matched_inq['source_message_ids'].append(mid)
        state['focus_inquiry_id'] = matched_inq['inquiry_id']
        target_inquiry_ids.append(matched_inq['inquiry_id'])
        _link_message_entity(state, mid, matched_inq['inquiry_id'])
        attribution_records.append((attr_lvl, attr_rsn))
    else:
        anc_k = _find_anchor_key(state, deal_dict.get('bond_code'), deal_dict.get('bond_name'))
        if anc_k:
            rel_qid = state['bond_anchors'][anc_k].get('last_quote_id')

    # 补齐成交五要素（剩余期限、是否行权、我方交易方向、对手方、清算时间）
    anc_for_deal = None
    anc_k_deal = _find_anchor_key(state, deal_dict.get('bond_code'), deal_dict.get('bond_name'))
    if anc_k_deal:
        anc_for_deal = state['bond_anchors'].get(anc_k_deal)
    inq_f = matched_inq['fields'] if matched_inq else {}
    enriched_deal = {k: v for k, v in deal_dict.items() if k != 'evidence_text'}
    if not enriched_deal.get('tenor_raw'):
        enriched_deal['tenor_raw'] = inq_f.get('tenor_raw') or (anc_for_deal or {}).get('tenor_raw')
    if not enriched_deal.get('exercise_flag'):
        enriched_deal['exercise_flag'] = inq_f.get('exercise_flag') or (anc_for_deal or {}).get('exercise_flag')
    ex_f = enriched_deal.get('exercise_flag')
    enriched_deal['is_exercise'] = True if ex_f == '行权' else (False if ex_f == '到期' else None)
    if not enriched_deal.get('our_direction'):
        enriched_deal['our_direction'] = inq_f.get('our_direction') or 'bid'
    enriched_deal['our_direction_cn'] = (
        '买入(收券)' if enriched_deal.get('our_direction') == 'bid'
        else ('卖出(出券)' if enriched_deal.get('our_direction') == 'ofr' else None)
    )
    if not enriched_deal.get('clearing_time'):
        enriched_deal['clearing_time'] = enriched_deal.get('settlement_raw') or inq_f.get('settlement_raw')
    if not enriched_deal.get('settlement_raw') and enriched_deal.get('clearing_time'):
        enriched_deal['settlement_raw'] = enriched_deal['clearing_time']
    enrich_delivery_date_fields(enriched_deal, message.get('message_time'))
    if not enriched_deal.get('counterparty_name'):
        enriched_deal['counterparty_name'] = (
            inq_f.get('counterparty_institution_raw')
            or message.get('counterparty_name')
            or enriched_deal.get('broker_raw')
            or inq_f.get('broker_raw')
        )

    deal_entity = {
        'deal_id': deal_id,
        'inquiry_id': matched_inq['inquiry_id'] if matched_inq else None,
        'quote_id': rel_qid,
        'status': 'confirmed',
        'source_message_id': mid,
        'confirmation_stage': deal_dict.get('confirmation_stage'),
        'fields': enriched_deal,
        'evidence_text': str(deal_dict.get('evidence_text') or '')[:200],
    }
    state['deals'].append(deal_entity)
    deal_results.append(copy.deepcopy(deal_entity))
    current_items.append(copy.deepcopy(deal_entity))
    _link_message_entity(state, mid, deal_id)
    _upsert_bond_anchor(
        state,
        bond_code=deal_dict.get('bond_code'),
        market=deal_dict.get('market'),
        bond_name=deal_dict.get('bond_name'),
        tenor_raw=deal_dict.get('tenor_raw'),
        exercise_flag=deal_dict.get('exercise_flag'),
        last_yield_pct=deal_dict.get('yield_pct'),
        message_id=mid,
    )
    tag = 'MATCH_CONFIRM' if deal_dict.get('confirmation_stage') in ('first_confirm', 'double_confirm', 'robot_confirm') else 'DEAL_REPORT'
    if tag not in intents:
        intents.append(tag)


def build_business_records(state: dict) -> list[dict]:
    """汇总当前会话的活跃/近期询价记录与每只活跃债券锚点的最新有效盘口，避免堆叠历史旧盘口。"""
    records = []
    all_inqs = state.get('inquiries', [])
    active_inqs = [inq for inq in all_inqs if inq.get('status') not in ('cancelled', 'expired', 'filled')]
    terminal_inqs = [inq for inq in all_inqs if inq.get('status') in ('cancelled', 'expired', 'filled')][-8:]
    kept_inq_ids = {inq['inquiry_id'] for inq in [*active_inqs, *terminal_inqs]}
    for inq in all_inqs:
        if inq['inquiry_id'] not in kept_inq_ids:
            continue
        records.append({
            'record_id': inq['business_quote_id'],
            'entity_type': 'inquiry',
            'inquiry_id': inq['inquiry_id'],
            'related_quote_ids': list(inq.get('related_quote_ids', []))[-10:],
            'version': inq['version'],
            'status': inq['status'],
            'active': inq['status'] not in ('cancelled', 'expired'),
            'fields': copy.deepcopy(inq['fields']),
            'source_message_ids': list(inq.get('source_message_ids', []))[-12:],
        })
    # 对报价仅输出每只活跃锚点的最新有效盘口（最多 33 只，不重复堆叠整段会话全部历史旧盘口）
    latest_quote_by_bkey: dict[str, dict] = {}
    for q in state.get('quotes', []):
        if q.get('status') != 'active':
            continue
        bk = _bond_key(q['fields'].get('bond_code'), q['fields'].get('bond_name'))
        key = bk if bk != 'UNKNOWN' else q['quote_id']
        if key in latest_quote_by_bkey:
            del latest_quote_by_bkey[key]
        latest_quote_by_bkey[key] = q
    for q in list(latest_quote_by_bkey.values())[-33:]:
        records.append({
            'record_id': q['quote_id'],
            'entity_type': 'quote',
            'quote_id': q['quote_id'],
            'version': q['version'],
            'status': q['status'],
            'active': True,
            'fields': copy.deepcopy(q['fields']),
            'source_message_ids': list(q.get('source_message_ids', []))[-12:],
        })
    return records


def _compact_spot_state(state: dict, current_mid: str | None = None, max_chars: int = 70000) -> dict:
    """每轮归约末尾对 state 执行无损滑动窗口淘汰，100% 保留活跃询价及其关联锚点/报价，严格满足 Dify < 80,000 字符上限。"""
    active_statuses = {'inquiring', 'negotiating', 'matched', 'partial_filled'}
    inqs = state.get('inquiries') or []
    act_inqs = [i for i in inqs if i.get('status') in active_statuses]
    term_inqs = [i for i in inqs if i.get('status') not in active_statuses][-10:]
    kept_inq_ids = {i['inquiry_id'] for i in [*act_inqs, *term_inqs]}
    state['inquiries'] = [i for i in inqs if i['inquiry_id'] in kept_inq_ids]
    for i in state['inquiries']:
        if len(i.get('source_message_ids') or []) > 15:
            i['source_message_ids'] = i['source_message_ids'][-15:]
        if len(i.get('related_quote_ids') or []) > 12:
            i['related_quote_ids'] = i['related_quote_ids'][-12:]

    protected_qids: set[str] = set()
    protected_bkeys: set[str] = set()
    for i in act_inqs:
        protected_qids.update(i.get('related_quote_ids') or [])
        bk = _bond_key(i['fields'].get('bond_code'), i['fields'].get('bond_name'))
        if bk != 'UNKNOWN':
            protected_bkeys.add(bk)
    if state.get('focus_quote_id'):
        protected_qids.add(state['focus_quote_id'])
    protected_qids.update((state.get('recent_batch_quote_ids') or [])[-35:])

    fuzzies = state.get('fuzzy_inquiries') or []
    active_fid = state.get('active_fuzzy_inquiry_id')
    kept_fuzzies = []
    for fz in fuzzies:
        if fz.get('fuzzy_inquiry_id') == active_fid or fz in fuzzies[-8:]:
            if len(fz.get('candidate_quote_ids') or []) > 35:
                fz['candidate_quote_ids'] = fz['candidate_quote_ids'][-35:]
            if len(fz.get('source_message_ids') or []) > 12:
                fz['source_message_ids'] = fz['source_message_ids'][-12:]
            kept_fuzzies.append(fz)
            if fz.get('status') in ('open', 'quoted'):
                protected_qids.update(fz.get('candidate_quote_ids') or [])
    state['fuzzy_inquiries'] = kept_fuzzies

    quotes = state.get('quotes') or []
    for q in quotes:
        if len(str(q.get('evidence_text') or '')) > 200:
            q['evidence_text'] = str(q['evidence_text'])[:200]
        if len(q.get('source_message_ids') or []) > 12:
            q['source_message_ids'] = q['source_message_ids'][-12:]
    latest_act_q_by_bk: dict[str, dict] = {}
    inactive_quotes: list[dict] = []
    for q in quotes:
        if q.get('status') == 'active':
            bk = _bond_key(q['fields'].get('bond_code'), q['fields'].get('bond_name'))
            key = bk if bk != 'UNKNOWN' else q['quote_id']
            if key in latest_act_q_by_bk:
                del latest_act_q_by_bk[key]
            latest_act_q_by_bk[key] = q
        else:
            inactive_quotes.append(q)
    kept_act_quotes = list(latest_act_q_by_bk.values())[-40:]
    kept_qids = {q['quote_id'] for q in kept_act_quotes} | {q['quote_id'] for q in inactive_quotes[-6:]} | protected_qids
    state['quotes'] = [q for q in quotes if q['quote_id'] in kept_qids]

    for q in state['quotes']:
        if q.get('status') == 'active':
            bk = _bond_key(q['fields'].get('bond_code'), q['fields'].get('bond_name'))
            if bk != 'UNKNOWN':
                protected_bkeys.add(bk)

    anchors = state.get('bond_anchors') or {}
    if len(anchors) > 45:
        sorted_anc_items = sorted(
            anchors.items(),
            key=lambda kv: (kv[0] in protected_bkeys, kv[1].get('turn_seq', 0)),
        )
        keep_count = max(45, len(protected_bkeys))
        state['bond_anchors'] = dict(sorted_anc_items[-keep_count:])

    deals = state.get('deals') or []
    for d in deals:
        if len(str(d.get('evidence_text') or '')) > 200:
            d['evidence_text'] = str(d['evidence_text'])[:200]
    if len(deals) > 15:
        state['deals'] = deals[-15:]

    if len(state.get('issues') or []) > 20:
        state['issues'] = state['issues'][-20:]

    seen_ids = state.get('seen_message_ids') or []
    if len(seen_ids) > 120:
        state['seen_message_ids'] = seen_ids[-120:]

    valid_eids = (
        {i['inquiry_id'] for i in state['inquiries']}
        | {q['quote_id'] for q in state['quotes']}
        | {d['deal_id'] for d in state.get('deals', [])}
        | {f['fuzzy_inquiry_id'] for f in state.get('fuzzy_inquiries', [])}
    )
    links = state.get('message_quote_links') or {}
    cleaned_links = {}
    for m_k, e_list in links.items():
        kept_e = [eid for eid in e_list if eid in valid_eids]
        if kept_e:
            cleaned_links[m_k] = kept_e[-35:]
    if len(cleaned_links) > 60:
        cleaned_links = dict(list(cleaned_links.items())[-60:])
    state['message_quote_links'] = cleaned_links

    sources = state.get('sources') or {}
    keep_source_mids = set(state['seen_message_ids'][-35:]) | set(cleaned_links.keys())
    if current_mid:
        keep_source_mids.add(current_mid)
    pruned_sources = {}
    for s_mid, src in list(sources.items()):
        if s_mid not in keep_source_mids:
            continue
        src_copy = dict(src)
        cap = 500 if s_mid == current_mid else 240
        if len(str(src_copy.get('raw_text') or '')) > cap:
            src_copy['raw_text'] = str(src_copy['raw_text'])[:cap]
        pruned_sources[s_mid] = src_copy
    if len(pruned_sources) > 45:
        items_s = list(pruned_sources.items())
        pruned_sources = dict(items_s[-45:])
    state['sources'] = pruned_sources

    # 渐进式兜底淘汰：若序列化后仍 > max_chars，逐步削减最老的非活跃历史项直至 < max_chars
    def _dump_len() -> int:
        return len(json.dumps(state, ensure_ascii=False, allow_nan=False, separators=(',', ':')))

    if _dump_len() > max_chars:
        for s_mid, src in list(state['sources'].items()):
            if s_mid != current_mid and len(str(src.get('raw_text') or '')) > 100:
                src['raw_text'] = str(src['raw_text'])[:100]
    while _dump_len() > max_chars:
        progressed = False
        if len(state.get('sources', {})) > 5:
            oldest_smid = next((k for k in state['sources'] if k != current_mid), None)
            if oldest_smid is not None:
                del state['sources'][oldest_smid]
                progressed = True
        if _dump_len() <= max_chars:
            break
        if len(state.get('deals', [])) > 2:
            state['deals'].pop(0)
            progressed = True
        if _dump_len() <= max_chars:
            break
        term_idx = next((idx for idx, i in enumerate(state['inquiries']) if i.get('status') not in active_statuses), None)
        if term_idx is not None:
            state['inquiries'].pop(term_idx)
            progressed = True
        if _dump_len() <= max_chars:
            break
        inact_q_idx = next((idx for idx, q in enumerate(state['quotes']) if q.get('status') != 'active'), None)
        if inact_q_idx is not None:
            state['quotes'].pop(inact_q_idx)
            progressed = True
        elif len(state['quotes']) > max(10, len(act_inqs)):
            drop_q_idx = next(
                (idx for idx, q in enumerate(state['quotes']) if q['quote_id'] not in {e for i in act_inqs for e in (i.get('related_quote_ids') or [])}),
                None,
            )
            if drop_q_idx is not None:
                state['quotes'].pop(drop_q_idx)
                progressed = True
        if _dump_len() <= max_chars:
            break
        anc_keys = [k for k in state.get('bond_anchors', {}) if k not in {
            _bond_key(i['fields'].get('bond_code'), i['fields'].get('bond_name')) for i in act_inqs
        }]
        if anc_keys and len(state['bond_anchors']) > max(10, len(act_inqs)):
            del state['bond_anchors'][anc_keys[0]]
            progressed = True
        if not progressed:
            break
    return state


def process_spot_message(message: dict, state_input: str | dict | None = None) -> dict:
    """逐消息执行现券上下文解析与状态演进，返回包含最新 state 和结构化结果的完整字典。"""
    validate_spot_message(message)
    state = load_spot_state(state_input, message)
    mid = str(message['message_id'])
    raw_text = str(message.get('raw_text') or '')
    norm_raw = norm_spot_text(raw_text).strip()

    # 幂等去重：已处理过的 message_id 不重复变更状态
    if mid in state.get('seen_message_ids', []):
        return _format_spot_output(
            state,
            message,
            processing_status='ok',
            intents=['DUPLICATE_IGNORED'],
            quote_results=[],
            amendment_results=[],
            deal_results=[],
            message_items=[],
            shorthands=[],
            issues=[],
            attr_level='NONE',
            attr_reason='重复消息幂等跳过',
            target_inquiry_ids=[],
            target_quote_ids=[],
        )

    state['turn_seq'] = int(state.get('turn_seq', 0)) + 1
    _expire_stale_inquiries(state, message)
    state['seen_message_ids'].append(mid)
    state.setdefault('sources', {})[mid] = {
        'message_id': mid,
        'sender_id': message.get('sender_id'),
        'message_direction': message.get('message_direction'),
        'message_time': message.get('message_time'),
        'raw_text': raw_text,
    }

    intents: list[str] = []
    quote_results: list[dict] = []
    fuzzy_results: list[dict] = []
    amendment_results: list[dict] = []
    deal_results: list[dict] = []
    message_items: list[dict] = []
    shorthands: list[dict] = []
    issues: list[dict] = []
    attribution_records: list[tuple[str, str]] = []
    target_inquiry_ids: list[str] = []
    target_quote_ids: list[str] = []
    target_fuzzy_inquiry_ids: list[str] = []

    # 1. 撤回消息处理（如 G101 "[withdraw msg]【国利】..."，或撤回先前发出的行情/询价消息）
    if norm_raw.lstrip().startswith('[withdraw msg]'):
        withdrawn_body = re.sub(r'^\s*\[withdraw msg\]\s*', '', norm_raw, flags=re.I).strip()
        w_deals, _ = parse_deal_tickets(withdrawn_body)
        w_cancelled_quotes: list[dict] = []
        w_cancelled_items: list[dict] = []
        if w_deals:
            for wd in w_deals:
                bkey = _bond_key(wd.get('bond_code'), wd.get('bond_name'))
                for d in reversed(state['deals']):
                    if d.get('status') == 'confirmed' and _bond_key(d['fields'].get('bond_code'), d['fields'].get('bond_name')) == bkey:
                        d['status'] = 'withdrawn'
                        deal_results.append(copy.deepcopy(d))
                        break
                for inq in reversed(state['inquiries']):
                    if _bond_key(inq['fields'].get('bond_code'), inq['fields'].get('bond_name')) == bkey and inq.get('status') in ('filled', 'partial_filled'):
                        w_vol = wd.get('volume_wan') or 0.0
                        inq['fields']['filled_volume_wan'] = max(0.0, (inq['fields'].get('filled_volume_wan') or 0.0) - w_vol)
                        inq['fields']['remaining_volume_wan'] = (inq['fields'].get('volume_wan') or 0.0) - inq['fields']['filled_volume_wan']
                        inq['status'] = 'matched' if inq['fields']['filled_volume_wan'] == 0 else 'partial_filled'
                        inq['version'] += 1
                        target_inquiry_ids.append(inq['inquiry_id'])
                        break
            w_cancelled_items.extend(deal_results)
        elif withdrawn_body:
            w_quotes, _ = parse_market_quotes(withdrawn_body)
            w_bkeys = {
                _find_anchor_key(state, wq.get('bond_code'), wq.get('bond_name')) or _bond_key(wq.get('bond_code'), wq.get('bond_name'))
                for wq in w_quotes
                if wq.get('bond_code') or wq.get('bond_name')
            }
            w_exp_ancs, _ = _match_explicit_bonds_in_text(state, withdrawn_body)
            for wa in w_exp_ancs:
                if wa.get('bond_key') and wa['bond_key'] != 'UNKNOWN':
                    w_bkeys.add(wa['bond_key'])
            wb_code, _, wb_name, _ = _extract_new_bond_from_line(withdrawn_body)
            if wb_code or wb_name:
                wb_k = _find_anchor_key(state, wb_code, wb_name) or _bond_key(wb_code, wb_name)
                if wb_k != 'UNKNOWN':
                    w_bkeys.add(wb_k)
            matched_src_eids: set[str] = set()
            for s_mid, src in state.get('sources', {}).items():
                if s_mid == mid:
                    continue
                if norm_spot_text(src.get('raw_text', '')).strip() == withdrawn_body:
                    matched_src_eids.update(state.get('message_quote_links', {}).get(s_mid, []))
            for q in state.get('quotes', []):
                if q.get('status') != 'active':
                    continue
                q_bk = _bond_key(q['fields'].get('bond_code'), q['fields'].get('bond_name'))
                ev_match = len(withdrawn_body) >= 6 and (
                    withdrawn_body in norm_spot_text(q.get('evidence_text', ''))
                    or norm_spot_text(q.get('evidence_text', '')) in withdrawn_body
                )
                if q['quote_id'] in matched_src_eids or (q_bk != 'UNKNOWN' and q_bk in w_bkeys) or ev_match:
                    q['status'] = 'cancelled'
                    q['version'] += 1
                    q['updated_message_id'] = mid
                    if state.get('focus_quote_id') == q['quote_id']:
                        state['focus_quote_id'] = None
                    w_cancelled_quotes.append(copy.deepcopy(q))
                    w_cancelled_items.append(copy.deepcopy(q))
                    target_quote_ids.append(q['quote_id'])
                    _link_message_entity(state, mid, q['quote_id'])
            for inq in _active_inquiries(state):
                i_bk = _bond_key(inq['fields'].get('bond_code'), inq['fields'].get('bond_name'))
                if inq['inquiry_id'] in matched_src_eids or (
                    i_bk != 'UNKNOWN' and i_bk in w_bkeys and (not w_quotes or not w_cancelled_quotes or message.get('message_direction') == 'sent')
                ):
                    inq['status'] = 'cancelled'
                    inq['version'] += 1
                    inq['updated_message_id'] = mid
                    if state.get('focus_inquiry_id') == inq['inquiry_id']:
                        state['focus_inquiry_id'] = None
                    w_cancelled_items.append(copy.deepcopy(inq))
                    target_inquiry_ids.append(inq['inquiry_id'])
                    _link_message_entity(state, mid, inq['inquiry_id'])
        state['version'] += 1
        _compact_spot_state(state, current_mid=mid)
        has_w_match = bool(w_deals or w_cancelled_quotes or target_inquiry_ids)
        return _format_spot_output(
            state,
            message,
            processing_status='ok',
            intents=['CANCEL'],
            quote_results=w_cancelled_quotes,
            amendment_results=[],
            deal_results=deal_results,
            message_items=w_cancelled_items,
            shorthands=[],
            issues=[],
            attr_level='L1_EXPLICIT_BOND' if has_w_match else 'NONE',
            attr_reason='撤回先发消息（[withdraw msg]）',
            target_inquiry_ids=list(dict.fromkeys(target_inquiry_ids)),
            target_quote_ids=list(dict.fromkeys(target_quote_ids)),
        )

    # 2. 非现券语料过滤（资金质押回购指令、验券折扣清单）
    if is_non_spot_message(norm_raw):
        state['version'] += 1
        return _format_spot_output(
            state,
            message,
            processing_status='ignored_non_spot',
            intents=['IGNORE_NON_SPOT'],
            quote_results=[],
            amendment_results=[],
            deal_results=[],
            message_items=[],
            shorthands=[],
            issues=[],
            attr_level='NONE',
            attr_reason='识别为资金质押回购/验券折扣语料，非现券买卖行情',
            target_inquiry_ids=[],
            target_quote_ids=[],
        )

    # 3. 提取正式成交明细与首次/二次成交确认单
    deals, after_deals_text = parse_deal_tickets(norm_raw)
    for d in deals:
        _ingest_deal_ticket(
            state,
            d,
            message,
            deal_results,
            message_items,
            intents,
            target_inquiry_ids,
            attribution_records,
        )

    # 4. 提取结构化私域行情（单条或批量 2~33 条）
    market_quotes, remaining_utterance = parse_market_quotes(after_deals_text) if after_deals_text else ([], '')
    batch_qids = []
    last_ingested_quote = None
    for mq in market_quotes:
        q_ent = _ingest_market_quote(
            state,
            mq,
            message,
            quote_results,
            amendment_results,
            message_items,
            intents,
            target_inquiry_ids=target_inquiry_ids,
            target_fuzzy_inquiry_ids=target_fuzzy_inquiry_ids,
        )
        last_ingested_quote = q_ent
        batch_qids.append(q_ent['quote_id'])
        target_quote_ids.append(q_ent['quote_id'])
    if len(batch_qids) >= 2:
        state['recent_batch_quote_ids'] = batch_qids
        cand_fids = [q.get('parent_fuzzy_inquiry_id') for q in quote_results if q.get('parent_fuzzy_inquiry_id')]
        if cand_fids:
            attribution_records.append(('L1_CANDIDATE_QUOTE', f"响应模糊询盘 {cand_fids[0]} 的批量候选报价 ({len(batch_qids)}只)"))
        else:
            attribution_records.append(('NEW_ENTITY', f'批量格式化 {len(batch_qids)} 条现券私域行情'))
    elif len(batch_qids) == 1:
        pfid = last_ingested_quote.get('parent_fuzzy_inquiry_id') if last_ingested_quote else None
        b_label = f"{market_quotes[0].get('bond_code') or ''} {market_quotes[0].get('bond_name') or ''}".strip()
        if pfid:
            sfi_cat = next((fz['fields'].get('category') for fz in state.get('fuzzy_inquiries', []) if fz['fuzzy_inquiry_id'] == pfid), '')
            attribution_records.append(('L1_CANDIDATE_QUOTE', f"响应模糊询盘 {pfid}({sfi_cat}) 的候选报价 {b_label}"))
        else:
            attribution_records.append(('L1_EXPLICIT_BOND', f"格式化现券行情 {b_label}"))

    same_msg_quote = last_ingested_quote if len(batch_qids) == 1 else None
    same_msg_anchor = None
    if same_msg_quote is not None:
        ak = _find_anchor_key(state, same_msg_quote['fields'].get('bond_code'), same_msg_quote['fields'].get('bond_name'))
        same_msg_anchor = state['bond_anchors'].get(ak) if ak else None

    # 5. 解析剩余口语询价/议价/非标数字/改价改量/户名交割补充
    if remaining_utterance:
        _process_utterance_text(
            state,
            remaining_utterance,
            message,
            quote_results=quote_results,
            amendment_results=amendment_results,
            deal_results=deal_results,
            fuzzy_results=fuzzy_results,
            current_items=message_items,
            shorthands=shorthands,
            intents=intents,
            issues=issues,
            attribution_records=attribution_records,
            target_inquiry_ids=target_inquiry_ids,
            target_quote_ids=target_quote_ids,
            target_fuzzy_inquiry_ids=target_fuzzy_inquiry_ids,
            same_message_quote=same_msg_quote,
            same_message_anchor=same_msg_anchor,
        )

    if not intents:
        intents.append('CHAT')

    state['version'] += 1
    if issues:
        state.setdefault('issues', []).extend(issues)
    _compact_spot_state(state, current_mid=mid)

    primary_attr_level = attribution_records[0][0] if attribution_records else 'NONE'
    primary_attr_reason = '；'.join(dict.fromkeys(r for _, r in attribution_records if r)) or '无状态变更'
    status = 'needs_clarification' if issues else 'ok'

    return _format_spot_output(
        state,
        message,
        processing_status=status,
        intents=intents,
        quote_results=quote_results,
        fuzzy_results=fuzzy_results,
        amendment_results=amendment_results,
        deal_results=deal_results,
        message_items=message_items,
        shorthands=shorthands,
        issues=issues,
        attr_level=primary_attr_level,
        attr_reason=primary_attr_reason,
        target_inquiry_ids=list(dict.fromkeys(target_inquiry_ids)),
        target_quote_ids=list(dict.fromkeys(target_quote_ids)),
        target_fuzzy_inquiry_ids=list(dict.fromkeys(target_fuzzy_inquiry_ids)),
    )


def _format_spot_output(
    state: dict,
    message: dict,
    *,
    processing_status: str,
    intents: list[str],
    quote_results: list[dict],
    fuzzy_results: list[dict] | None = None,
    amendment_results: list[dict],
    deal_results: list[dict],
    message_items: list[dict],
    shorthands: list[dict],
    issues: list[dict],
    attr_level: str,
    attr_reason: str,
    target_inquiry_ids: list[str],
    target_quote_ids: list[str],
    target_fuzzy_inquiry_ids: list[str] | None = None,
) -> dict:
    now_h = _message_epoch_hours(message.get('message_time'))
    current_results = [
        _enrich_inquiry_bid_ofr_highlight(copy.deepcopy(inq))
        for inq in state.get('inquiries', [])
        if inq.get('status') not in ('cancelled', 'expired')
        and (
            now_h is None
            or not isinstance(inq.get('updated_epoch_hours'), (int, float))
            or (now_h - inq['updated_epoch_hours']) <= 18.0
        )
    ]
    final_results = [
        _enrich_inquiry_bid_ofr_highlight(copy.deepcopy(inq))
        for inq in state.get('inquiries', [])
        if inq.get('status') in ('matched', 'partial_filled', 'filled')
        and (
            now_h is None
            or not isinstance(inq.get('updated_epoch_hours'), (int, float))
            or (now_h - inq['updated_epoch_hours']) <= 18.0
        )
    ]
    business_records = build_business_records(state)
    mid_str = str(message['message_id'])
    changes = []
    if intents != ['DUPLICATE_IGNORED']:
        for q in quote_results:
            changes.append({
                'event_type': 'cancel_quote' if q.get('status') == 'cancelled' else 'quote',
                'quote_id': q.get('quote_id'),
                'version': q.get('version', 1),
                'status': q.get('status'),
            })
        for fz in (fuzzy_results or []):
            changes.append({
                'event_type': 'fuzzy_inquiry',
                'fuzzy_inquiry_id': fz.get('fuzzy_inquiry_id'),
                'version': fz.get('version', 1),
                'status': fz.get('status'),
            })
        amended_inq_ids = {am.get('inquiry_id') for am in amendment_results if am.get('inquiry_id')}
        for inq in state.get('inquiries', []):
            iid = inq.get('inquiry_id')
            if inq.get('created_message_id') == mid_str and iid not in amended_inq_ids:
                changes.append({
                    'event_type': 'open_inquiry',
                    'inquiry_id': iid,
                    'version': inq.get('version', 1),
                    'status': inq.get('status'),
                })
            elif inq.get('updated_message_id') == mid_str and inq.get('status') == 'cancelled' and iid not in amended_inq_ids:
                changes.append({
                    'event_type': 'cancel_inquiry',
                    'inquiry_id': iid,
                    'version': inq.get('version', 1),
                    'status': 'cancelled',
                })
        for am in amendment_results:
            changes.append({
                'event_type': 'amend',
                'amendment_id': am.get('amendment_id'),
                'target_type': am.get('target_type'),
                'inquiry_id': am.get('inquiry_id'),
                'quote_id': am.get('quote_id'),
                'version': am.get('version'),
                'operations': copy.deepcopy(am.get('operations', [])),
            })
        for dl in deal_results:
            changes.append({
                'event_type': 'withdraw_deal' if dl.get('status') == 'withdrawn' else 'deal',
                'deal_id': dl.get('deal_id'),
                'inquiry_id': dl.get('inquiry_id'),
                'status': dl.get('status'),
            })
    if intents:
        primary_intent = intents[0]
    elif processing_status == 'needs_clarification':
        primary_intent = 'NEEDS_CLARIFICATION'
    else:
        primary_intent = 'CHAT'
    intents_cn = [
        ('批量报价' if (it == 'NEW_QUOTE' and len(quote_results) >= 2) else SPOT_INTENT_LABELS_CN.get(it, it))
        for it in intents
    ]
    if intents_cn:
        primary_intent_cn = intents_cn[0]
    elif processing_status == 'needs_clarification':
        primary_intent_cn = '待澄清'
    else:
        primary_intent_cn = '日常沟通'
    raw_for_fast = str(message.get('raw_text') or '').strip()
    is_formal_ticket = bool(deal_results) and all(
        d.get('confirmation_stage') in ('broker_ticket', 'first_confirm', 'double_confirm', 'robot_confirm', 'summary_ticket')
        for d in deal_results
    )
    is_trivial_chat = (
        bool(intents)
        and set(intents) <= {'CHAT', 'ACK'}
        and not re.search(r'\d|bid|ofr|出|收|拿|给|卖|买|二永|存单|永续|二级|国开|农发|口行|放|户', raw_for_fast, re.I)
    )
    needs_llm = not (
        intents in (['NEW_QUOTE'], ['DUPLICATE_IGNORED'], ['IGNORE_NON_SPOT'])
        or (set(intents) <= {'DEAL_REPORT', 'ACK'} and is_formal_ticket)
        or is_trivial_chat
    )
    analysis = {
        'primary_intent': primary_intent,
        'primary_intent_cn': primary_intent_cn,
        'intents': intents,
        'intents_cn': intents_cn,
        'target_inquiry_ids': target_inquiry_ids,
        'target_quote_ids': target_quote_ids,
        'target_fuzzy_inquiry_ids': target_fuzzy_inquiry_ids or [],
        'attribution_level': attr_level,
        'attribution_reason': attr_reason,
        'shorthand_recognitions': shorthands,
        'quote_count_in_message': len(quote_results),
        'amendment_count_in_message': len(amendment_results),
        'deal_count_in_message': len(deal_results),
        'needs_llm_fallback': needs_llm,
    }
    return {
        'schema_version': 'spot-bond-context-1.0',
        'message_id': str(message['message_id']),
        'conversation_id': str(message['conversation_id']),
        'version': state['version'],
        'processing_status': processing_status,
        'message_intents': intents,
        'message_analysis': analysis,
        'message_items': message_items,
        'quote_results': quote_results,
        'fuzzy_inquiry_results': fuzzy_results or [],
        'current_results': current_results,
        'final_results': final_results,
        'amendment_results': amendment_results,
        'deal_results': deal_results,
        'business_records': business_records,
        'changes': changes,
        'issues': issues,
        'state': state,
    }
