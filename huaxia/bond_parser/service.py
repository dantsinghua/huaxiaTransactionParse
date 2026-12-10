"""bond_parser 独立现券解析 HTTP 服务（默认端口 :18183，支持 `/v1/parse/bond`、`/v1/parse/spot`、`/v1/policy` 与 `/healthz`）。"""
from __future__ import annotations

import argparse
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from typing import Any, Mapping

from huaxia.bond_parser.pipeline import BondParserError, BondPipeline
from huaxia.es_sync_fuzzy import EsFuzzyService
from huaxia.msg_parser import RULE_VERSION
from huaxia.msg_parser.errors import ContractError, MsgParserError


class BondParserHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def build_bond_pipeline_from_env(
    env: Mapping[str, Any] | None = None,
    *,
    fuzzy_service: EsFuzzyService | None = None,
) -> BondPipeline:
    return BondPipeline.from_env(env, fuzzy_service=fuzzy_service, driver_mode='http')


def _extract_token(headers: Any) -> str:
    auth = str(headers.get('Authorization') or '').strip()
    if auth.lower().startswith('bearer '):
        return auth[7:].strip()
    x_key = str(headers.get('X-Api-Key') or '').strip()
    return x_key


def make_bond_parser_handler(
    pipeline: BondPipeline,
    *,
    api_key: str | None = None,
    admin_key: str | None = None,
    max_body_bytes: int | None = None,
):
    eff_api_key = (
        str(api_key).strip()
        if api_key is not None
        else str(os.environ.get('BOND_PARSER_API_KEY') or pipeline.config.api_key or '').strip()
    )
    eff_admin_key = (
        str(admin_key).strip()
        if admin_key is not None
        else str(os.environ.get('BOND_PARSER_ADMIN_KEY') or pipeline.config.admin_key or '').strip()
    )
    if max_body_bytes is not None:
        max_body = max(512, int(max_body_bytes))
    else:
        raw_mb = os.environ.get('BOND_PARSER_MAX_BODY_BYTES') or os.environ.get('MSG_PARSER_MAX_BODY_BYTES')
        max_body = max(512, int(raw_mb)) if raw_mb else (16 * 1024 * 1024)

    class BondParserRequestHandler(BaseHTTPRequestHandler):
        server_version = 'HuaxiaBondParser/2.0'

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, body: dict[str, Any], *, extra_headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
            self.send_response(int(status))
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            for hk, hv in (extra_headers or {}).items():
                self.send_header(hk, hv)
            self.end_headers()
            self.wfile.write(raw)

        def _send_error_code(
            self,
            status: int,
            code: str,
            message: str,
            *,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self._send_json(status, {'error': {'code': code, 'message': message}}, extra_headers=extra_headers)

        def _check_api_auth(self) -> bool:
            if not eff_api_key:
                return True
            tok = _extract_token(self.headers)
            if tok and hmac.compare_digest(tok, eff_api_key):
                return True
            self._send_error_code(401, 'UNAUTHORIZED', 'missing or invalid API token')
            return False

        def _check_admin_auth(self) -> bool:
            key = eff_admin_key or eff_api_key
            if not key:
                self._send_error_code(401, 'UNAUTHORIZED', 'admin API key is not configured')
                return False
            tok = _extract_token(self.headers)
            if tok and hmac.compare_digest(tok, key):
                return True
            self._send_error_code(401, 'UNAUTHORIZED', 'missing or invalid admin bearer token')
            return False

        def _read_json_body(self) -> dict[str, Any] | None:
            ctype = str(self.headers.get('Content-Type') or '').lower()
            if ctype and 'application/json' not in ctype:
                self._send_error_code(415, 'UNSUPPORTED_MEDIA_TYPE', 'Content-Type must be application/json')
                return None
            try:
                clen = int(self.headers.get('Content-Length') or '0')
            except ValueError:
                self._send_error_code(400, 'INVALID_CONTENT_LENGTH', 'invalid Content-Length header')
                return None
            if clen <= 0:
                self._send_error_code(400, 'EMPTY_BODY', 'request body must not be empty')
                return None
            if clen > max_body:
                self._send_error_code(413, 'PAYLOAD_TOO_LARGE', f'request body {clen} exceeds max {max_body} bytes')
                return None
            raw = self.rfile.read(clen)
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

        def _handle_policy_update(self) -> None:
            if not self._check_admin_auth():
                return
            body = self._read_json_body()
            if body is None:
                return
            changes = body.get('llm_policy') if isinstance(body.get('llm_policy'), dict) else body
            if not isinstance(changes, dict):
                self._send_error_code(422, 'MISSING_REQUIRED_FIELD', 'llm_policy object is required')
                return
            try:
                status_doc = pipeline.set_policy(
                    changes,
                    actor=str(body.get('actor') or 'admin'),
                    reason=str(body.get('reason') or ''),
                )
                self._send_json(200, status_doc)
            except MsgParserError as exc:
                self._send_json(exc.status, exc.to_error_body())

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split('?', 1)[0]
            if path in ('/healthz', '/readyz', '/v1/health'):
                snap = pipeline.health_snapshot()
                snap.setdefault('rule_version', RULE_VERSION)
                self._send_json(200, snap)
                return
            if path == '/v1/policy':
                if not self._check_admin_auth():
                    return
                self._send_json(200, pipeline.get_policy())
                return
            self._send_error_code(404, 'NOT_FOUND', f'unknown route: {path}')

        def do_PUT(self) -> None:  # noqa: N802
            path = self.path.split('?', 1)[0]
            if path == '/v1/policy':
                self._handle_policy_update()
                return
            self._send_error_code(404, 'NOT_FOUND', f'unknown route: {path}')

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split('?', 1)[0]
            if path == '/v1/policy':
                self._handle_policy_update()
                return
            if path == '/v1/parse/money':
                if not self._check_api_auth():
                    return
                self._send_error_code(
                    501,
                    'MONEY_NOT_ENABLED',
                    'money/repo domain is served by dedicated repo_parser service (:18184 /v1/parse/repo)',
                )
                return
            if path in ('/v1/parse/bond', '/v1/parse/spot'):
                if not self._check_api_auth():
                    return
                body = self._read_json_body()
                if body is None:
                    return
                try:
                    resp = pipeline.parse(body, driver_override='http')
                    self._send_json(200, resp.to_dict())
                except BondParserError as err:
                    hdrs = {'Retry-After': '1'} if err.status == 429 else None
                    self._send_json(err.status, err.to_dict(), extra_headers=hdrs)
                except ContractError as exc:
                    self._send_json(exc.status, exc.to_error_body())
                except MsgParserError as exc:
                    hdrs = {'Retry-After': '1'} if exc.status == 429 else None
                    self._send_json(exc.status, exc.to_error_body(), extra_headers=hdrs)
                except Exception as exc:  # noqa: BLE001
                    self._send_error_code(500, 'INTERNAL_ERROR', f'{type(exc).__name__}:{exc}')
                return
            self._send_error_code(404, 'NOT_FOUND', f'unknown route: {path}')

    return BondParserRequestHandler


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
