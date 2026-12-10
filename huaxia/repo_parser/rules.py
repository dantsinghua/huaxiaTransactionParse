"""确定性资金（回购）规则引擎与独立成交状态机（签发独立成交 ID `rd-...` != `i-...`）。"""
from __future__ import annotations

import copy
import dataclasses
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from huaxia.context_workflow import prepare_context

ROOT = Path(__file__).resolve().parents[2]

_ORAL_REPO_DEAL_RE = re.compile(
    r'(?:^|[,，。\s])(?:好[的滴嘞]?[,，\s]*)?(?:成交(?:了|哈|吧)?|done|发前台|前台已发|已成交|这笔定了|敲定)(?:[!！~～。\s]|$)',
    re.I,
)
_REPO_DEAL_NEG_GUARD_RE = re.compile(r'[?？]|吗|未成交|没成交|不成交|不能成交|撤回|取消|作废')
_REPO_WITHDRAW_DEAL_RE = re.compile(r'^\s*\[withdraw msg\]|(?:撤销|作废|取消)\s*成交|成交\s*(?:撤销|作废|取消)', re.I)
_SETTLEMENT_SPEED_RE = re.compile(r'(?<![0-9A-Za-z])(T\s*\+\s*[01]|明天\s*\+\s*0|今天\s*\+\s*0|\+[01])(?![0-9A-Za-z])', re.I)

_DEAL_COMPARE_KEYS: tuple[str, ...] = (
    'funding_direction',
    'tenor',
    'rate_pct',
    'amount_wan',
    'our_account_raw',
    'counterparty_account_raw',
)


def _num_same(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) < 1e-9
    return a == b


def _extract_settlement_speed(raw_text: str) -> str:
    m = _SETTLEMENT_SPEED_RE.search(raw_text or '')
    if not m:
        return 'T+0'
    tok = re.sub(r'\s+', '', m.group(1)).upper()
    if tok in ('+0', '今天+0'):
        return 'T+0'
    if tok in ('+1', '明天+0'):
        return 'T+1'
    return tok


def _alloc_repo_deal_id(state: dict[str, Any], conversation_id: str) -> str:
    seq = int(state.get('deal_seq') or 0) + 1
    state['deal_seq'] = seq
    h6 = hashlib.sha256(f'repo-deal::{conversation_id}'.encode('utf-8')).hexdigest()[:6]
    return f'rd-{h6}-{seq:04d}'


def sync_repo_deals(
    state: dict[str, Any],
    result: dict[str, Any],
    message: dict[str, Any],
    *,
    prev_deals: list[dict[str, Any]] | None = None,
    prev_deal_seq: int = 0,
) -> list[dict[str, Any]]:
    """在保持询价单 `i-...` 原生契约不变的前提下，维护独立成交账本 `state['deals']` 与本轮 `result['deal_results']`。"""
    conv_id = str(message.get('conversation_id') or state.get('conversation_id') or 'repo')
    mid = str(message.get('message_id') or '')
    raw_text = str(message.get('raw_text') or '').strip()

    deals: list[dict[str, Any]] = copy.deepcopy(prev_deals if prev_deals is not None else (state.get('deals') or []))
    if int(state.get('deal_seq') or 0) < int(prev_deal_seq):
        state['deal_seq'] = int(prev_deal_seq)
    state['deals'] = deals

    if result.get('processing_status') in ('security_blocked', 'duplicate'):
        result.setdefault('deal_results', [])
        return []

    inquiries = list(state.get('inquiries') or [])
    active_by_inq: dict[str, dict[str, Any]] = {
        str(d.get('inquiry_id')): d
        for d in deals
        if isinstance(d, dict) and d.get('inquiry_id') and d.get('status') == 'confirmed'
    }
    deal_results: list[dict[str, Any]] = []

    is_explicit_withdraw = bool(_REPO_WITHDRAW_DEAL_RE.search(raw_text))
    is_oral_deal = bool(_ORAL_REPO_DEAL_RE.search(raw_text) and not _REPO_DEAL_NEG_GUARD_RE.search(raw_text))
    speed = _extract_settlement_speed(raw_text)

    # 1. 若是显式撤回成交指令且当前无对应 cancelled 询价，直接撤回最近一笔活跃成交
    if is_explicit_withdraw and deals:
        cancelled_iids = {str(i.get('inquiry_id')) for i in inquiries if i.get('status') == 'cancelled'}
        target_d = None
        for d in reversed(deals):
            if d.get('status') == 'confirmed' and (not cancelled_iids or str(d.get('inquiry_id')) in cancelled_iids):
                target_d = d
                break
        if target_d is None:
            target_d = next((d for d in reversed(deals) if d.get('status') == 'confirmed'), None)
        if target_d is not None:
            target_d['status'] = 'withdrawn'
            target_d['version'] = int(target_d.get('version') or 1) + 1
            target_d['updated_message_id'] = mid
            active_by_inq.pop(str(target_d.get('inquiry_id')), None)
            deal_results.append(copy.deepcopy(target_d))

    # 2. 遍历询价单同步：新增成交（confirmed 六要素齐备）、修改成交、撤单联动撤销成交
    live_oral_candidates: list[dict[str, Any]] = []
    for inq in inquiries:
        if not isinstance(inq, dict):
            continue
        iid = str(inq.get('inquiry_id') or '')
        if not iid:
            continue
        st = str(inq.get('status') or 'draft')
        inf = inq.get('fields') or {}
        existing_deal = active_by_inq.get(iid)

        if st == 'cancelled':
            if existing_deal is not None:
                existing_deal['status'] = 'withdrawn'
                existing_deal['version'] = int(existing_deal.get('version') or 1) + 1
                existing_deal['updated_message_id'] = mid
                active_by_inq.pop(iid, None)
                deal_results.append(copy.deepcopy(existing_deal))
            continue

        is_amended_existing_deal = bool(
            existing_deal is not None
            and not inq.get('missing_fields')
            and set(inq.get('issues') or ()) <= {'AMENDMENT_REVIEW_REQUIRED', 'UNAPPLIED_MESSAGE_REQUIRES_REVIEW'}
        )

        if st == 'confirmed' or is_amended_existing_deal:
            col_types = inf.get('collateral_types') or []
            col_sum = '/'.join(str(x) for x in col_types if x) if isinstance(col_types, list) else ''
            f_dir = inf.get('funding_direction')
            r_dir = inf.get('huaxia_repo_direction') or ('正回购' if f_dir == '借' else ('逆回购' if f_dir == '出' else None))
            new_fields = {
                'funding_direction': f_dir,
                'huaxia_repo_direction': r_dir,
                'tenor': inf.get('tenor'),
                'rate_pct': inf.get('rate_pct'),
                'amount_wan': inf.get('amount_wan'),
                'our_account_raw': inf.get('our_account_raw'),
                'counterparty_account_raw': inf.get('counterparty_account_raw'),
                'counterparty_institution_raw': inf.get('counterparty_institution_raw') or message.get('counterparty_name'),
                'our_trader_raw': inf.get('our_trader_raw') or message.get('our_trader_name'),
                'counterparty_trader_raw': inf.get('counterparty_trader_raw'),
                'settlement_speed': (existing_deal.get('fields') or {}).get('settlement_speed') if existing_deal else speed,
                'collateral_summary': col_sum,
            }
            if existing_deal is None:
                did = _alloc_repo_deal_id(state, conv_id)
                deal_obj = {
                    'deal_id': did,
                    'inquiry_id': iid,
                    'version': 1,
                    'status': 'confirmed',
                    'is_modified': False,
                    'confirmation_stage': 'oral_done' if is_oral_deal else 'terms_confirmed',
                    'source_message_id': mid,
                    'updated_message_id': mid,
                    'message_time': message.get('message_time'),
                    'fields': new_fields,
                }
                deals.append(deal_obj)
                active_by_inq[iid] = deal_obj
                deal_results.append(copy.deepcopy(deal_obj))
            else:
                old_f = existing_deal.get('fields') or {}
                changed = any(not _num_same(old_f.get(k), new_fields.get(k)) for k in _DEAL_COMPARE_KEYS)
                if changed:
                    existing_deal['fields'] = new_fields
                    existing_deal['version'] = int(existing_deal.get('version') or 1) + 1
                    existing_deal['is_modified'] = True
                    existing_deal['updated_message_id'] = mid
                    deal_results.append(copy.deepcopy(existing_deal))
                elif is_oral_deal and existing_deal.get('confirmation_stage') != 'oral_done':
                    existing_deal['confirmation_stage'] = 'oral_done'
                    existing_deal['updated_message_id'] = mid
                    deal_results.append(copy.deepcopy(existing_deal))
        elif is_oral_deal and existing_deal is None:
            # 口头拍板：四项核心交易条件（方向、期限、金额、利率）均已具备且无活跃成交单
            if all(inf.get(k) is not None for k in ('funding_direction', 'tenor', 'amount_wan', 'rate_pct')):
                live_oral_candidates.append(inq)

    # 3. 唯一活跃询价四要素齐备且明确口头成交确认（如尚未发对手产品户时的“好，成交 / done”）
    if is_oral_deal and len(live_oral_candidates) == 1:
        inq = live_oral_candidates[0]
        iid = str(inq['inquiry_id'])
        if iid not in active_by_inq:
            inf = inq.get('fields') or {}
            f_dir = inf.get('funding_direction')
            r_dir = inf.get('huaxia_repo_direction') or ('正回购' if f_dir == '借' else ('逆回购' if f_dir == '出' else None))
            did = _alloc_repo_deal_id(state, conv_id)
            deal_obj = {
                'deal_id': did,
                'inquiry_id': iid,
                'version': 1,
                'status': 'confirmed',
                'is_modified': False,
                'confirmation_stage': 'oral_done',
                'source_message_id': mid,
                'updated_message_id': mid,
                'message_time': message.get('message_time'),
                'fields': {
                    'funding_direction': f_dir,
                    'huaxia_repo_direction': r_dir,
                    'tenor': inf.get('tenor'),
                    'rate_pct': inf.get('rate_pct'),
                    'amount_wan': inf.get('amount_wan'),
                    'our_account_raw': inf.get('our_account_raw'),
                    'counterparty_account_raw': inf.get('counterparty_account_raw'),
                    'counterparty_institution_raw': inf.get('counterparty_institution_raw') or message.get('counterparty_name'),
                    'our_trader_raw': inf.get('our_trader_raw') or message.get('our_trader_name'),
                    'counterparty_trader_raw': inf.get('counterparty_trader_raw'),
                    'settlement_speed': speed,
                    'collateral_summary': '',
                },
            }
            deals.append(deal_obj)
            deal_results.append(copy.deepcopy(deal_obj))

    result['deal_results'] = deal_results
    if deal_results:
        intents = list(result.get('message_intents') or [])
        if any(d.get('status') == 'withdrawn' for d in deal_results):
            if 'CANCEL_DEAL' not in intents and 'CANCEL' not in intents:
                intents.append('CANCEL')
        elif 'DEAL_CONFIRMED' not in intents:
            intents.append('DEAL_CONFIRMED')
        result['message_intents'] = intents
    return deal_results


@dataclasses.dataclass
class RepoRuleOutcome:
    result: dict[str, Any]
    state_before: dict[str, Any]
    state_after: dict[str, Any]
    fast_path: bool
    exec_tag: str
    fast_reason: str = ''


class RepoRuleEngine:
    """确定性资金规则引擎：支持纯规则快路径判定（fast_path）与独立成交单生成。"""

    def __init__(self, dsl_path: Path | str | None = None) -> None:
        self._dsl_path = Path(dsl_path) if dsl_path else (ROOT / 'dify' / 'huaxia-context.yml')
        self._dsl_executor = None

    def _executor(self):
        if self._dsl_executor is None:
            from huaxia.msg_receiver_service import get_or_compile_dsl_executor
            self._dsl_executor = get_or_compile_dsl_executor(self._dsl_path, domain='money_market')
        return self._dsl_executor

    def run(
        self,
        message: dict[str, Any],
        state: dict[str, Any] | None = None,
        history: list[dict[str, Any]] | None = None,
        *,
        master_data_json: str = '[]',
        ocr_output: str = '',
    ) -> RepoRuleOutcome:
        msg = copy.deepcopy(message)
        pre_state = copy.deepcopy(state) if isinstance(state, dict) else {}
        prev_deals = copy.deepcopy(pre_state.get('deals') or [])
        prev_deal_seq = int(pre_state.get('deal_seq') or 0)
        hist = list(history or [])[-16:]

        msg_json = json.dumps(msg, ensure_ascii=False)
        st_json = json.dumps(pre_state, ensure_ascii=False)
        hist_json = json.dumps(hist, ensure_ascii=False)
        raw_img = bool(msg.get('images_present', False))
        eff_ocr = str(ocr_output or msg.get('ocr_output') or '').strip()
        can_run_vision = bool(raw_img and eff_ocr)

        # 1. 先检查 prepare_context 是否命中纯确定性规则快路径（fast == 'yes'）
        prep = prepare_context(
            message_json=msg_json,
            state_json=st_json,
            history_json=hist_json,
            images_present=can_run_vision,
            master_data_json=master_data_json,
        )
        is_fast_pre = (prep.get('fast') == 'yes')

        # 2. 运行完整确定性本地 DSL 节点链（当 fast=='yes' 时直接从 pre 返回，否则执行 grounded 本地规则归约）
        dsl_exec = self._executor()
        res, dsl_tag = dsl_exec.execute_money_market(
            msg,
            pre_state or None,
            hist,
            master_data_json=master_data_json,
            images_present=raw_img,
            ocr_output=eff_ocr,
        )
        st_after = res.get('state') if isinstance(res.get('state'), dict) else {}

        # 3. 同步独立资金成交单（rd-... != i-...）
        sync_repo_deals(
            st_after,
            res,
            msg,
            prev_deals=prev_deals,
            prev_deal_seq=prev_deal_seq,
        )
        res['state'] = st_after

        # 4. 判定是否真正需要大模型介入：
        #    - pre 节点已标记 fast=='yes'（安全拦截、撤回、对券清单、明确报价/改价/确认/日常寒暄） -> fast_path=True
        #    - 虽未走 pre 极速分支，但 grounded 本地规则已确定性产出 quote/inquiry/collateral 变更且无待澄清异常、非无文本图片 -> fast_path=True
        has_untranscribed_image = bool(raw_img and not eff_ocr)
        grounded_resolved = bool(
            res.get('processing_status') == 'ok'
            and not has_untranscribed_image
            and (res.get('changes') or res.get('quote_results') or res.get('collateral_results') or res.get('deal_results'))
        )
        fast_path = bool(is_fast_pre or grounded_resolved)
        fast_reason = 'PRE_FAST_RULE' if is_fast_pre else ('GROUNDED_RULE_RESOLVED' if grounded_resolved else 'NEEDS_LLM_ASSIST')

        return RepoRuleOutcome(
            result=res,
            state_before=pre_state,
            state_after=st_after,
            fast_path=fast_path,
            exec_tag=dsl_tag,
            fast_reason=fast_reason,
        )
