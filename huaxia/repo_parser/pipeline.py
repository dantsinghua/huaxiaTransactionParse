"""repo_parser 主流水线：规则优先快路径、可选大模型辅助与规则/模型冲突风险标记仲裁。"""
from __future__ import annotations

import copy
import math
import os
import threading
import time
from typing import Any, Callable, Mapping

from huaxia.context_engine import CORE_FIELDS, _amounts, _rates, _source_tenors

from .business_view import build_repo_business_rows
from .contracts import (
    RepoParseRequest,
    RepoParseResponse,
    RepoParserError,
    parse_repo_request,
)
from .rules import RepoRuleEngine, RepoRuleOutcome, _num_same, sync_repo_deals


def _env_bool(env: Mapping[str, Any], key: str, default: bool) -> bool:
    raw = env.get(key)
    if raw is None:
        return default
    return str(raw).strip().lower() in ('1', 'true', 'yes', 'on')


class RepoPipeline:
    """无状态资金（回购）解析流水线：跨会话并发安全，同会话状态由调用方或 msg_receiver 串行推进。"""

    def __init__(
        self,
        *,
        rule_engine: RepoRuleEngine | None = None,
        llm_client: Any | None = None,
        llm_enabled: bool = True,
        policy_mode: str = 'off',
        llm_policy: str | None = None,
        max_inflight: int = 32,
        driver_mode: str = 'embedded',
    ) -> None:
        self.rule_engine = rule_engine or RepoRuleEngine()
        self.llm_client = llm_client
        self.llm_enabled = bool(llm_enabled)
        eff_p = llm_policy if llm_policy is not None else policy_mode
        self.policy_mode = eff_p if eff_p in ('off', 'shadow', 'assist') else 'off'
        self.driver_mode = driver_mode
        self._inflight_sem = threading.BoundedSemaphore(max(1, int(max_inflight)))
        self._policy_lock = threading.RLock()

    @classmethod
    def from_env(cls, env: Mapping[str, Any] | None = None, *, llm_client: Any | None = None, driver_mode: str = 'embedded') -> 'RepoPipeline':
        e = env if env is not None else os.environ
        llm_en = _env_bool(e, 'LLM_ENABLED', True) and _env_bool(e, 'REPO_PARSER_LLM_ENABLED', True)
        pmode = str(e.get('REPO_PARSER_POLICY_MODE') or ('assist' if llm_client is not None else 'off')).strip().lower()
        if pmode not in ('off', 'shadow', 'assist'):
            pmode = 'off'
        max_inf = max(1, int(e.get('REPO_PARSER_MAX_INFLIGHT') or 32))
        if llm_client is None and llm_en:
            base_url = str(e.get('DIFY_MONEY_BASE_URL') or '').strip()
            api_key = str(e.get('DIFY_MONEY_API_KEY') or '').strip()
            if base_url and api_key:
                from huaxia.msg_receiver_service import LiveDify118Client
                llm_client = LiveDify118Client(
                    base_url,
                    api_key,
                    workflow_name=str(e.get('DIFY_MONEY_WORKFLOW_NAME') or '华夏资金上下文识别').strip(),
                    timeout=int(e.get('DIFY_MONEY_TIMEOUT_SECONDS') or 60),
                )
        return cls(
            llm_client=llm_client,
            llm_enabled=llm_en,
            policy_mode=pmode,
            max_inflight=max_inf,
            driver_mode=driver_mode,
        )

    def set_policy(self, *, llm_enabled: bool | None = None, policy_mode: str | None = None) -> dict[str, Any]:
        with self._policy_lock:
            if llm_enabled is not None:
                self.llm_enabled = bool(llm_enabled)
            if policy_mode in ('off', 'shadow', 'assist'):
                self.policy_mode = str(policy_mode)
            return {'llm_enabled': self.llm_enabled, 'policy_mode': self.policy_mode}

    def health_snapshot(self) -> dict[str, Any]:
        with self._policy_lock:
            return {
                'status': 'ok',
                'service': 'repo_parser',
                'schema_version': 'repo-parser-1.0',
                'driver': self.driver_mode,
                'llm_enabled': self.llm_enabled,
                'policy_mode': self.policy_mode,
                'llm_configured': self.llm_client is not None,
            }

    def _effective_mode(self, req: RepoParseRequest) -> tuple[bool, str]:
        with self._policy_lock:
            eff_llm = self.llm_enabled if req.options.llm_enabled is None else (self.llm_enabled and bool(req.options.llm_enabled))
            base_mode = self.policy_mode
        req_mode = req.options.policy_mode
        rank = {'off': 0, 'shadow': 1, 'assist': 2}
        eff_mode = base_mode if req_mode is None else (req_mode if rank.get(req_mode, 0) <= rank.get(base_mode, 0) else base_mode)
        if not eff_llm or self.llm_client is None:
            return False, 'off'
        return True, eff_mode

    def _arbitrate_llm_result(
        self,
        msg: dict[str, Any],
        rule_out: RepoRuleOutcome,
        llm_parsed: dict[str, Any],
        *,
        policy_mode: str,
    ) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None]:
        """对大模型候选输出执行原文证据与值域门禁，检测与规则槽位的冲突并生成风险标记。"""
        base_res = copy.deepcopy(rule_out.result)
        base_state = copy.deepcopy(rule_out.state_after)
        base_res['state'] = base_state
        decisions: list[dict[str, Any]] = []
        risk_flags: list[dict[str, Any]] = []

        raw_txt = str(msg.get('raw_text') or '')
        text_rates = set(_rates(raw_txt))
        text_amounts = set(_amounts(raw_txt))
        text_tenors = set(_source_tenors(raw_txt))

        llm_inqs = list(((llm_parsed.get('state') or {}).get('inquiries')) or llm_parsed.get('current_results') or [])
        if not llm_inqs and isinstance(llm_parsed.get('events'), list):
            for ev in llm_parsed['events']:
                if isinstance(ev, dict):
                    ef = dict(ev.get('fields') or {})
                    for k in CORE_FIELDS:
                        if k in ev and k not in ef:
                            ef[k] = ev[k]
                    if ef:
                        llm_inqs.append({
                            'inquiry_id': ev.get('target_inquiry_id') or ev.get('target_id') or '',
                            'fields': ef,
                        })
        rule_inqs = list(base_state.get('inquiries') or [])
        rule_by_id = {str(i.get('inquiry_id')): i for i in rule_inqs if isinstance(i, dict) and i.get('inquiry_id')}

        mutated = False
        shadow_state = copy.deepcopy(base_state)
        shadow_by_id = {str(i.get('inquiry_id')): i for i in (shadow_state.get('inquiries') or []) if isinstance(i, dict) and i.get('inquiry_id')}

        for l_idx, l_inq in enumerate(llm_inqs):
            if not isinstance(l_inq, dict):
                continue
            lf = l_inq.get('fields') if isinstance(l_inq.get('fields'), dict) else l_inq
            lid = str(l_inq.get('inquiry_id') or '')
            target_inq = rule_by_id.get(lid) if lid in rule_by_id else (rule_inqs[l_idx] if l_idx < len(rule_inqs) else None)
            if target_inq is None:
                continue
            tref = str(target_inq.get('inquiry_id'))
            rf = target_inq.setdefault('fields', {})

            for field in CORE_FIELDS:
                l_val = lf.get(field)
                r_val = rf.get(field)
                if l_val is None or l_val == '':
                    continue
                if _num_same(r_val, l_val):
                    continue

                # G1: 规则已确定非空槽位永远只读；大模型给出不同值时保留规则值并打 LLM_DISAGREE 风险标记
                if r_val is not None and r_val != '':
                    decisions.append({
                        'field': field,
                        'target_ref': tref,
                        'rule_value': r_val,
                        'llm_value': l_val,
                        'final_value': r_val,
                        'accepted': False,
                        'applied': False,
                        'reject_code': 'G1_RULE_FIELD_READONLY',
                    })
                    risk_flags.append({
                        'code': 'LLM_DISAGREE',
                        'field': field,
                        'target_ref': tref,
                        'rule_value': r_val,
                        'suspected_value': l_val,
                        'evidence': raw_txt[:120],
                        'reason': f'资金大模型提议 {field}={l_val!r} 与确定性规则结果 {r_val!r} 冲突，已保留规则值',
                        'confidence': 0.9,
                        'source': 'repo-llm',
                    })
                    continue

                # G3/G4: 空槽位补全必须在原文中有据可查且处于合法金融区间
                grounded_ok = True
                reject_reason = ''
                if field == 'rate_pct':
                    if not isinstance(l_val, (int, float)) or not math.isfinite(float(l_val)) or not (0.05 <= float(l_val) <= 20.0):
                        grounded_ok, reject_reason = False, 'G4_RATE_OUT_OF_RANGE'
                    elif text_rates and not any(abs(float(l_val) - x) < 1e-6 for x in text_rates):
                        grounded_ok, reject_reason = False, 'G3_RATE_NOT_GROUNDED'
                    elif not text_rates:
                        grounded_ok, reject_reason = False, 'G3_NO_RATE_EVIDENCE'
                elif field == 'amount_wan':
                    if not isinstance(l_val, (int, float)) or not math.isfinite(float(l_val)) or not (10.0 <= float(l_val) <= 50_000_000.0):
                        grounded_ok, reject_reason = False, 'G4_AMOUNT_OUT_OF_RANGE'
                    elif text_amounts and not any(abs(float(l_val) - x) < 1e-6 for x in text_amounts):
                        grounded_ok, reject_reason = False, 'G3_AMOUNT_NOT_GROUNDED'
                    elif not text_amounts:
                        grounded_ok, reject_reason = False, 'G3_NO_AMOUNT_EVIDENCE'
                elif field == 'tenor':
                    if l_val not in text_tenors:
                        grounded_ok, reject_reason = False, 'G3_TENOR_NOT_GROUNDED'
                elif field == 'funding_direction':
                    if l_val not in ('借', '出') or not any(tok in raw_txt for tok in ('借', '出', '融入', '融出', '正回购', '逆回购')):
                        grounded_ok, reject_reason = False, 'G3_DIRECTION_NOT_GROUNDED'
                elif field in ('our_account_raw', 'counterparty_account_raw'):
                    if not isinstance(l_val, str) or l_val.strip() not in raw_txt:
                        grounded_ok, reject_reason = False, 'G4_ACCOUNT_NOT_VERBATIM'

                if not grounded_ok:
                    decisions.append({
                        'field': field,
                        'target_ref': tref,
                        'rule_value': r_val,
                        'llm_value': l_val,
                        'final_value': r_val,
                        'accepted': False,
                        'applied': False,
                        'reject_code': reject_reason,
                    })
                    risk_flags.append({
                        'code': f'RISK_RULE_LLM_CONFLICT:{reject_reason}',
                        'field': field,
                        'target_ref': tref,
                        'rule_value': r_val,
                        'suspected_value': l_val,
                        'evidence': raw_txt[:120],
                        'reason': f'资金大模型提议 {field}={l_val!r} 未通过规则证据校验（{reject_reason}）',
                        'confidence': 0.85,
                        'source': 'repo-llm',
                    })
                    continue

                will_apply = (policy_mode == 'assist')
                decisions.append({
                    'field': field,
                    'target_ref': tref,
                    'rule_value': None,
                    'llm_value': l_val,
                    'final_value': l_val if will_apply else None,
                    'accepted': True,
                    'applied': will_apply,
                    'reject_code': None,
                })
                if tref in shadow_by_id:
                    sf = shadow_by_id[tref].setdefault('fields', {})
                    sf[field] = l_val
                    if field == 'funding_direction':
                        sf['huaxia_repo_direction'] = '正回购' if l_val == '借' else '逆回购'
                if will_apply:
                    rf[field] = l_val
                    if field == 'funding_direction':
                        rf['huaxia_repo_direction'] = '正回购' if l_val == '借' else '逆回购'
                    missing = [k for k in CORE_FIELDS if not rf.get(k)]
                    target_inq['missing_fields'] = missing
                    if not missing and not target_inq.get('issues'):
                        target_inq['status'] = 'confirmed'
                    mutated = True

        if mutated:
            base_res['current_results'] = copy.deepcopy(base_state.get('inquiries') or [])
            base_res['final_results'] = [copy.deepcopy(i) for i in base_res['current_results'] if i.get('status') == 'confirmed']
            sync_repo_deals(
                base_state,
                base_res,
                msg,
                prev_deals=copy.deepcopy(rule_out.state_before.get('deals') or []),
                prev_deal_seq=int(rule_out.state_before.get('deal_seq') or 0),
            )
            base_res['state'] = base_state

        shadow_res = None
        if policy_mode == 'shadow' and any(d.get('accepted') for d in decisions):
            shadow_res = copy.deepcopy(base_res)
            shadow_res['state'] = shadow_state
            shadow_res['current_results'] = copy.deepcopy(shadow_state.get('inquiries') or [])

        return base_res, base_state, decisions, risk_flags, shadow_res

    def parse(self, req_or_payload: RepoParseRequest | dict[str, Any], *, driver_override: str | None = None) -> RepoParseResponse:
        req = parse_repo_request(req_or_payload)
        if not self._inflight_sem.acquire(blocking=False):
            raise RepoParserError('PARSER_BUSY', 'repo_parser inflight limit reached', status=429)

        t0 = time.perf_counter()
        try:
            driver = driver_override or self.driver_mode
            t_rule0 = time.perf_counter()
            rule_out = self.rule_engine.run(
                req.message,
                req.state,
                req.history,
                master_data_json=req.options.master_data_json,
            )
            rule_ms = (time.perf_counter() - t_rule0) * 1000.0

            eff_llm, eff_mode = self._effective_mode(req)
            final_res = copy.deepcopy(rule_out.result)
            final_state = copy.deepcopy(rule_out.state_after)
            final_res['state'] = final_state

            llm_calls: list[dict[str, Any]] = []
            decisions: list[dict[str, Any]] = []
            risk_flags: list[dict[str, Any]] = []
            fallbacks: list[str] = []
            shadow_res: dict[str, Any] | None = None
            llm_ms = 0.0
            merge_ms = 0.0

            should_invoke_llm = (not rule_out.fast_path) or bool(req.options.force_llm)
            if should_invoke_llm and eff_llm and eff_mode in ('shadow', 'assist') and self.llm_client is not None:
                t_llm0 = time.perf_counter()
                try:
                    if callable(self.llm_client) and not hasattr(self.llm_client, 'parse'):
                        llm_parsed = self.llm_client(req.message, rule_out.state_before, req.history)
                        run_id = 'callable-repo-llm'
                    else:
                        llm_parsed, proof = self.llm_client.parse(req.message, rule_out.state_before, req.history[-16:])
                        run_id = str((proof or {}).get('workflow_run_id') or 'dify-repo-llm')
                    llm_ms = (time.perf_counter() - t_llm0) * 1000.0
                    llm_calls.append({'flow': 'REPO-LLM', 'status': 'ok', 'run_id': run_id, 'latency_ms': round(llm_ms, 2)})

                    t_mrg0 = time.perf_counter()
                    final_res, final_state, decisions, risk_flags, shadow_res = self._arbitrate_llm_result(
                        req.message,
                        rule_out,
                        llm_parsed if isinstance(llm_parsed, dict) else {},
                        policy_mode=eff_mode,
                    )
                    merge_ms = (time.perf_counter() - t_mrg0) * 1000.0
                except Exception as exc:  # noqa: BLE001
                    llm_ms = (time.perf_counter() - t_llm0) * 1000.0
                    llm_calls.append({
                        'flow': 'REPO-LLM',
                        'status': 'error',
                        'error': f'{type(exc).__name__}:{exc}',
                        'latency_ms': round(llm_ms, 2),
                    })
                    fallbacks.append(f'REPO-LLM:{type(exc).__name__}')

            total_ms = (time.perf_counter() - t0) * 1000.0
            trace: dict[str, Any] = {
                'rule_version': 'repo-rules-2.0',
                'driver': driver,
                'fast_path': bool(rule_out.fast_path and not llm_calls),
                'fast_reason': rule_out.fast_reason,
                'policy': {'repo_llm': eff_mode},
                'llm_calls': llm_calls,
                'decisions': decisions,
                'fallbacks': fallbacks,
                'risk_flags': list(risk_flags),
                'timings_ms': {
                    'rule': round(rule_ms, 3),
                    'llm': round(llm_ms, 3),
                    'merge': round(merge_ms, 3),
                    'total': round(total_ms, 3),
                },
            }
            if shadow_res is not None and req.options.trace_level == 'full':
                trace['shadow_result'] = shadow_res

            b_rows = build_repo_business_rows(
                final_res,
                message=req.message,
                parser_trace=trace,
                review_flags=risk_flags,
            )
            return RepoParseResponse(
                result=final_res,
                state=final_state,
                parser_trace=trace,
                review_flags=risk_flags,
                review_pending=False,
                business_rows=b_rows,
            )
        finally:
            self._inflight_sem.release()

    def close(self) -> None:
        pass


def parse_repo_payload(payload: dict[str, Any] | RepoParseRequest, *, pipeline: RepoPipeline | None = None) -> RepoParseResponse:
    pipe = pipeline or RepoPipeline.from_env()
    return pipe.parse(payload)
