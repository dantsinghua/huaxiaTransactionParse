"""repo_parser 模糊匹配与上下文 NLP 实体识别集成层（纯标准库）。

核心职责：
1. 在 `repo_parser` 解析动作内直接调用加固后的 `EsFuzzyService.fuzzy_match` 与 `resolve_corpus_entities` 接口；
2. 识别回购消息中的四类核心主数据实体：产品户（product）、资管计划（plan）、机构（institution）、债券（bond）；
3. 支持口语多指向与句法归属解析（例如 `<机构>的<产品>`、`不给<甲>了，出给<乙>的<丙>`、缺失前缀产品简称、同音字及 ABS 优先级分层）；
4. 对规则引擎未能覆盖的非标简称/缺失前缀产品户/对手户/押券，在确定性方向线索下补全空槽位，绝不覆盖已有确定性规则槽位。
"""
from __future__ import annotations

import copy
import re
from typing import Any

from huaxia.context_engine import CORE_FIELDS
from huaxia.es_sync_fuzzy import EsFuzzyService
from huaxia.repo_parser.rules import sync_repo_deals
from huaxia.spot_bond_parser import split_code_market

_NEGATED_PREFIX_RE = re.compile(r'(?:不给|不出给|不借给|不发给|不发|不用|不是|取消|撤回)\s*(?:[\u4e00-\u9fffA-Za-z0-9\-]{0,12}的)?\s*$')
_RECEIVER_PREFIX_RE = re.compile(
    r'(?:(?<!不)发给|(?<!不)发|(?<!不)出给|(?<!不)借给|(?<!不)融给|(?<!不)给|对手户\s*[:：]?|对方户\s*[:：]?|收款户\s*[:：]?)'
    r'\s*(?:[\u4e00-\u9fffA-Za-z0-9\-]{1,16}的)?\s*$'
)
_OUR_EXPLICIT_PREFIX_RE = re.compile(r'(?:本方户|我方户|本方账户|我方账户|借入户|借出户|账户)\s*[:：]?\s*(?:[\u4e00-\u9fffA-Za-z0-9\-]{1,16}的)?\s*$')
_ACTION_FOLLOW_RE = re.compile(r'^\s*[，,]?\s*(?:借|出|融入|融出|正回购|逆回购|押|质押)')
_COLLATERAL_PREFIX_RE = re.compile(r'(?:押券|质押券|押|质押|担保券|对券|验券)\s*[:：]?\s*[^，,。；;\n]{0,24}$')


def _classify_repo_entity_role(raw_text: str, match: dict[str, Any], *, message_direction: str) -> str:
    start = int(match.get('start') or 0)
    end = int(match.get('end') or 0)
    etype = str(match.get('entity_type') or '')
    before_clause = re.split(r'[，,。；;\n]', raw_text[:start])[-1]
    after_slice = raw_text[end : end + 16]

    if _NEGATED_PREFIX_RE.search(before_clause):
        return 'excluded_target'

    if etype == 'bond':
        if _COLLATERAL_PREFIX_RE.search(before_clause):
            return 'collateral_bond'
        return 'mentioned_bond'

    is_sent = (str(message_direction or 'sent').strip().lower() == 'sent')

    if etype in ('product', 'plan'):
        if _OUR_EXPLICIT_PREFIX_RE.search(before_clause):
            return 'our_account' if is_sent else 'counterparty_account'
        if _RECEIVER_PREFIX_RE.search(before_clause):
            return 'counterparty_account' if is_sent else 'our_account'
        if _ACTION_FOLLOW_RE.search(after_slice):
            return 'our_account' if is_sent else 'counterparty_account'
        return 'account_candidate'

    if etype == 'institution':
        # 检查紧跟 `的<产品>` 结构：该机构是后方产品/资管计划的管理人或所属机构
        if after_slice.startswith('的'):
            if _RECEIVER_PREFIX_RE.search(before_clause):
                return 'counterparty_institution' if is_sent else 'our_institution'
            if _OUR_EXPLICIT_PREFIX_RE.search(before_clause):
                return 'our_institution' if is_sent else 'counterparty_institution'
            return 'account_manager_institution'
        if _RECEIVER_PREFIX_RE.search(before_clause):
            return 'counterparty_institution' if is_sent else 'our_institution'
        return 'mentioned_institution'

    return 'mentioned'


def enrich_repo_result_with_fuzzy_entities(
    engine_result: dict[str, Any],
    *,
    message: dict[str, Any],
    fuzzy_service: EsFuzzyService,
    prev_deals: list[dict[str, Any]] | None = None,
    prev_deal_seq: int = 0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """在 `repo_parser` 解析动作内运行加固后的模糊匹配接口，识别产品户、资管计划、机构、债券并同步结果。"""
    res = copy.deepcopy(engine_result)
    if res.get('processing_status') == 'security_blocked':
        empty_es = {
            'domain': 'money_market',
            'items': [],
            'grouped': {'institution': [], 'bond': [], 'plan': [], 'product': []},
            'our_account_entity': None,
            'counterparty_account_entity': None,
            'counterparty_institution_entity': None,
            'collateral_entities': {},
            'bond_lookup': {},
        }
        res['es_entity_recognitions'] = {k: v for k, v in empty_es.items() if k != 'bond_lookup'}
        res['fuzzy_entity_recognitions'] = {
            'protocol': 'huaxia.entity-fuzzy.v1',
            'matches': [],
            'products': [],
            'plans': [],
            'institutions': [],
            'bonds': [],
        }
        return res, empty_es

    raw_text = str(message.get('raw_text') or '').strip()
    msg_dir = str(message.get('message_direction') or 'sent').strip().lower()

    # 1. 直接调用加固后的模糊匹配主接口 fuzzy_match（覆盖机构谱系、缺失前缀产品、同音字、ABS 分层与多指向句法归属）
    fuzzy_resp: dict[str, Any] = {'protocol': 'huaxia.entity-fuzzy.v1', 'matches': [], 'grouped_matches': {}}
    if raw_text:
        try:
            fuzzy_resp = fuzzy_service.fuzzy_match({
                'text': raw_text,
                'entity_types': ['institution', 'bond', 'plan', 'product'],
                'size': 40,
            })
        except Exception:  # noqa: BLE001
            fuzzy_resp = {'protocol': 'huaxia.entity-fuzzy.v1', 'matches': [], 'grouped_matches': {}}

    annotated_matches: list[dict[str, Any]] = []
    products: list[dict[str, Any]] = []
    plans: list[dict[str, Any]] = []
    institutions: list[dict[str, Any]] = []
    bonds: list[dict[str, Any]] = []

    for m in fuzzy_resp.get('matches') or []:
        if not isinstance(m, dict):
            continue
        item = copy.deepcopy(m)
        role = _classify_repo_entity_role(raw_text, item, message_direction=msg_dir)
        item['repo_role'] = role
        annotated_matches.append(item)
        et = item.get('entity_type')
        if et == 'product':
            products.append(item)
        elif et == 'plan':
            plans.append(item)
        elif et == 'institution':
            institutions.append(item)
        elif et == 'bond':
            bonds.append(item)

    # 2. 对当前活跃询价中规则未捕获的空账户/对手机构/押券槽位，利用非否定模糊匹配角色安全回填（绝不覆盖已有非空规则值）
    state = res.get('state') if isinstance(res.get('state'), dict) else {}
    mid = str(message.get('message_id') or '')
    slot_backfilled = False

    active_accounts = [x for x in annotated_matches if x.get('entity_type') in ('product', 'plan') and x.get('repo_role') != 'excluded_target']
    our_acc_cand = next((x for x in active_accounts if x.get('repo_role') == 'our_account'), None)
    cp_acc_cand = next((x for x in active_accounts if x.get('repo_role') == 'counterparty_account'), None)
    if our_acc_cand is None and cp_acc_cand is None and len(active_accounts) == 1:
        only_acc = active_accounts[0]
        if only_acc.get('repo_role') == 'account_candidate':
            if msg_dir == 'sent':
                our_acc_cand = only_acc
            else:
                cp_acc_cand = only_acc

    cp_inst_cand = None
    for role_prio in ('counterparty_institution', 'account_manager_institution', 'mentioned_institution'):
        cp_inst_cand = next(
            (x for x in institutions if x.get('repo_role') == role_prio),
            None,
        )
        if cp_inst_cand is not None:
            break

    def _display_entity_name(ent: dict[str, Any]) -> str:
        return str(ent.get('short_name') or ent.get('full_name') or ent.get('text') or '').strip()

    def _backfill_inquiry(inq: dict[str, Any]) -> bool:
        changed = False
        if inq.get('status') == 'cancelled':
            return False
        touched = (
            str(inq.get('updated_message_id') or '') == mid
            or str(inq.get('created_message_id') or '') == mid
        )
        if not touched:
            return False
        inf = inq.setdefault('fields', {})
        if not inf.get('our_account_raw') and our_acc_cand is not None:
            val = _display_entity_name(our_acc_cand)
            if val:
                inf['our_account_raw'] = val
                changed = True
        if not inf.get('counterparty_account_raw') and cp_acc_cand is not None:
            val = _display_entity_name(cp_acc_cand)
            if val:
                inf['counterparty_account_raw'] = val
                changed = True
        if not inf.get('counterparty_institution_raw') and cp_inst_cand is not None:
            val = _display_entity_name(cp_inst_cand)
            if val:
                inf['counterparty_institution_raw'] = val
                changed = True
        if changed:
            missing = [k for k in CORE_FIELDS if not inf.get(k)]
            inq['missing_fields'] = missing
            if not missing and not inq.get('issues') and inq.get('status') == 'draft':
                inq['status'] = 'confirmed'
        return changed

    for inq in state.get('inquiries') or []:
        if isinstance(inq, dict) and _backfill_inquiry(inq):
            slot_backfilled = True

    # 若文本明确带“押/质押”且识别到标准债券但 collateral_results 为空，补充结构化押券识别项
    col_bonds = [b for b in bonds if b.get('repo_role') == 'collateral_bond']
    if col_bonds and not res.get('collateral_results'):
        bond_items = []
        for cb in col_bonds:
            c_clean, mkt = split_code_market(str(cb.get('code') or ''))
            bond_items.append({
                'bond_code': c_clean or str(cb.get('code') or ''),
                'market': mkt or '',
                'bond_name_raw': str(cb.get('short_name') or cb.get('full_name') or cb.get('text') or ''),
                'eligibility': '可押',
            })
        res['collateral_results'] = [{
            'kind': 'COLLATERAL_FUZZY_RECOGNIZED',
            'source_message_id': mid,
            'bond_items': bond_items,
        }]

    if slot_backfilled:
        res['current_results'] = copy.deepcopy(state.get('inquiries') or [])
        res['final_results'] = [copy.deepcopy(i) for i in res['current_results'] if i.get('status') == 'confirmed']
        sync_repo_deals(
            state,
            res,
            message,
            prev_deals=prev_deals,
            prev_deal_seq=prev_deal_seq,
        )
        res['state'] = state

    # 3. 运行语料槽位与全文融合实体绑定（复用本轮已计算的 fuzzy_resp，避免重复全句检索，保持与 UI 视图 `es_entities` 100% 兼容）
    es_resolved = fuzzy_service.resolve_corpus_entities(
        'money_market',
        message,
        res,
        precomputed_fuzzy=fuzzy_resp,
    )
    slots = es_resolved.setdefault('slots', {})

    # 若槽位级 lookup 因缺失前缀/同音字未命中，优先采用本轮句法消歧后的精准匹配实体补齐
    if slots.get('our_account') is None and our_acc_cand is not None:
        slots['our_account'] = copy.deepcopy(our_acc_cand)
    if slots.get('counterparty_account') is None and cp_acc_cand is not None:
        slots['counterparty_account'] = copy.deepcopy(cp_acc_cand)
    if slots.get('counterparty_institution') is None and cp_inst_cand is not None:
        slots['counterparty_institution'] = copy.deepcopy(cp_inst_cand)

    es_resolved['our_account_entity'] = slots.get('our_account')
    es_resolved['counterparty_account_entity'] = slots.get('counterparty_account')
    es_resolved['counterparty_institution_entity'] = slots.get('counterparty_institution')

    # 将句法消歧识别到的实体并入 es_resolved['items'] 与 grouped（按 entity_id 去重）
    existing_eids = {str(it.get('entity_id') or '') for it in (es_resolved.get('items') or []) if isinstance(it, dict)}
    for m in annotated_matches:
        eid = str(m.get('entity_id') or '')
        if eid and eid not in existing_eids:
            existing_eids.add(eid)
            es_resolved.setdefault('items', []).append(copy.deepcopy(m))
            et = str(m.get('entity_type') or '')
            if et in ('institution', 'bond', 'plan', 'product'):
                es_resolved.setdefault('grouped', {}).setdefault(et, []).append(copy.deepcopy(m))

    res['es_entity_recognitions'] = {k: v for k, v in es_resolved.items() if k != 'bond_lookup'}
    res['fuzzy_entity_recognitions'] = {
        'protocol': fuzzy_resp.get('protocol', 'huaxia.entity-fuzzy.v1'),
        'matches': annotated_matches,
        'products': products,
        'plans': plans,
        'institutions': institutions,
        'bonds': bonds,
        'our_account_entity': es_resolved.get('our_account_entity'),
        'counterparty_account_entity': es_resolved.get('counterparty_account_entity'),
        'counterparty_institution_entity': es_resolved.get('counterparty_institution_entity'),
    }
    return res, es_resolved
