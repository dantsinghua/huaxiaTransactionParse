"""repo_parser 嵌入式与独立 HTTP 驱动适配器（支持 HTTP 故障自动回退本地嵌入式规则引擎）。"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Mapping

from .contracts import RepoParseResponse, RepoParserError
from .pipeline import RepoPipeline


class RepoParserDriver:
    mode: str = 'base'

    def parse(
        self,
        message: dict[str, Any],
        state: dict[str, Any] | None = None,
        history: list[dict[str, Any]] | None = None,
        *,
        options: dict[str, Any] | None = None,
    ) -> RepoParseResponse:
        raise NotImplementedError

    def close(self) -> None:
        pass


class EmbeddedRepoParserDriver(RepoParserDriver):
    mode = 'embedded'

    def __init__(self, pipeline: RepoPipeline | None = None) -> None:
        self.pipeline = pipeline or RepoPipeline.from_env(driver_mode='embedded')

    def parse(
        self,
        message: dict[str, Any],
        state: dict[str, Any] | None = None,
        history: list[dict[str, Any]] | None = None,
        *,
        options: dict[str, Any] | None = None,
    ) -> RepoParseResponse:
        payload: dict[str, Any] = {
            'message': message,
            'state': state or {},
            'history': list(history or []),
        }
        if options:
            payload['options'] = dict(options)
        return self.pipeline.parse(payload, driver_override='embedded')

    def close(self) -> None:
        self.pipeline.close()


class HttpRepoParserDriver(RepoParserDriver):
    mode = 'http'

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str = '',
        timeout_s: float = 15.0,
        fallback_embedded: EmbeddedRepoParserDriver | None = None,
    ) -> None:
        self.base_url = str(base_url).rstrip('/')
        self.api_key = str(api_key or '')
        self.timeout_s = float(timeout_s)
        self.fallback_embedded = fallback_embedded
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def parse(
        self,
        message: dict[str, Any],
        state: dict[str, Any] | None = None,
        history: list[dict[str, Any]] | None = None,
        *,
        options: dict[str, Any] | None = None,
    ) -> RepoParseResponse:
        payload: dict[str, Any] = {
            'message': message,
            'state': state or {},
            'history': list(history or []),
        }
        if options:
            payload['options'] = dict(options)
        raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers = {'Content-Type': 'application/json; charset=utf-8'}
        if self.api_key:
            headers['Authorization'] = f'Bearer {self.api_key}'
        req = urllib.request.Request(f'{self.base_url}/v1/parse/repo', data=raw, method='POST', headers=headers)
        try:
            with self._opener.open(req, timeout=self.timeout_s) as resp:
                doc = json.loads(resp.read().decode('utf-8'))
            return RepoParseResponse(
                result=doc['result'],
                state=doc.get('state') or doc['result'].get('state') or {},
                parser_trace=doc.get('parser_trace') or {'driver': 'http', 'fast_path': True},
                review_flags=doc.get('review_flags') or [],
                review_pending=bool(doc.get('review_pending', False)),
                business_rows=doc.get('business_rows') or [],
                schema_version=str(doc.get('schema_version') or 'repo-parser-1.0'),
            )
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, ValueError) as exc:
            if self.fallback_embedded is not None:
                fb = self.fallback_embedded.parse(message, state, history, options=options)
                fb.parser_trace['driver'] = 'http_fallback_embedded'
                fb.parser_trace.setdefault('fallbacks', []).append(f'HTTP_FALLBACK:{type(exc).__name__}')
                return fb
            raise RepoParserError('REPO_PARSER_HTTP_UNAVAILABLE', str(exc), status=503) from exc

    def close(self) -> None:
        if self.fallback_embedded is not None:
            self.fallback_embedded.close()


def build_repo_parser_driver(env: Mapping[str, Any] | None = None, *, llm_client: Any | None = None) -> RepoParserDriver:
    e = env if env is not None else os.environ
    mode = str(e.get('REPO_PARSER_MODE') or 'embedded').strip().lower()
    if mode == 'http':
        url = str(e.get('REPO_PARSER_URL') or 'http://127.0.0.1:18184').strip()
        key = str(e.get('REPO_PARSER_API_KEY') or e.get('MSG_PARSER_API_KEY') or '').strip()
        fb_on = str(e.get('REPO_PARSER_HTTP_FALLBACK') or 'true').strip().lower() in ('1', 'true', 'yes', 'on')
        fb = EmbeddedRepoParserDriver(RepoPipeline.from_env(e, llm_client=llm_client)) if fb_on else None
        return HttpRepoParserDriver(url, api_key=key, fallback_embedded=fb)
    return EmbeddedRepoParserDriver(RepoPipeline.from_env(e, llm_client=llm_client))
