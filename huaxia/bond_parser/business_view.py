"""现券业务可感知视图提取、债券代码/简称双向 ES 模糊匹配补全（100% 纯标准库，零修改冻结内核）。"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
from pathlib import Path
import re
import threading
from typing import Any

from huaxia.spot_bond_parser import (
    infer_market,
    resolve_delivery_date,
    split_code_market,
)

ROOT = Path(__file__).resolve().parents[2]

BOND_BUSINESS_COLUMNS: tuple[tuple[str, str], ...] = (
    ('intent_category', '意图分类'),
    ('sub_intent', '子意图'),
    ('bond_name', '涉及债券简称'),
    ('bond_code', '涉及债券代码'),
    ('our_direction', '我方交易方向'),
    ('our_price', '我方报价'),
    ('our_price_form', '我方报价形式'),
    ('our_volume_wan', '我方报量(万)'),
    ('counter_price', '对手方报价'),
    ('counter_price_form', '对手方报价形式'),
    ('counter_volume_wan', '对手方报量(万)'),
    ('deal_id', '成交ID'),
    ('inquiry_id', '询价ID'),
    ('deal_volume_wan', '成交量(万)'),
    ('deal_price_display', '成交价(含形式)'),
    ('counterparty_name', '对手方'),
    ('exercise_type', '行权/非行权'),
    ('settlement_date', '清算日'),
    ('settlement_form', '清算形式'),
    ('bargain_flag', '星标(bargainFlag)'),
    ('quote_divided_flag', 'P标记(quoteDividedFlag)'),
    ('oco_flag', 'OCO/打包(ocoFlag)'),
    ('private_quote', '暗盘(privateQuote)'),
    ('fast_path_label', '执行路径'),
    ('risk_flags_text', '风险标记'),
)


def round_half_up_2(val: float | int | str | None) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        d = Decimal(str(val))
        return float(d.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, TypeError):
        return None


def format_price_2d(val: float | int | None) -> float | None:
    return round_half_up_2(val)


def classify_settlement_form(settlement_raw: str | None) -> str:
    s = re.sub(r'\s+', '', str(settlement_raw or '')).upper()
    if not s:
        return ''
    if '交易所' in s:
        return '交易所竞价/固收平台'
    if s in ('+0', 'T+0', '今天+0') or s.endswith('+0'):
        return 'T+0'
    if s in ('+1', 'T+1', '今天+1', '明天+0') or s.endswith('+1'):
        return 'T+1'
    return s


def format_deal_price_display(
    yield_pct: float | int | None,
    *,
    net_price: float | int | None = None,
    full_price: float | int | None = None,
    price_form: str | None = None,
) -> tuple[str, float | None, str]:
    pf = str(price_form or '').strip()
    if pf == '全价' and full_price is not None:
        v = float(full_price)
        return '全价', v, f'全价 {v}'
    if (pf == '净价' or yield_pct is None) and net_price is not None:
        v = float(net_price)
        return '净价', v, f'净价 {v}'
    if yield_pct is not None:
        v = float(yield_pct)
        return '收益率', v, f'{v}%'
    if full_price is not None:
        v = float(full_price)
        return '全价', v, f'全价 {v}'
    return '', None, ''


def _norm_short_name(name: str | None) -> str:
    return re.sub(r'\s+|\([^()]*\)|【[^【】]*】|BC$', '', str(name or '')).strip().upper()


class BondIdentityResolver:
    """支持只给代码补简称、只给简称补代码的双向债券主数据与 ES 模糊匹配补全器。"""

    def __init__(self, *, fuzzy_service: Any | None = None, entity_index_path: Path | str | None = None) -> None:
        self.fuzzy_service = fuzzy_service
        self._code_to_name: dict[str, tuple[str, str]] = {}
        self._name_to_code: dict[str, str] = {}
        self._loaded = False
        self._lock = threading.Lock()
        self._index_path = (
            Path(entity_index_path)
            if entity_index_path
            else (ROOT / 'deploy' / 'intranet' / 'runtime' / 'entity_index.json')
        )

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        with self._lock:
            if self._loaded:
                return
            self._loaded = True
            if self._index_path.is_file():
                try:
                    raw = json.loads(self._index_path.read_text(encoding='utf-8'))
                    items = raw if isinstance(raw, list) else (raw.get('entities') or raw.get('items') or [])
                    for it in items:
                        if not isinstance(it, dict):
                            continue
                        if str(it.get('entity_type') or 'bond') not in ('bond', ''):
                            continue
                        code_raw = str(it.get('code') or it.get('bond_code') or it.get('entity_code') or '').strip()
                        name_raw = str(it.get('short_name') or it.get('name') or it.get('bond_name') or '').strip()
                        if not code_raw or not name_raw:
                            continue
                        c_clean, mkt = split_code_market(code_raw)
                        if not re.fullmatch(r'\d{4,9}', c_clean):
                            continue
                        eff_m = mkt or infer_market(c_clean)
                        full_c = f'{c_clean}.{eff_m}' if eff_m else c_clean
                        self._code_to_name.setdefault(c_clean, (name_raw, full_c))
                        nk = _norm_short_name(name_raw)
                        if nk:
                            self._name_to_code.setdefault(nk, full_c)
                except Exception:  # noqa: BLE001
                    pass

    def complete(
        self,
        bond_code: str | None,
        bond_name: str | None,
        *,
        market: str | None = None,
        state: dict[str, Any] | None = None,
    ) -> tuple[str | None, str | None]:
        """返回 (补全市场后缀后的债券代码 securityID, 补全后的债券简称 symbol)。"""
        self._ensure_loaded()
        code_str = str(bond_code or '').strip() or None
        name_str = str(bond_name or '').strip() or None
        clean_code, code_mkt = split_code_market(code_str) if code_str else ('', None)
        eff_mkt = code_mkt or (str(market).strip().upper() if market else None) or (infer_market(clean_code) if clean_code else None)
        full_code = (f'{clean_code}.{eff_mkt}' if (clean_code and eff_mkt) else (clean_code or None))

        # 1. 会话内 bond_anchors 双向记忆优先
        if isinstance(state, dict):
            for anc in (state.get('bond_anchors') or {}).values():
                if not isinstance(anc, dict):
                    continue
                ac, am = split_code_market(str(anc.get('bond_code') or ''))
                an = str(anc.get('bond_name') or '').strip()
                if clean_code and ac == clean_code and not name_str and an:
                    name_str = an
                    if not eff_mkt and (am or anc.get('market')):
                        eff_mkt = am or anc.get('market')
                        full_code = f'{clean_code}.{eff_mkt}'
                    break
                if name_str and not clean_code and an and _norm_short_name(an) == _norm_short_name(name_str) and ac:
                    clean_code = ac
                    eff_mkt = am or anc.get('market') or infer_market(ac)
                    full_code = f'{ac}.{eff_mkt}' if eff_mkt else ac
                    break

        # 2. ES 模糊匹配服务（EsFuzzyService）双向精确/模糊补全
        if self.fuzzy_service is not None and (not full_code or not name_str or (full_code and '.' not in full_code)):
            query = clean_code or name_str
            if query:
                try:
                    hit = None
                    if hasattr(self.fuzzy_service, 'lookup_best_entity'):
                        hit = self.fuzzy_service.lookup_best_entity(query, ('bond',))
                    elif hasattr(self.fuzzy_service, 'fuzzy_match'):
                        fm = self.fuzzy_service.fuzzy_match({'text': query, 'entity_types': ['bond'], 'size': 3})
                        matches = fm.get('matches') or []
                        hit = matches[0] if matches else None
                    if isinstance(hit, dict) and float(hit.get('score') or 0.0) >= 0.72:
                        hc = str(hit.get('code') or '').strip()
                        hn = str(hit.get('short_name') or hit.get('full_name') or '').strip()
                        if hc and (not full_code or '.' not in full_code):
                            cc, cm = split_code_market(hc)
                            if not clean_code or cc == clean_code:
                                em = cm or eff_mkt or infer_market(cc)
                                full_code = f'{cc}.{em}' if (cc and em) else (cc or hc)
                        if hn and not name_str:
                            name_str = hn
                except Exception:  # noqa: BLE001
                    pass

        # 3. 本地离线实体索引兜底补全
        if clean_code and not name_str and clean_code in self._code_to_name:
            name_str, full_c = self._code_to_name[clean_code]
            if not eff_mkt and '.' in full_c:
                full_code = full_c
        elif name_str and not full_code:
            nk = _norm_short_name(name_str)
            if nk in self._name_to_code:
                full_code = self._name_to_code[nk]

        return full_code, name_str


_DEFAULT_RESOLVER = BondIdentityResolver()


def complete_bond_identity(
    bond_code: str | None,
    bond_name: str | None,
    *,
    market: str | None = None,
    state: dict[str, Any] | None = None,
    fuzzy_service: Any | None = None,
) -> tuple[str | None, str | None]:
    resolver = BondIdentityResolver(fuzzy_service=fuzzy_service) if fuzzy_service is not None else _DEFAULT_RESOLVER
    return resolver.complete(bond_code, bond_name, market=market, state=state)


def _extract_price_and_form(fields: dict[str, Any], side: str) -> tuple[float | None, str | None]:
    if side == 'our':
        form = fields.get('our_price_form')
        y = fields.get('yield_pct')
    else:
        form = fields.get('counter_price_form')
        y = fields.get('counter_yield_pct')

    if form == '全价' and fields.get('full_price') is not None:
        return format_price_2d(fields.get('full_price')), '全价'
    if form == '净价' and fields.get('net_price') is not None:
        return format_price_2d(fields.get('net_price')), '净价'
    if y is not None:
        return format_price_2d(y), '收益率'
    if side == 'our' and fields.get('price_notation') == 'FULL_PRICE' and fields.get('full_price') is not None:
        return format_price_2d(fields.get('full_price')), '全价'
    if side == 'our' and fields.get('price_notation') == 'NET_PRICE' and fields.get('net_price') is not None:
        return format_price_2d(fields.get('net_price')), '净价'
    return None, None


def _format_settlement(settlement_raw: str | None, message_time: str | None = None) -> tuple[str | None, str | None]:
    if not settlement_raw:
        return None, None
    s_form = classify_settlement_form(settlement_raw)
    resolved = resolve_delivery_date(settlement_raw, message_time)
    if resolved:
        return resolved.get('delivery_date') or settlement_raw, s_form
    return str(settlement_raw).strip(), s_form


def build_bond_business_rows(
    engine_result: dict[str, Any],
    *,
    message: dict[str, Any] | None = None,
    parser_trace: dict[str, Any] | None = None,
    review_flags: list[dict[str, Any]] | None = None,
    fuzzy_service: Any | None = None,
) -> list[dict[str, Any]]:
    """将现券单轮解析结果转化为业务可感知记录列表（含 Quebee 星标/P标记/OCO/暗盘/行权字段）。"""
    msg = message or {}
    direction = str(msg.get('message_direction') or engine_result.get('message_direction') or 'received').strip().lower()
    is_sent = (direction == 'sent')
    msg_time = msg.get('message_time')
    state = engine_result.get('state') if isinstance(engine_result.get('state'), dict) else {}
    intents = list(engine_result.get('message_intents') or [])
    mid = str(msg.get('message_id') or engine_result.get('message_id') or '')

    trace = parser_trace or {}
    fast_path = bool(trace.get('fast_path', True))
    fast_label = '纯规则直出' if fast_path else '大模型辅助'

    all_flags = list(review_flags or []) + list(trace.get('risk_flags') or [])
    seen_fcodes: list[str] = []
    for fl in all_flags:
        if isinstance(fl, dict) and fl.get('code'):
            c_str = str(fl['code'])
            if fl.get('field'):
                c_str = f"{c_str}({fl['field']})"
            if c_str not in seen_fcodes:
                seen_fcodes.append(c_str)
    risk_text = '; '.join(seen_fcodes)

    rows: list[dict[str, Any]] = []

    # 1. 成交记录
    for d in engine_result.get('deal_results') or []:
        if not isinstance(d, dict):
            continue
        df = d.get('fields') or {}
        d_status = str(d.get('status') or 'confirmed')
        if d_status in ('withdrawn', 'cancelled'):
            sub = '撤销成交'
        elif int(d.get('version') or 1) > 1 or d.get('is_modified'):
            sub = '修改成交'
        else:
            sub = '新增成交'

        bcode, bname = complete_bond_identity(
            df.get('bond_code'),
            df.get('bond_name'),
            market=df.get('market'),
            state=state,
            fuzzy_service=fuzzy_service,
        )
        p_form, p_val, p_disp = format_deal_price_display(
            df.get('yield_pct'),
            net_price=df.get('net_price'),
            full_price=df.get('full_price'),
            price_form=df.get('price_form'),
        )
        s_date, s_form = _format_settlement(df.get('settlement_raw') or df.get('clearing_time'), msg_time)
        ex_type = '行权' if df.get('yield_type') == 'EXERCISE' else (df.get('exercise_flag') or '到期')
        our_dir = df.get('our_direction') or ''

        rows.append({
            'intent_category': '成交',
            'sub_intent': sub,
            'bond_name': bname or '',
            'bond_code': bcode or '',
            'our_direction': our_dir,
            'our_price': format_price_2d(p_val) if our_dir else None,
            'our_price_form': p_form if p_val is not None else '',
            'our_volume_wan': df.get('volume_wan'),
            'counter_price': format_price_2d(p_val) if p_val is not None else None,
            'counter_price_form': p_form if p_val is not None else '',
            'counter_volume_wan': df.get('volume_wan'),
            'deal_id': d.get('deal_id') or '',
            'inquiry_id': d.get('inquiry_id') or '',
            'deal_volume_wan': df.get('volume_wan'),
            'deal_price_display': p_disp,
            'counterparty_name': df.get('counterparty_name') or df.get('seller_raw') or df.get('buyer_raw') or '',
            'exercise_type': ex_type,
            'settlement_date': s_date or '',
            'settlement_form': s_form or '',
            'bargain_flag': df.get('bargain_flag', '0'),
            'quote_divided_flag': df.get('quote_divided_flag', 'N'),
            'oco_flag': df.get('oco_flag', '0'),
            'private_quote': df.get('private_quote', 'N'),
            'fast_path': fast_path,
            'fast_path_label': fast_label,
            'risk_flags': list(seen_fcodes),
            'risk_flags_text': risk_text,
        })

    # 2. 询价记录
    inqs_in_state = {str(i.get('inquiry_id')): i for i in (state.get('inquiries') or []) if isinstance(i, dict)}
    tids = list((engine_result.get('message_analysis') or {}).get('target_inquiry_ids') or [])
    inq_items: list[dict[str, Any]] = []
    seen_iids: set[str] = set()
    for tid in tids:
        if tid in inqs_in_state and tid not in seen_iids:
            inq_items.append(inqs_in_state[tid])
            seen_iids.add(tid)
    for it in engine_result.get('current_results') or []:
        if isinstance(it, dict) and it.get('inquiry_id') and not it.get('deal_id'):
            iid = str(it['inquiry_id'])
            if iid not in seen_iids and (str(it.get('updated_message_id') or '') == mid or str(it.get('created_message_id') or '') == mid):
                inq_items.append(inqs_in_state.get(iid, it))
                seen_iids.add(iid)

    has_deal_this_turn = bool(engine_result.get('deal_results'))
    for inq in inq_items:
        if has_deal_this_turn and inq.get('status') in ('filled', 'matched') and 'NEW_INQUIRY' not in intents and 'MODIFY' not in intents and 'CANCEL' not in intents:
            continue
        inf = inq.get('fields') or {}
        st_val = str(inq.get('status') or '')
        actor_lbl = '我方' if is_sent else '对方'
        if st_val == 'cancelled' or 'CANCEL' in intents:
            sub = f'{actor_lbl}撤销询价'
        elif str(inq.get('created_message_id') or '') == mid and int(inq.get('version') or 1) == 1:
            sub = f'{actor_lbl}新增询价'
        else:
            sub = f'{actor_lbl}修改询价'

        bcode, bname = complete_bond_identity(
            inf.get('bond_code'),
            inf.get('bond_name'),
            market=inf.get('market'),
            state=state,
            fuzzy_service=fuzzy_service,
        )
        our_p, our_pf = _extract_price_and_form(inf, 'our')
        cnt_p, cnt_pf = _extract_price_and_form(inf, 'counter')
        s_date, s_form = _format_settlement(inf.get('settlement_raw'), msg_time)

        rows.append({
            'intent_category': '询价',
            'sub_intent': sub,
            'bond_name': bname or '',
            'bond_code': bcode or '',
            'our_direction': inf.get('our_direction') or '',
            'our_price': our_p,
            'our_price_form': our_pf or '',
            'our_volume_wan': inf.get('volume_wan'),
            'counter_price': cnt_p,
            'counter_price_form': cnt_pf or '',
            'counter_volume_wan': inf.get('counter_volume_wan'),
            'deal_id': '',
            'inquiry_id': inq.get('inquiry_id') or '',
            'deal_volume_wan': None,
            'deal_price_display': '',
            'counterparty_name': inf.get('counterparty_institution_raw') or '',
            'exercise_type': '行权' if inf.get('yield_type') == 'EXERCISE' else '到期',
            'settlement_date': s_date or '',
            'settlement_form': s_form or '',
            'bargain_flag': inf.get('bargain_flag', '0'),
            'quote_divided_flag': inf.get('quote_divided_flag', 'N'),
            'oco_flag': inf.get('oco_flag', '0'),
            'private_quote': inf.get('private_quote', 'N'),
            'fast_path': fast_path,
            'fast_path_label': fast_label,
            'risk_flags': list(seen_fcodes),
            'risk_flags_text': risk_text,
        })

    # 3. 格式化行情记录
    for q in engine_result.get('quote_results') or []:
        if not isinstance(q, dict):
            continue
        qf = q.get('fields') or {}
        bcode, bname = complete_bond_identity(
            qf.get('bond_code'),
            qf.get('bond_name'),
            market=qf.get('market'),
            state=state,
            fuzzy_service=fuzzy_service,
        )
        q_status = str(q.get('status') or 'active')
        sub = '撤销行情' if q_status == 'cancelled' else ('我方发布行情' if is_sent else '对方发布行情')
        q_side = qf.get('quote_side')
        q_form = '净价' if (qf.get('net_price') is not None and qf.get('yield_pct') is None) else '收益率'
        bid_p = format_price_2d(qf.get('bid_yield_pct'))
        ofr_p = format_price_2d(qf.get('ofr_yield_pct'))
        single_p = format_price_2d(qf.get('net_price') if q_form == '净价' else qf.get('yield_pct'))
        if is_sent:
            our_p = single_p if single_p is not None else (ofr_p if ofr_p is not None else bid_p)
            our_v = qf.get('volume_wan') or qf.get('ofr_volume_wan') or qf.get('bid_volume_wan')
            cnt_p, cnt_v = None, None
        else:
            our_p, our_v = None, None
            cnt_p = ofr_p if ofr_p is not None else (bid_p if bid_p is not None else single_p)
            cnt_v = qf.get('ofr_volume_wan') if qf.get('ofr_volume_wan') is not None else (qf.get('bid_volume_wan') or qf.get('volume_wan'))

        rows.append({
            'intent_category': '行情',
            'sub_intent': sub,
            'bond_name': bname or '',
            'bond_code': bcode or '',
            'our_direction': (q_side if (is_sent and q_side in ('bid', 'ofr')) else ''),
            'our_price': our_p,
            'our_price_form': q_form if our_p is not None else '',
            'our_volume_wan': our_v,
            'counter_price': cnt_p,
            'counter_price_form': q_form if cnt_p is not None else '',
            'counter_volume_wan': cnt_v,
            'deal_id': '',
            'inquiry_id': '',
            'deal_volume_wan': None,
            'deal_price_display': '',
            'counterparty_name': qf.get('broker_raw') or '',
            'exercise_type': '行权' if qf.get('yield_type') == 'EXERCISE' else '到期',
            'settlement_date': qf.get('settl_date') or '',
            'settlement_form': qf.get('clear_speed') or '',
            'bargain_flag': qf.get('bargain_flag', '0'),
            'quote_divided_flag': qf.get('quote_divided_flag', 'N'),
            'oco_flag': qf.get('oco_flag', '0'),
            'private_quote': qf.get('private_quote', 'N'),
            'fast_path': fast_path,
            'fast_path_label': fast_label,
            'risk_flags': list(seen_fcodes),
            'risk_flags_text': risk_text,
        })

    return rows
