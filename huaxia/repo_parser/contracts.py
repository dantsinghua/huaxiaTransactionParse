"""repo_parser 请求/响应契约与错误定义。"""
from __future__ import annotations

import dataclasses
from typing import Any


class RepoParserError(Exception):
    """repo_parser 统一业务/运行时异常。"""

    def __init__(self, code: str, message: str = '', *, status: int = 500, detail: Any = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status = int(status)
        self.detail = detail

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {'code': self.code, 'message': self.message}
        if self.detail is not None:
            out['detail'] = self.detail
        return {'error': out}


class RepoContractError(RepoParserError):
    """请求结构或参数校验失败（HTTP 400/422）。"""

    def __init__(self, code: str, message: str = '', *, status: int = 422, detail: Any = None) -> None:
        super().__init__(code, message, status=status, detail=detail)


@dataclasses.dataclass
class RepoParseOptions:
    llm_enabled: bool | None = None
    policy_mode: str | None = None  # 'off' | 'shadow' | 'assist'
    deadline_ms: int | None = None
    trace_level: str = 'compact'
    master_data_json: str = '[]'
    force_llm: bool = False


@dataclasses.dataclass
class RepoParseRequest:
    message: dict[str, Any]
    state: dict[str, Any]
    history: list[dict[str, Any]]
    options: RepoParseOptions = dataclasses.field(default_factory=RepoParseOptions)


@dataclasses.dataclass
class RepoParseResponse:
    result: dict[str, Any]
    state: dict[str, Any]
    parser_trace: dict[str, Any]
    review_flags: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    review_pending: bool = False
    business_rows: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    schema_version: str = 'repo-parser-1.0'

    def to_dict(self) -> dict[str, Any]:
        return {
            'schema_version': self.schema_version,
            'result': self.result,
            'state': self.state,
            'parser_trace': self.parser_trace,
            'review_flags': list(self.review_flags),
            'review_pending': bool(self.review_pending),
            'business_rows': list(self.business_rows),
        }


def parse_repo_request(payload: Any) -> RepoParseRequest:
    if isinstance(payload, RepoParseRequest):
        return payload
    if not isinstance(payload, dict):
        raise RepoContractError('INVALID_JSON_OBJECT', 'request payload must be a JSON object', status=400)
    msg = payload.get('message')
    if not isinstance(msg, dict):
        raise RepoContractError('MESSAGE_REQUIRED', 'message must be an object')
    for req_k in ('message_id', 'conversation_id', 'message_direction', 'raw_text'):
        if req_k not in msg or msg[req_k] is None:
            raise RepoContractError(f'{req_k.upper()}_REQUIRED', f'message.{req_k} is required')
    if msg.get('message_direction') not in ('sent', 'received'):
        raise RepoContractError('INVALID_DIRECTION', 'message_direction must be sent or received')
    raw_txt = msg.get('raw_text')
    if not isinstance(raw_txt, str):
        raise RepoContractError('RAW_TEXT_REQUIRED', 'message.raw_text must be a string')
    if len(raw_txt) > 16000:
        raise RepoContractError('RAW_TEXT_TOO_LONG', 'message.raw_text exceeds 16000 chars')

    norm_msg = dict(msg)
    if not norm_msg.get('source_account_id'):
        norm_msg['source_account_id'] = str(norm_msg.get('our_trader_name') or '华夏资金交易员')
    if not norm_msg.get('sender_id'):
        norm_msg['sender_id'] = (
            norm_msg['source_account_id']
            if norm_msg['message_direction'] == 'sent'
            else str(norm_msg.get('counterparty_name') or 'peer')
        )
    if not norm_msg.get('message_time'):
        norm_msg['message_time'] = '2026-12-10T09:00:00+08:00'

    st = payload.get('state')
    if st is None:
        st = {}
    elif not isinstance(st, dict):
        raise RepoContractError('INVALID_STATE', 'state must be an object')

    hist = payload.get('history')
    if hist is None:
        hist = []
    elif not isinstance(hist, list):
        raise RepoContractError('INVALID_HISTORY', 'history must be a list')

    opts_raw = payload.get('options') or {}
    if not isinstance(opts_raw, dict):
        raise RepoContractError('INVALID_OPTIONS', 'options must be an object')
    pmode = opts_raw.get('policy_mode')
    if pmode is not None and str(pmode) not in ('off', 'shadow', 'assist'):
        raise RepoContractError('INVALID_POLICY_OVERRIDE', f'invalid policy_mode: {pmode!r}')

    opts = RepoParseOptions(
        llm_enabled=bool(opts_raw['llm_enabled']) if opts_raw.get('llm_enabled') is not None else None,
        policy_mode=str(pmode) if pmode is not None else None,
        deadline_ms=int(opts_raw['deadline_ms']) if opts_raw.get('deadline_ms') is not None else None,
        trace_level=str(opts_raw.get('trace_level') or 'compact'),
        master_data_json=(
            opts_raw['master_data_json']
            if isinstance(opts_raw.get('master_data_json'), str)
            else '[]'
        ),
        force_llm=bool(opts_raw.get('force_llm', False)),
    )
    return RepoParseRequest(message=norm_msg, state=st, history=list(hist), options=opts)
