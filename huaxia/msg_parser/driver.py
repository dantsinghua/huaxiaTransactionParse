"""msg_parser 进程内嵌入式驱动与独立 HTTP 客户端驱动（支持自动降级回退本地规则）。"""
from __future__ import annotations

import copy
import dataclasses
import json
import os
import socket
import urllib.error
import urllib.request
from typing import Any, Mapping

from .config import ParserConfig
from .errors import MsgParserError, MsgParserUnavailable
from .pipeline import SpotPipeline


@dataclasses.dataclass
class DriverRunResult:
    engine_out: dict[str, Any]
    exec_tag: str
    parser_trace: dict[str, Any] = dataclasses.field(default_factory=dict)
    review_flags: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    review_pending: bool = False
    request_id: str = ''


class EmbeddedSpotParserDriver:
    """进程内直接调用 SpotPipeline（零网络开销，行为与独立 HTTP 服务逐字节等价）。"""

    mode = 'embedded'

    def __init__(self, pipeline: SpotPipeline | None = None) -> None:
        self.pipeline = pipeline or SpotPipeline(driver_mode='embedded')

    def parse(
        self,
        message: dict[str, Any],
        prev_state: dict[str, Any] | None = None,
        history: list[dict[str, Any]] | None = None,
        *,
        options: dict[str, Any] | None = None,
    ) -> DriverRunResult:
        resp = self.pipeline.parse(
            {
                'message': message,
                'state': prev_state or {},
                'history': list(history or [])[-16:],
                'options': dict(options or {}),
            },
            driver_override='embedded',
        )
        out = copy.deepcopy(resp.result)
        out['state'] = copy.deepcopy(resp.state)
        return DriverRunResult(
            engine_out=out,
            exec_tag=resp.execution_engine,
            parser_trace=resp.parser_trace.to_dict(),
            review_flags=list(resp.review_flags),
            review_pending=resp.review_pending,
            request_id=resp.request_id,
        )

    def close(self) -> None:
        self.pipeline.close()


class HttpSpotParserDriver:
    """调用独立部署的 `msg_parser` / `bond_parser` HTTP 服务，支持故障回退本地规则（fallback='rules'|'error'）。"""

    mode = 'http'

    def __init__(
        self,
        base_url: str,
        api_key: str = '',
        *,
        endpoint_path: str = '/v1/parse/spot',
        deadline_ms: int = 25000,
        grace_ms: int = 2000,
        fallback: str = 'rules',
        local_pipeline: SpotPipeline | None = None,
    ) -> None:
        self.base_url = str(base_url or 'http://127.0.0.1:18183').rstrip('/')
        self.api_key = str(api_key or '').strip()
        self.endpoint_path = endpoint_path
        self.deadline_ms = max(100, int(deadline_ms))
        self.grace_ms = max(100, int(grace_ms))
        self.fallback = str(fallback or 'rules').strip().lower()
        self._local_pipeline = local_pipeline
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _get_fallback_pipeline(self) -> SpotPipeline:
        if self._local_pipeline is None:
            cfg = ParserConfig.from_env({'LLM_POLICY_ALL': 'off'})
            self._local_pipeline = SpotPipeline(cfg, driver_mode='embedded-fallback')
        return self._local_pipeline

    def _fallback_parse(
        self,
        message: dict[str, Any],
        prev_state: dict[str, Any] | None,
        history: list[dict[str, Any]] | None,
        reason: str,
    ) -> DriverRunResult:
        pipe = self._get_fallback_pipeline()
        resp = pipe.parse(
            {
                'message': message,
                'state': prev_state or {},
                'history': list(history or [])[-16:],
                'options': {'llm_policy': {'residual_slots': 'off', 'speech_act': 'off', 'quote_residual': 'off', 'vision': 'off', 'review': 'off'}},
            },
            driver_override='embedded-fallback',
        )
        trace = resp.parser_trace.to_dict()
        trace.setdefault('fallbacks', []).append(f'http_fallback:{reason}')
        out = copy.deepcopy(resp.result)
        out['state'] = copy.deepcopy(resp.state)
        return DriverRunResult(
            engine_out=out,
            exec_tag=resp.execution_engine,
            parser_trace=trace,
            review_flags=list(resp.review_flags),
            review_pending=False,
            request_id=resp.request_id,
        )

    def parse(
        self,
        message: dict[str, Any],
        prev_state: dict[str, Any] | None = None,
        history: list[dict[str, Any]] | None = None,
        *,
        options: dict[str, Any] | None = None,
    ) -> DriverRunResult:
        opts = dict(options or {})
        opts.setdefault('deadline_ms', self.deadline_ms)
        body = json.dumps(
            {
                'message': message,
                'state': prev_state or {},
                'history': list(history or [])[-16:],
                'options': opts,
            },
            ensure_ascii=False,
        ).encode('utf-8')
        headers = {'Content-Type': 'application/json; charset=utf-8'}
        if self.api_key:
            headers['Authorization'] = f'Bearer {self.api_key}'
        req = urllib.request.Request(self.base_url + self.endpoint_path, data=body, method='POST', headers=headers)
        timeout_s = (self.deadline_ms + self.grace_ms) / 1000.0

        try:
            with self._opener.open(req, timeout=timeout_s) as resp:
                doc = json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as exc:
            raw_err = exc.read().decode('utf-8', 'replace')
            if exc.code in (429, 500, 502, 503, 504):
                if self.fallback == 'rules':
                    return self._fallback_parse(message, prev_state, history, f'http_{exc.code}')
                raise MsgParserUnavailable(f'msg_parser HTTP {exc.code}: {raw_err[:200]}') from exc
            try:
                err_obj = (json.loads(raw_err).get('error') or {})
                raise MsgParserError(err_obj.get('code', 'HTTP_ERROR'), err_obj.get('message', raw_err[:200]), status=exc.code) from exc
            except ValueError as vexc:
                raise MsgParserError('HTTP_ERROR', raw_err[:200], status=exc.code) from vexc
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, OSError) as exc:
            if self.fallback == 'rules':
                return self._fallback_parse(message, prev_state, history, type(exc).__name__)
            raise MsgParserUnavailable(f'msg_parser unreachable: {exc}') from exc

        res = doc.get('result') or {}
        st = doc.get('state') or res.get('state') or {}
        res['state'] = st
        return DriverRunResult(
            engine_out=res,
            exec_tag=str(doc.get('execution_engine') or 'msg-parser:http:rules@spot-rules-2.0'),
            parser_trace=dict(doc.get('parser_trace') or {}),
            review_flags=list(doc.get('review_flags') or []),
            review_pending=bool(doc.get('review_pending')),
            request_id=str(doc.get('request_id') or ''),
        )

    def close(self) -> None:
        if self._local_pipeline is not None:
            self._local_pipeline.close()


def build_spot_parser_driver(env: Mapping[str, Any] | None = None) -> EmbeddedSpotParserDriver | HttpSpotParserDriver:
    src = os.environ if env is None else env
    mode = str(src.get('BOND_PARSER_MODE') or src.get('MSG_PARSER_MODE') or 'embedded').strip().lower()
    cfg = ParserConfig.from_env(src)
    if mode == 'http':
        url = str(src.get('BOND_PARSER_URL') or src.get('MSG_PARSER_URL') or f'http://{cfg.host}:{cfg.port}').strip()
        key = str(src.get('BOND_PARSER_API_KEY') or src.get('MSG_PARSER_API_KEY') or cfg.api_key).strip()
        fallback = str(src.get('BOND_PARSER_FALLBACK') or src.get('MSG_PARSER_FALLBACK') or 'rules').strip().lower()
        return HttpSpotParserDriver(
            url,
            key,
            deadline_ms=cfg.deadline_ms,
            fallback=fallback,
        )
    return EmbeddedSpotParserDriver(SpotPipeline(cfg, driver_mode='embedded'))
