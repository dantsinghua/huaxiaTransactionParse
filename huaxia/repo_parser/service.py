"""repo_parser 独立资金解析 HTTP 服务（默认端口 :18184，提供 `/v1/parse/repo` 与 `/v1/parse/money`）。"""
from __future__ import annotations

import argparse
import hmac
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping

from .contracts import RepoContractError, RepoParserError
from .pipeline import RepoPipeline

MAX_BODY_BYTES = 2 * 1024 * 1024


class RepoParserHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def build_repo_pipeline_from_env(env: Mapping[str, Any] | None = None) -> RepoPipeline:
    return RepoPipeline.from_env(env, driver_mode='http')


def make_repo_parser_handler(
    pipeline: RepoPipeline,
    *,
    api_key: str | None = None,
    admin_key: str | None = None,
):
    eff_api_key = str(api_key if api_key is not None else (os.environ.get('REPO_PARSER_API_KEY') or '')).strip()
    eff_admin_key = str(admin_key if admin_key is not None else (os.environ.get('REPO_PARSER_ADMIN_KEY') or eff_api_key)).strip()

    class _RepoHandler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D401
            return

        def _send_json(self, status: int, obj: dict[str, Any], extra_headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            for hk, hv in (extra_headers or {}).items():
                self.send_header(hk, hv)
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self, required_key: str) -> bool:
            if not required_key:
                return True
            auth = str(self.headers.get('Authorization') or '')
            token = auth[7:].strip() if auth.startswith('Bearer ') else str(self.headers.get('X-Api-Key') or '').strip()
            if not token or not hmac.compare_digest(token.encode('utf-8'), required_key.encode('utf-8')):
                self._send_json(401, {'error': {'code': 'UNAUTHORIZED', 'message': 'invalid or missing API key'}})
                return False
            return True

        def _read_json_body(self) -> Any:
            raw_len = self.headers.get('Content-Length')
            try:
                length = int(raw_len or 0)
            except ValueError as exc:
                raise RepoContractError('INVALID_CONTENT_LENGTH', 'invalid Content-Length', status=400) from exc
            if length > MAX_BODY_BYTES:
                raise RepoParserError('PAYLOAD_TOO_LARGE', f'body exceeds {MAX_BODY_BYTES} bytes', status=413)
            body_bytes = self.rfile.read(length) if length > 0 else b''
            try:
                return json.loads(body_bytes.decode('utf-8') or '{}')
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RepoContractError('INVALID_JSON', f'invalid JSON: {exc}', status=400) from exc

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split('?', 1)[0]
            if path in ('/healthz', '/v1/health'):
                self._send_json(200, pipeline.health_snapshot())
                return
            if path == '/v1/policy':
                if not self._check_auth(eff_api_key):
                    return
                self._send_json(200, {'llm_enabled': pipeline.llm_enabled, 'policy_mode': pipeline.policy_mode})
                return
            self._send_json(404, {'error': {'code': 'NOT_FOUND', 'message': path}})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split('?', 1)[0]
            if path in ('/v1/parse/repo', '/v1/parse/money'):
                if not self._check_auth(eff_api_key):
                    return
                try:
                    body = self._read_json_body()
                    resp = pipeline.parse(body, driver_override='http')
                    self._send_json(200, resp.to_dict())
                except RepoParserError as exc:
                    hdrs = {'Retry-After': '1'} if exc.status == 429 else None
                    self._send_json(exc.status, exc.to_dict(), extra_headers=hdrs)
                except Exception as exc:  # noqa: BLE001
                    self._send_json(500, {'error': {'code': 'INTERNAL_ERROR', 'message': str(exc)}})
                return

            if path == '/v1/policy':
                if not self._check_auth(eff_admin_key):
                    return
                try:
                    body = self._read_json_body()
                    if not isinstance(body, dict):
                        raise RepoContractError('INVALID_JSON_OBJECT', 'policy body must be object', status=400)
                    updated = pipeline.set_policy(
                        llm_enabled=body.get('llm_enabled'),
                        policy_mode=body.get('policy_mode'),
                    )
                    self._send_json(200, updated)
                except RepoParserError as exc:
                    self._send_json(exc.status, exc.to_dict())
                return

            self._send_json(404, {'error': {'code': 'NOT_FOUND', 'message': path}})

    return _RepoHandler


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Huaxia Money Market / Repo Parser HTTP Service (repo_parser)')
    ap.add_argument('--host', default=os.environ.get('REPO_PARSER_HOST') or '127.0.0.1')
    ap.add_argument('--port', type=int, default=int(os.environ.get('REPO_PARSER_PORT') or '18184'))
    args = ap.parse_args(argv)

    pipe = build_repo_pipeline_from_env()
    handler = make_repo_parser_handler(pipe)
    srv = RepoParserHTTPServer((args.host, args.port), handler)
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
