"""bond_parser 现券解析主流水线：在解析动作内一次性完成现券识别、Quebee 规则字段提取、ES 模糊补全与三套 MQ 报文构造。"""
from __future__ import annotations

import copy
import dataclasses
import os
from pathlib import Path
import threading
import time
import urllib.error
from typing import Any, Mapping

from huaxia.bond_parser.business_view import build_bond_business_rows
from huaxia.bond_parser.quebee import (
    build_quebee_mq_messages,
    enrich_spot_result_with_quebee_fields,
)
from huaxia.es_sync_fuzzy import EsFuzzyService

ROOT = Path(__file__).resolve().parents[2]
BOND_PARSER_SCHEMA_VERSION = 'bond-parser-2.0-quebee'


class BondParserError(Exception):
    def __init__(self, code: str, message: str = '', *, status: int = 422) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status = int(status)

    def to_dict(self) -> dict[str, Any]:
        return {'error': {'code': self.code, 'message': self.message}}


@dataclasses.dataclass
class BondParseResponse:
    result: dict[str, Any]
    state: dict[str, Any]
    mq_messages: list[dict[str, Any]]
    business_rows: list[dict[str, Any]]
    es_resolved: dict[str, Any]
    parser_trace: dict[str, Any]
    exec_tag: str
    review_flags: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    schema_version: str = BOND_PARSER_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        public_res = {k: v for k, v in self.result.items() if k != 'state'}
        return {
            'schema_version': self.schema_version,
            'exec_tag': self.exec_tag,
            'result': public_res,
            'state': self.state,
            'mq_messages': copy.deepcopy(self.mq_messages),
            'business_rows': list(self.business_rows),
            'es_resolved': copy.deepcopy(self.es_resolved),
            'parser_trace': dict(self.parser_trace),
            'review_flags': list(self.review_flags),
        }


def _default_fuzzy_service() -> EsFuzzyService:
    samples = ROOT / 'datasets' / 'es_sync_samples'
    schema_p = ROOT / 'deploy' / 'intranet' / 'runtime' / 'entity_index.json'
    return EsFuzzyService(
        sync_dir=samples if samples.is_dir() else None,
        index_schema_path=schema_p if schema_p.is_file() else None,
    )


class BondPipeline:
    """现券解析总流水线（bond_parser）：所有 Quebee 字段提取与三套 MQ 报文均在本流水线 parse() 内完成。"""

    domain = 'spot_bond'

    def __init__(
        self,
        *,
        dsl_path: str | Path | None = None,
        dsl_executor: Any | None = None,
        dify_client: Any | None = None,
        spot_mode: str = 'auto',
        fuzzy_service: EsFuzzyService | None = None,
        driver_mode: str = 'embedded',
    ) -> None:
        self._dsl_path = Path(dsl_path) if dsl_path else (ROOT / 'dify' / 'huaxia-spot-bond-context.yml')
        self._dsl_executor = dsl_executor
        self.dify_client = dify_client
        self.spot_mode = str(spot_mode or 'auto').strip().lower()
        self.fuzzy_service = fuzzy_service
        self.driver_mode = driver_mode
        self._fuzzy_lock = threading.Lock()

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, Any] | None = None,
        *,
        fuzzy_service: EsFuzzyService | None = None,
        driver_mode: str = 'embedded',
    ) -> 'BondPipeline':
        src = os.environ if env is None else env
        dsl_p = str(src.get('DIFY_SPOT_BOND_DSL_PATH') or 'dify/huaxia-spot-bond-context.yml').strip()
        resolved_dsl = Path(dsl_p) if Path(dsl_p).is_absolute() else (ROOT / dsl_p)
        mode = str(src.get('DIFY_SPOT_BOND_MODE') or src.get('ENGINE_MODE') or 'auto').strip().lower()
        base_url = str(src.get('DIFY_SPOT_BOND_BASE_URL') or '').strip()
        api_key = str(src.get('DIFY_SPOT_BOND_API_KEY') or '').strip()
        client = None
        if mode in ('auto', 'dify') and base_url and api_key:
            from huaxia.msg_receiver_service import LiveDify118Client
            client = LiveDify118Client(
                base_url,
                api_key,
                workflow_name=str(src.get('DIFY_SPOT_BOND_WORKFLOW_NAME') or '华夏现券多券上下文识别').strip(),
                timeout=int(src.get('DIFY_SPOT_BOND_TIMEOUT_SECONDS') or 120),
            )
        return cls(
            dsl_path=resolved_dsl,
            dify_client=client,
            spot_mode=mode,
            fuzzy_service=fuzzy_service,
            driver_mode=driver_mode,
        )

    def _get_fuzzy_service(self) -> EsFuzzyService:
        if self.fuzzy_service is not None:
            return self.fuzzy_service
        with self._fuzzy_lock:
            if self.fuzzy_service is None:
                self.fuzzy_service = _default_fuzzy_service()
            return self.fuzzy_service

    def _get_dsl_executor(self):
        if self._dsl_executor is None:
            from huaxia.msg_receiver_service import get_or_compile_dsl_executor
            self._dsl_executor = get_or_compile_dsl_executor(self._dsl_path, domain='spot_bond')
        return self._dsl_executor

    def _normalize_request(self, req_or_payload: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None, list[dict[str, Any]], dict[str, Any]]:
        if not isinstance(req_or_payload, dict):
            raise BondParserError('INVALID_JSON_OBJECT', 'request payload must be a JSON object', status=400)
        msg = req_or_payload.get('message')
        if not isinstance(msg, dict):
            raise BondParserError('MESSAGE_REQUIRED', 'message must be an object', status=422)
        for req_k in ('message_id', 'raw_text'):
            if req_k not in msg or msg[req_k] is None:
                raise BondParserError(f'{req_k.upper()}_REQUIRED', f'message.{req_k} is required', status=422)
        norm_msg = copy.deepcopy(msg)
        direction = str(norm_msg.get('message_direction') or 'sent').strip().lower()
        if direction not in ('sent', 'received'):
            raise BondParserError('INVALID_DIRECTION', 'message_direction must be sent or received', status=422)
        norm_msg['message_direction'] = direction
        our_party = str(norm_msg.get('our_trader_name') or norm_msg.get('source_account_id') or '我方交易员').strip()
        peer_party = str(norm_msg.get('counterparty_name') or '对手方经纪商').strip()
        norm_msg.setdefault('source_account_id', our_party)
        norm_msg.setdefault('our_trader_name', our_party)
        norm_msg.setdefault('counterparty_name', peer_party)
        norm_msg.setdefault('conversation_id', f'{our_party}-{peer_party}')
        norm_msg.setdefault('conversation_type', 'single')
        norm_msg.setdefault('sender_id', our_party if direction == 'sent' else peer_party)
        norm_msg.setdefault('sender_name', our_party if direction == 'sent' else peer_party)
        norm_msg.setdefault('message_time', '2026-12-10T10:00:00+08:00')
        norm_msg.setdefault('content_type', 'text')
        norm_msg.setdefault('source_text_complete', True)

        state = req_or_payload.get('state')
        if state is not None and not isinstance(state, dict):
            raise BondParserError('INVALID_STATE', 'state must be an object', status=422)
        history = req_or_payload.get('history') or []
        if not isinstance(history, list):
            raise BondParserError('INVALID_HISTORY', 'history must be a list', status=422)
        norm_hist: list[dict[str, Any]] = []
        for idx, h_item in enumerate(history):
            if not isinstance(h_item, dict):
                continue
            hm = copy.deepcopy(h_item)
            h_dir = str(hm.get('message_direction') or 'sent').strip().lower()
            hm['message_direction'] = h_dir if h_dir in ('sent', 'received') else 'sent'
            hm.setdefault('message_id', f'hist-{idx + 1}')
            hm.setdefault('source_account_id', str(hm.get('our_trader_name') or our_party))
            hm.setdefault('our_trader_name', our_party)
            hm.setdefault('counterparty_name', str(hm.get('counterparty_name') or peer_party))
            hm.setdefault('conversation_id', str(norm_msg.get('conversation_id') or f'{our_party}-{peer_party}'))
            hm.setdefault('conversation_type', 'single')
            hm.setdefault('sender_id', hm['our_trader_name'] if hm['message_direction'] == 'sent' else hm['counterparty_name'])
            hm.setdefault('sender_name', hm['our_trader_name'] if hm['message_direction'] == 'sent' else hm['counterparty_name'])
            hm.setdefault('message_time', '2026-12-10T10:00:00+08:00')
            hm.setdefault('content_type', 'text')
            hm.setdefault('raw_text', str(hm.get('raw_text') or ''))
            hm.setdefault('source_text_complete', True)
            norm_hist.append(hm)
        options = req_or_payload.get('options') or {}
        if not isinstance(options, dict):
            raise BondParserError('INVALID_OPTIONS', 'options must be an object', status=422)
        return norm_msg, (copy.deepcopy(state) if state else None), norm_hist, dict(options)

    def parse(
        self,
        req_or_payload: dict[str, Any],
        *,
        image_paths: list[dict[str, Any]] | None = None,
        fuzzy_service: EsFuzzyService | None = None,
        dify_client_override: Any | None = None,
        spot_mode_override: str | None = None,
    ) -> BondParseResponse:
        t0 = time.perf_counter()
        msg, prev_state, history, opts = self._normalize_request(req_or_payload)
        eff_fuzzy = fuzzy_service or self._get_fuzzy_service()
        eff_mode = str(spot_mode_override or self.spot_mode or 'auto').strip().lower()
        client = dify_client_override if dify_client_override is not None else self.dify_client
        if opts.get('llm_enabled') is False:
            client = None

        t_eng0 = time.perf_counter()
        raw_out: dict[str, Any] | None = None
        exec_tag = ''
        if eff_mode != 'dsl' and client is not None:
            try:
                raw_out, proof = client.parse(msg, prev_state or {}, history[-16:], image_paths=image_paths)
                exec_tag = f"dify-http:{(proof or {}).get('workflow_run_id', '')}"
            except (urllib.error.URLError, TimeoutError, ConnectionError, RuntimeError):
                if eff_mode == 'dify':
                    raise
                raw_out = None
        if raw_out is None:
            dsl_exec = self._get_dsl_executor()
            raw_out, exec_tag = dsl_exec.execute_spot_bond(msg, prev_state, history)
        eng_ms = (time.perf_counter() - t_eng0) * 1000.0

        # 1. 在 bond_parser 解析动作内完成森浦 Quebee 全部正则/关键字字段提取与债券身份补全
        t_qb0 = time.perf_counter()
        enriched = enrich_spot_result_with_quebee_fields(
            raw_out,
            message=msg,
            fuzzy_service=eff_fuzzy,
        )

        # 2. 在 bond_parser 解析动作内运行模糊匹配主数据识别（零原地修改原始 raw_out）
        es_resolved = eff_fuzzy.resolve_corpus_entities('spot_bond', msg, enriched)
        enriched['es_entity_recognitions'] = {k: v for k, v in es_resolved.items() if k != 'bond_lookup'}

        # 3. 在 bond_parser 解析动作内一次性构造并锁定森浦 Quebee 三套标准 MQ 报文
        session_id = str(opts.get('session_id') or msg.get('conversation_id') or '')
        session_epoch = str(opts.get('session_epoch') or '')
        quote_source = str(opts.get('quote_source') or 'nlp')
        mq_messages = build_quebee_mq_messages(
            enriched,
            message=msg,
            session_id=session_id,
            session_epoch=session_epoch,
            quote_source=quote_source,
        )
        enriched['quebee_messages'] = [copy.deepcopy(m['payload']) for m in mq_messages]
        qb_ms = (time.perf_counter() - t_qb0) * 1000.0

        state_after = enriched.get('state') if isinstance(enriched.get('state'), dict) else {}
        fast_path = not exec_tag.startswith('dify-http:')
        total_ms = (time.perf_counter() - t0) * 1000.0
        trace = {
            'parser_service': 'bond_parser',
            'schema_version': BOND_PARSER_SCHEMA_VERSION,
            'driver': self.driver_mode,
            'exec_tag': exec_tag,
            'fast_path': fast_path,
            'mq_message_count': len(mq_messages),
            'mq_topics': [m['topic'] for m in mq_messages],
            'timings_ms': {
                'engine': round(eng_ms, 3),
                'quebee_and_fuzzy': round(qb_ms, 3),
                'total': round(total_ms, 3),
            },
        }
        b_rows = build_bond_business_rows(
            enriched,
            message=msg,
            parser_trace=trace,
            fuzzy_service=eff_fuzzy,
        )
        return BondParseResponse(
            result=enriched,
            state=state_after,
            mq_messages=mq_messages,
            business_rows=b_rows,
            es_resolved=es_resolved,
            parser_trace=trace,
            exec_tag=exec_tag,
        )

    def health_snapshot(self) -> dict[str, Any]:
        return {
            'status': 'ok',
            'service': 'bond_parser',
            'schema_version': BOND_PARSER_SCHEMA_VERSION,
            'driver': self.driver_mode,
            'spot_mode': self.spot_mode,
            'dify_configured': self.dify_client is not None,
        }

    def close(self) -> None:
        pass


def parse_bond_payload(
    payload: dict[str, Any],
    *,
    pipeline: BondPipeline | None = None,
    fuzzy_service: EsFuzzyService | None = None,
) -> BondParseResponse:
    pipe = pipeline or BondPipeline(fuzzy_service=fuzzy_service)
    return pipe.parse(payload, fuzzy_service=fuzzy_service)
