"""bond_parser 现券解析流水线（100% 兼容 huaxia.msg_parser.SpotPipeline 并附带现券业务可感知视图能力）。"""
from __future__ import annotations

from typing import Any

from huaxia.msg_parser.contracts import ParseRequest, ParseResponse
from huaxia.msg_parser.pipeline import SpotPipeline

from .business_view import build_bond_business_rows

BOND_PARSER_SCHEMA_VERSION = 'bond-parser-1.0'


class BondPipeline(SpotPipeline):
    """现券专用解析流水线（bond_parser），继承 SpotPipeline 的全部规则快路径、五路受控流程与 G1–G8 合并门禁。"""

    domain = 'spot_bond'

    def parse_with_business_view(
        self,
        req_or_payload: ParseRequest | dict[str, Any],
        *,
        fuzzy_service: Any | None = None,
        driver_override: str | None = None,
    ) -> tuple[ParseResponse, list[dict[str, Any]]]:
        resp = self.parse(req_or_payload, driver_override=driver_override)
        msg = req_or_payload.message if isinstance(req_or_payload, ParseRequest) else (req_or_payload.get('message') or {})
        rows = build_bond_business_rows(
            resp.result,
            message=msg,
            parser_trace=resp.parser_trace.to_dict(),
            review_flags=resp.review_flags,
            fuzzy_service=fuzzy_service,
        )
        return resp, rows


def parse_bond_payload(
    payload: dict[str, Any] | ParseRequest,
    *,
    pipeline: BondPipeline | None = None,
    driver_override: str | None = None,
) -> ParseResponse:
    pipe = pipeline or BondPipeline()
    return pipe.parse(payload, driver_override=driver_override)
