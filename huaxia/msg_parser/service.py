"""无状态现券解析独立 HTTP 服务（MsgParserHTTPServer / make_parser_handler）。"""
from __future__ import annotations

import argparse
import hmac
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping

from . import RULE_VERSION, SCHEMA_VERSION
from .config import ParserConfig
from .errors import ContractError, MsgParserError
from .pipeline import SpotPipeline


class MsgParserHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def build_pipeline_from_env(env: Mapping[str, Any] | None = None) -> SpotPipeline:
    cfg = ParserConfig.from_env(env)
    return SpotPipeline(cfg, driver_mode='http')


def _extract_bearer(headers: Any) -> str:
    auth = str(headers.get('Authorization') or '').strip()
    if auth.lower().startswith('bearer '):
        return auth[7:].strip()
    return ''


def make_parser_handler(
    pipeline: SpotPipeline,
    *,
    api_key: str | None = None,
    admin_key: str | None = None,
    enable_bond_alias: bool = True,
):
    eff_api_key = pipeline.config.api_key if api_key is None else str(api_key)
    eff_admin_key = pipeline.config.admin_key if admin_key is None else str(admin_key)
    max_body = max(512, int(pipeline.config.max_body_bytes))

    class ParserRequestHandler(BaseHTTPRequestHandler):
        server_version = 'HuaxiaMsgParser/1.0'

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D401
            return

        def _send_json(self, status: int, body: dict[str, Any], extra_headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
            self.send_response(int(status))
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            for hk, hv in (extra_headers or {}).items():
                self.send_header(hk, hv)
            self.end_headers()
            self.wfile.write(raw)

        def _send_error_code(self, status: int, code: str, message: str, *, extra_headers: dict[str, str] | None = None) -> None:
            self._send_json(status, {'error': {'code': code, 'message': message}}, extra_headers=extra_headers)

        def _check_api_auth(self) -> bool:
            if not eff_api_key:
                return True
            tok = _extract_bearer(self.headers)
            if tok and hmac.compare_digest(tok, eff_api_key):
                return True
            self._send_error_code(401, 'UNAUTHORIZED', 'missing or invalid bearer token')
            return False

        def _check_admin_auth(self) -> bool:
            if not eff_admin_key:
                self._send_error_code(401, 'UNAUTHORIZED', 'admin API key is not configured')
                return False
            tok = _extract_bearer(self.headers)
            if tok and hmac.compare_digest(tok, eff_admin_key):
                return True
            self._send_error_code(401, 'UNAUTHORIZED', 'missing or invalid admin bearer token')
            return False

        def _read_json_body(self) -> dict[str, Any] | None:
            ctype = str(self.headers.get('Content-Type') or '').lower()
            if 'application/json' not in ctype:
                self._send_error_code(415, 'UNSUPPORTED_MEDIA_TYPE', 'Content-Type must be application/json')
                return None
            try:
                clen = int(self.headers.get('Content-Length') or '0')
            except ValueError:
                clen = 0
            if clen > max_body:
                self._send_error_code(413, 'PAYLOAD_TOO_LARGE', f'request body {clen} exceeds max {max_body} bytes')
                return None
            raw = self.rfile.read(clen) if clen > 0 else b''
            if len(raw) > max_body:
                self._send_error_code(413, 'PAYLOAD_TOO_LARGE', f'request body exceeds max {max_body} bytes')
                return None
            try:
                obj = json.loads(raw.decode('utf-8'))
            except (UnicodeDecodeError, ValueError) as exc:
                self._send_error_code(400, 'INVALID_JSON', f'invalid JSON body: {exc}')
                return None
            if not isinstance(obj, dict):
                self._send_error_code(400, 'INVALID_JSON', 'JSON root must be an object')
                return None
            return obj

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split('?', 1)[0]
            if path in ('/healthz', '/readyz'):
                self._send_json(200, {
                    'status': 'ok',
                    'service': 'bond_parser',
                    'schema_version': SCHEMA_VERSION,
                    'rule_version': RULE_VERSION,
                })
                return
            if path == '/v1/policy':
                if not self._check_admin_auth():
                    return
                self._send_json(200, pipeline.policy_store.to_status_dict())
                return
            self._send_error_code(404, 'NOT_FOUND', f'unknown route: {path}')

        def do_PUT(self) -> None:  # noqa: N802
            path = self.path.split('?', 1)[0]
            if path == '/v1/policy':
                if not self._check_admin_auth():
                    return
                body = self._read_json_body()
                if body is None:
                    return
                changes = body.get('llm_policy')
                if not isinstance(changes, dict):
                    self._send_error_code(422, 'MISSING_REQUIRED_FIELD', 'llm_policy object is required')
                    return
                try:
                    pipeline.policy_store.update(
                        changes,
                        actor=str(body.get('actor') or 'admin'),
                        reason=str(body.get('reason') or ''),
                    )
                    self._send_json(200, pipeline.policy_store.to_status_dict())
                except MsgParserError as exc:
                    self._send_json(exc.status, exc.to_error_body())
                return
            self._send_error_code(404, 'NOT_FOUND', f'unknown route: {path}')

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split('?', 1)[0]
            parse_routes = {'/v1/parse/spot', '/v1/parse/bond'} if enable_bond_alias else {'/v1/parse/spot'}
            if path == '/v1/parse/money':
                if not self._check_api_auth():
                    return
                self._send_error_code(
                    501,
                    'MONEY_NOT_ENABLED',
                    'money/repo domain is served by dedicated repo_parser service (:18184 /v1/parse/repo)',
                )
                return
            if path in parse_routes:
                if not self._check_api_auth():
                    return
                body = self._read_json_body()
                if body is None:
                    return
                try:
                    resp = pipeline.parse(body, driver_override='http')
                    self._send_json(200, resp.to_dict())
                except ContractError as exc:
                    self._send_json(exc.status, exc.to_error_body())
                except MsgParserError as exc:
                    hdrs = {'Retry-After': '1'} if exc.status == 429 else None
                    self._send_json(exc.status, exc.to_error_body(), extra_headers=hdrs)
                return
            self._send_error_code(404, 'NOT_FOUND', f'unknown route: {path}')

    return ParserRequestHandler


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Huaxia Spot Bond Parser HTTP Service (bond_parser / msg_parser)')
    ap.add_argument('--host', default=os.environ.get('BOND_PARSER_HOST') or os.environ.get('MSG_PARSER_HOST') or '127.0.0.1')
    ap.add_argument('--port', type=int, default=int(os.environ.get('BOND_PARSER_PORT') or os.environ.get('MSG_PARSER_PORT') or '18183'))
    args = ap.parse_args(argv)

    pipe = build_pipeline_from_env()
    handler = make_parser_handler(pipe)
    srv = MsgParserHTTPServer((args.host, args.port), handler)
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
