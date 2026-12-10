"""现券解析服务包（huaxia.bond_parser）：面向现券询价、行情、独立成交六要素判定与业务可感知视图输出。"""
from __future__ import annotations

from .business_view import (
    BOND_BUSINESS_COLUMNS,
    BondIdentityResolver,
    build_bond_business_rows,
    complete_bond_identity,
    format_price_2d,
)
from .driver import (
    EmbeddedBondParserDriver,
    HttpBondParserDriver,
    build_bond_parser_driver,
)
from .pipeline import BOND_PARSER_SCHEMA_VERSION, BondPipeline, parse_bond_payload
from .service import BondParserHTTPServer, build_bond_pipeline_from_env, make_bond_parser_handler

parse_bond_message = parse_bond_payload

__all__ = [
    'BOND_BUSINESS_COLUMNS',
    'BOND_PARSER_SCHEMA_VERSION',
    'BondIdentityResolver',
    'BondParserHTTPServer',
    'BondPipeline',
    'EmbeddedBondParserDriver',
    'HttpBondParserDriver',
    'build_bond_business_rows',
    'build_bond_parser_driver',
    'build_bond_pipeline_from_env',
    'complete_bond_identity',
    'format_price_2d',
    'make_bond_parser_handler',
    'parse_bond_message',
    'parse_bond_payload',
]
