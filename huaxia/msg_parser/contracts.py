"""msg_parser 请求与响应数据契约（ParseRequest / ParseResponse / ParserTrace）。"""
from __future__ import annotations

import copy
import dataclasses
import uuid
from typing import Any, Mapping

from . import RULE_VERSION, SCHEMA_VERSION
from .errors import ContractError
from .policy import validate_policy_dict


@dataclasses.dataclass
class ParseOptions:
    llm_policy: dict[str, str] | None = None
    deadline_ms: int | None = None
    trace_level: str = 'compact'
    review: str = 'auto'
    session_epoch: str = ''

    def to_dict(self) -> dict[str, Any]:
        return {
            'llm_policy': dict(self.llm_policy) if self.llm_policy else None,
            'deadline_ms': self.deadline_ms,
            'trace_level': self.trace_level,
            'review': self.review,
            'session_epoch': self.session_epoch,
        }


@dataclasses.dataclass
class ParseRequest:
    request_id: str
    message: dict[str, Any]
    state: dict[str, Any]
    history: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    options: ParseOptions = dataclasses.field(default_factory=ParseOptions)

    def to_dict(self) -> dict[str, Any]:
        return {
            'request_id': self.request_id,
            'message': copy.deepcopy(self.message),
            'state': copy.deepcopy(self.state),
            'history': copy.deepcopy(self.history),
            'options': self.options.to_dict(),
        }


@dataclasses.dataclass
class LlmCallRecord:
    flow: str
    segment_id: str
    status: str
    latency_ms: float = 0.0
    attempts: int = 0
    run_id: str | None = None
    error_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            'flow': self.flow,
            'segment_id': self.segment_id,
            'status': self.status,
            'latency_ms': round(float(self.latency_ms), 3),
            'attempts': int(self.attempts),
            'run_id': self.run_id,
            'error_code': self.error_code,
        }


@dataclasses.dataclass
class ParserTrace:
    rule_version: str = RULE_VERSION
    driver: str = 'embedded'
    fast_path: bool = True
    policy: dict[str, str] = dataclasses.field(default_factory=dict)
    segments: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    quote_residual_lines: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    llm_calls: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    decisions: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    hints_applied: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    fallbacks: list[str] = dataclasses.field(default_factory=list)
    risk_flags: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    timings_ms: dict[str, float] = dataclasses.field(default_factory=dict)
    truncated: bool = False
    shadow_result: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            'rule_version': self.rule_version,
            'driver': self.driver,
            'fast_path': bool(self.fast_path),
            'policy': dict(self.policy),
            'segments': list(self.segments),
            'quote_residual_lines': list(self.quote_residual_lines),
            'llm_calls': list(self.llm_calls),
            'decisions': list(self.decisions),
            'hints_applied': list(self.hints_applied),
            'fallbacks': list(self.fallbacks),
            'risk_flags': list(self.risk_flags),
            'timings_ms': dict(self.timings_ms),
            'truncated': bool(self.truncated),
        }
        if self.shadow_result is not None:
            out['shadow_result'] = self.shadow_result
        return out


@dataclasses.dataclass
class ParseResponse:
    request_id: str
    result: dict[str, Any]
    state: dict[str, Any]
    execution_engine: str
    parser_trace: ParserTrace
    review_flags: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    review_pending: bool = False
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            'request_id': self.request_id,
            'schema_version': self.schema_version,
            'result': self.result,
            'state': self.state,
            'execution_engine': self.execution_engine,
            'parser_trace': self.parser_trace.to_dict(),
            'review_flags': list(self.review_flags),
            'review_pending': bool(self.review_pending),
        }


def parse_request(payload: Any) -> ParseRequest:
    """严格校验入参并标准化为 ParseRequest。"""
    if isinstance(payload, ParseRequest):
        return payload
    if not isinstance(payload, Mapping):
        raise ContractError('INVALID_FIELD', 'request body must be a JSON object')

    msg_raw = payload.get('message')
    if not isinstance(msg_raw, Mapping):
        raise ContractError('MISSING_REQUIRED_FIELD', 'missing required object: message')

    msg = copy.deepcopy(dict(msg_raw))
    for req_key in ('message_id', 'conversation_id', 'raw_text'):
        if req_key not in msg or msg[req_key] is None or (req_key != 'raw_text' and not str(msg[req_key]).strip()):
            raise ContractError('MISSING_REQUIRED_FIELD', f'message.{req_key} is required')
    if not isinstance(msg['raw_text'], str):
        raise ContractError('INVALID_FIELD', 'message.raw_text must be a string')

    direction = msg.get('message_direction')
    if direction is not None and direction not in ('sent', 'received'):
        raise ContractError('INVALID_MESSAGE_DIRECTION', f'invalid message_direction: {direction!r}')

    state_raw = payload.get('state')
    if state_raw is None:
        state: dict[str, Any] = {}
    elif isinstance(state_raw, Mapping):
        state = copy.deepcopy(dict(state_raw))
    else:
        raise ContractError('INVALID_FIELD', 'state must be an object')

    hist_raw = payload.get('history')
    history: list[dict[str, Any]] = []
    if hist_raw is not None:
        if not isinstance(hist_raw, list):
            raise ContractError('INVALID_FIELD', 'history must be a list')
        conv_id = str(msg['conversation_id'])
        for idx, item in enumerate(hist_raw):
            if not isinstance(item, Mapping):
                raise ContractError('INVALID_FIELD', f'history[{idx}] must be an object')
            h_conv = item.get('conversation_id')
            if h_conv is not None and str(h_conv) != conv_id:
                raise ContractError(
                    'CROSS_CONVERSATION_HISTORY',
                    f'history[{idx}].conversation_id={h_conv!r} does not match message.conversation_id={conv_id!r}',
                )
            history.append(copy.deepcopy(dict(item)))
        history = history[-16:]

    opts_raw = payload.get('options') or {}
    if not isinstance(opts_raw, Mapping):
        raise ContractError('INVALID_FIELD', 'options must be an object')

    llm_pol = None
    if opts_raw.get('llm_policy') is not None:
        llm_pol = validate_policy_dict(opts_raw['llm_policy'])

    deadline_ms = None
    if opts_raw.get('deadline_ms') is not None:
        try:
            deadline_ms = int(opts_raw['deadline_ms'])
        except (TypeError, ValueError) as exc:
            raise ContractError('INVALID_FIELD', 'options.deadline_ms must be an integer') from exc
        if deadline_ms < 100 or deadline_ms > 120000:
            raise ContractError('INVALID_FIELD', 'options.deadline_ms must be between 100 and 120000')

    trace_level = str(opts_raw.get('trace_level') or 'compact').strip().lower()
    if trace_level not in ('compact', 'full'):
        raise ContractError('INVALID_FIELD', f'invalid trace_level: {trace_level!r}')

    review_opt = str(opts_raw.get('review') or 'auto').strip().lower()
    if review_opt not in ('auto', 'force', 'skip'):
        raise ContractError('INVALID_FIELD', f'invalid review option: {review_opt!r}')

    req_id = str(payload.get('request_id') or f'req-{uuid.uuid4().hex[:12]}')
    options = ParseOptions(
        llm_policy=llm_pol,
        deadline_ms=deadline_ms,
        trace_level=trace_level,
        review=review_opt,
        session_epoch=str(opts_raw.get('session_epoch') or ''),
    )
    return ParseRequest(
        request_id=req_id,
        message=msg,
        state=state,
        history=history,
        options=options,
    )
