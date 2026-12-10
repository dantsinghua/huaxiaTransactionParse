"""bond_parser 独立现券解析 HTTP 服务（默认端口 :18183，支持 `/v1/parse/bond`、`/v1/parse/spot` 与 `/healthz`）。"""
from __future__ import annotations

import argparse
import http.server
import json
import os
import socketserver
from typing import Any, Mapping

from huaxia.bond_parser.pipeline import BondParserError, BondPipeline
from huaxia.es_sync_fuzzy import EsFuzzyService


class BondParserHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def build_bond_pipeline_from_env(
    env: Mapping[str, Any] | None = None,
    *,
    fuzzy_service: EsFuzzyService | None = None,
) -> BondPipeline:
    return BondPipeline.from_env(env, fuzzy_service=fuzzy_service, driver_mode='http')


def make_bond_parser_handler(pipeline: BondPipeline, *, api_key: str | None = None):
    eff_key = (api_key if api_key is not None else os.environ.get('BOND_PARSER_API_KEY') or '').strip()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _auth_ok(self) -> bool:
            if not eff_key:
                return True
            hdr = self.headers.get('Authorization') or ''
            return hdr == f'Bearer {eff_key}'

        def do_GET(self) -> None:
            if self.path in ('/healthz', '/v1/health'):
                return self._send_json(200, pipeline.health_snapshot())
            return self._send_json(404, {'error': 'NOT_FOUND'})

        def do_POST(self) -> None:
            if not self._auth_ok():
                return self._send_json(401, {'error': 'UNAUTHORIZED'})
            if self.path not in ('/v1/parse/bond', '/v1/parse/spot'):
                return self._send_json(404, {'error': 'NOT_FOUND'})
            try:
                length = int(self.headers.get('Content-Length') or '0')
            except ValueError:
                return self._send_json(400, {'error': 'INVALID_CONTENT_LENGTH'})
            if length <= 0 or length > 16 * 1024 * 1024:
                return self._send_json(400, {'error': 'INVALID_CONTENT_LENGTH'})
            try:
                body = json.loads(self.rfile.read(length).decode('utf-8'))
            except Exception:  # noqa: BLE001
                return self._send_json(400, {'error': 'INVALID_JSON'})
            try:
                resp = pipeline.parse(body)
                return self._send_json(200, resp.to_dict())
            except BondParserError as err:
                return self._send_json(err.status, err.to_dict())
            except Exception as exc:  # noqa: BLE001
                return self._send_json(500, {'error': f'{type(exc).__name__}:{exc}'})

    return Handler


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Huaxia Spot Bond Parser HTTP Service (bond_parser)')
    ap.add_argument('--host', default=os.environ.get('BOND_PARSER_HOST') or '127.0.0.1')
    ap.add_argument('--port', type=int, default=int(os.environ.get('BOND_PARSER_PORT') or '18183'))
    args = ap.parse_args(argv)

    pipe = build_bond_pipeline_from_env()
    srv = BondParserHTTPServer((args.host, args.port), make_bond_parser_handler(pipe))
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
