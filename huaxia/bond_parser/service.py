"""bond_parser 独立现券解析 HTTP 服务（默认端口 :18183，同时提供 `/v1/parse/bond` 与 `/v1/parse/spot`）。"""
from __future__ import annotations

import argparse
import os
from typing import Any, Mapping

from huaxia.msg_parser.config import ParserConfig
from huaxia.msg_parser.service import MsgParserHTTPServer, make_parser_handler

from .pipeline import BondPipeline

BondParserHTTPServer = MsgParserHTTPServer


def build_bond_pipeline_from_env(env: Mapping[str, Any] | None = None) -> BondPipeline:
    cfg = ParserConfig.from_env(env)
    return BondPipeline(cfg, driver_mode='http')


def make_bond_parser_handler(
    pipeline: BondPipeline,
    *,
    api_key: str | None = None,
    admin_key: str | None = None,
):
    return make_parser_handler(pipeline, api_key=api_key, admin_key=admin_key, enable_bond_alias=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Huaxia Spot Bond Parser HTTP Service (bond_parser)')
    ap.add_argument('--host', default=os.environ.get('BOND_PARSER_HOST') or os.environ.get('MSG_PARSER_HOST') or '127.0.0.1')
    ap.add_argument('--port', type=int, default=int(os.environ.get('BOND_PARSER_PORT') or os.environ.get('MSG_PARSER_PORT') or '18183'))
    args = ap.parse_args(argv)

    pipe = build_bond_pipeline_from_env()
    handler = make_bond_parser_handler(pipe)
    srv = BondParserHTTPServer((args.host, args.port), handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        pipe.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
