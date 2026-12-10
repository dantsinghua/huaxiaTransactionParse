"""bond_parser 进程内嵌入式驱动与独立 HTTP 客户端驱动。"""
from __future__ import annotations

import os
from typing import Any, Mapping

from huaxia.msg_parser.config import ParserConfig
from huaxia.msg_parser.driver import (
    DriverRunResult,
    EmbeddedSpotParserDriver,
    HttpSpotParserDriver,
)

from .pipeline import BondPipeline


class EmbeddedBondParserDriver(EmbeddedSpotParserDriver):
    """进程内现券解析驱动（bond_parser embedded）。"""

    def __init__(self, pipeline: BondPipeline | None = None) -> None:
        super().__init__(pipeline or BondPipeline(driver_mode='embedded'))


class HttpBondParserDriver(HttpSpotParserDriver):
    """独立 HTTP 现券解析驱动（默认请求 `:18183/v1/parse/bond`，兼容 `/v1/parse/spot`）。"""

    def __init__(
        self,
        base_url: str = 'http://127.0.0.1:18183',
        api_key: str = '',
        *,
        endpoint_path: str = '/v1/parse/bond',
        deadline_ms: int = 25000,
        grace_ms: int = 2000,
        fallback: str = 'rules',
        local_pipeline: BondPipeline | None = None,
    ) -> None:
        super().__init__(
            base_url,
            api_key,
            endpoint_path=endpoint_path,
            deadline_ms=deadline_ms,
            grace_ms=grace_ms,
            fallback=fallback,
            local_pipeline=local_pipeline,
        )


def build_bond_parser_driver(env: Mapping[str, Any] | None = None) -> EmbeddedBondParserDriver | HttpBondParserDriver:
    src = os.environ if env is None else env
    mode = str(src.get('BOND_PARSER_MODE') or src.get('MSG_PARSER_MODE') or 'embedded').strip().lower()
    cfg = ParserConfig.from_env(src)
    if mode == 'http':
        port = int(src.get('BOND_PARSER_PORT') or cfg.port or 18183)
        url = str(src.get('BOND_PARSER_URL') or src.get('MSG_PARSER_URL') or f'http://{cfg.host}:{port}').strip()
        key = str(src.get('BOND_PARSER_API_KEY') or src.get('MSG_PARSER_API_KEY') or cfg.api_key).strip()
        fallback = str(src.get('BOND_PARSER_FALLBACK') or src.get('MSG_PARSER_FALLBACK') or 'rules').strip().lower()
        return HttpBondParserDriver(url, key, deadline_ms=cfg.deadline_ms, fallback=fallback)
    return EmbeddedBondParserDriver(BondPipeline(cfg, driver_mode='embedded'))


__all__ = [
    'DriverRunResult',
    'EmbeddedBondParserDriver',
    'HttpBondParserDriver',
    'build_bond_parser_driver',
]
