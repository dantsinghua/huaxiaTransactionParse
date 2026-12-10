"""repo_parser 独立资金（回购）解析 HTTP 服务（默认端口 :18184，提供 `/v1/parse/repo`、`/v1/parse/money` 与 `/healthz`）。"""
from __future__ import annotations

import argparse
import http.server
import json
import os
import socketserver
from typing import Any, Mapping

from huaxia.es_sync_fuzzy import EsFuzzyService
from huaxia.repo_parser.contracts import RepoParserError
from huaxia.repo_parser.pipeline import RepoPipeline


class RepoParserHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def build_repo_pipeline_from_env(
    env: Mapping[str, Any] | None = None,
    *,
    fuzzy_service: EsFuzzyService | None = None,
) -> RepoPipeline:
    return RepoPipeline.from_env(env, fuzzy_service=fuzzy_service, driver_mode='http')


def make_repo_parser_handler(pipeline: RepoPipeline, *, api_key: str | None = None):
    eff_key = (api_key if api_key is not None else os.environ.get('REPO_PARSER_API_KEY') or '').strip()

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
            return (self.headers.get('Authorization') or '') == f'Bearer {eff_key}'

        def do_GET(self) -> None:
            if self.path in ('/healthz', '/v1/health'):
                return self._send_json(200, pipeline.health_snapshot())
            return self._send_json(404, {'error': 'NOT_FOUND'})

        def do_POST(self) -> None:
            if not self._auth_ok():
                return self._send_json(401, {'error': 'UNAUTHORIZED'})
            if self.path not in ('/v1/parse/repo', '/v1/parse/money'):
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
            except RepoParserError as err:
                return self._send_json(err.status, err.to_dict())
            except Exception as exc:  # noqa: BLE001
                return self._send_json(500, {'error': f'{type(exc).__name__}:{exc}'})

    return Handler


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Huaxia Repo Parser HTTP Service (repo_parser)')
    ap.add_argument('--host', default=os.environ.get('REPO_PARSER_HOST') or '127.0.0.1')
    ap.add_argument('--port', type=int, default=int(os.environ.get('REPO_PARSER_PORT') or '18184'))
    args = ap.parse_args(argv)

    pipe = build_repo_pipeline_from_env()
    srv = RepoParserHTTPServer((args.host, args.port), make_repo_parser_handler(pipe))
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
