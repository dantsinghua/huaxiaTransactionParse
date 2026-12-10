"""bond_parser 嵌入式与独立 HTTP 驱动适配器。"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Mapping

from huaxia.bond_parser.pipeline import (
    BOND_PARSER_SCHEMA_VERSION,
    BondParseResponse,
    BondParserError,
    BondPipeline,
)
from huaxia.es_sync_fuzzy import EsFuzzyService


class BondParserDriver:
    mode: str = 'base'

    def parse(
        self,
        message: dict[str, Any],
        state: dict[str, Any] | None = None,
        history: list[dict[str, Any]] | None = None,
        *,
        options: dict[str, Any] | None = None,
        image_paths: list[dict[str, Any]] | None = None,
        fuzzy_service: EsFuzzyService | None = None,
        dify_client_override: Any | None = None,
        spot_mode_override: str | None = None,
    ) -> BondParseResponse:
        raise NotImplementedError

    def close(self) -> None:
        pass


class EmbeddedBondParserDriver(BondParserDriver):
    mode = 'embedded'

    def __init__(self, pipeline: BondPipeline | None = None) -> None:
        self.pipeline = pipeline or BondPipeline.from_env(driver_mode='embedded')

    def parse(
        self,
        message: dict[str, Any],
        state: dict[str, Any] | None = None,
        history: list[dict[str, Any]] | None = None,
        *,
        options: dict[str, Any] | None = None,
        image_paths: list[dict[str, Any]] | None = None,
        fuzzy_service: EsFuzzyService | None = None,
        dify_client_override: Any | None = None,
        spot_mode_override: str | None = None,
    ) -> BondParseResponse:
        payload: dict[str, Any] = {
            'message': message,
            'state': state or {},
            'history': list(history or []),
        }
        if options:
            payload['options'] = dict(options)
        return self.pipeline.parse(
            payload,
            image_paths=image_paths,
            fuzzy_service=fuzzy_service,
            dify_client_override=dify_client_override,
            spot_mode_override=spot_mode_override,
        )

    def close(self) -> None:
        self.pipeline.close()


class HttpBondParserDriver(BondParserDriver):
    mode = 'http'

    def __init__(
        self,
        base_url: str = 'http://127.0.0.1:18183',
        api_key: str = '',
        *,
        endpoint_path: str = '/v1/parse/bond',
        timeout_s: float = 25.0,
        fallback_embedded: EmbeddedBondParserDriver | None = None,
    ) -> None:
        self.base_url = str(base_url).rstrip('/')
        self.api_key = str(api_key or '')
        self.endpoint_path = endpoint_path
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
        image_paths: list[dict[str, Any]] | None = None,
        fuzzy_service: EsFuzzyService | None = None,
        dify_client_override: Any | None = None,
        spot_mode_override: str | None = None,
    ) -> BondParseResponse:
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
        req = urllib.request.Request(f'{self.base_url}{self.endpoint_path}', data=raw, method='POST', headers=headers)
        try:
            with self._opener.open(req, timeout=self.timeout_s) as resp:
                doc = json.loads(resp.read().decode('utf-8'))
            res_dict = dict(doc['result'])
            st_dict = dict(doc.get('state') or {})
            res_dict['state'] = st_dict
            return BondParseResponse(
                result=res_dict,
                state=st_dict,
                mq_messages=list(doc.get('mq_messages') or []),
                business_rows=list(doc.get('business_rows') or []),
                es_resolved=dict(doc.get('es_resolved') or {}),
                parser_trace=dict(doc.get('parser_trace') or {'driver': 'http'}),
                exec_tag=str(doc.get('exec_tag') or 'bond_parser:http'),
                review_flags=list(doc.get('review_flags') or []),
                schema_version=str(doc.get('schema_version') or BOND_PARSER_SCHEMA_VERSION),
            )
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, ValueError) as exc:
            if self.fallback_embedded is not None:
                return self.fallback_embedded.parse(
                    message,
                    state,
                    history,
                    options=options,
                    image_paths=image_paths,
                    fuzzy_service=fuzzy_service,
                    dify_client_override=dify_client_override,
                    spot_mode_override=spot_mode_override,
                )
            raise BondParserError('BOND_PARSER_HTTP_UNAVAILABLE', str(exc), status=503) from exc

    def close(self) -> None:
        if self.fallback_embedded is not None:
            self.fallback_embedded.close()


def build_bond_parser_driver(
    env: Mapping[str, Any] | None = None,
    *,
    fuzzy_service: EsFuzzyService | None = None,
) -> BondParserDriver:
    src = os.environ if env is None else env
    mode = str(src.get('BOND_PARSER_MODE') or 'embedded').strip().lower()
    if mode == 'http':
        url = str(src.get('BOND_PARSER_URL') or 'http://127.0.0.1:18183').strip()
        key = str(src.get('BOND_PARSER_API_KEY') or '').strip()
        fb_on = str(src.get('BOND_PARSER_HTTP_FALLBACK') or 'true').strip().lower() in ('1', 'true', 'yes', 'on')
        fb = EmbeddedBondParserDriver(BondPipeline.from_env(src, fuzzy_service=fuzzy_service)) if fb_on else None
        return HttpBondParserDriver(url, key, fallback_embedded=fb)
    return EmbeddedBondParserDriver(BondPipeline.from_env(src, fuzzy_service=fuzzy_service))
