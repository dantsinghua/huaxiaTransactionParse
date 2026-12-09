#!/usr/bin/env python3
"""Huaxia-only Qwen Token Plan adapter; Python standard library only.

Run: python3 -B scripts/qwen_tokenplan_proxy.py --config /run/config.json
Config keys: upstream_url, upstream_api_key, proxy_api_key; optional
upstream_model (Qwen3.8-27B), alias (Qwen3.8-27B), bind (0.0.0.0),
port (8080). Mount config read-only; never pass keys on the command line.
Dify base URL: http://<proxy-host>:8080/v1, model: Qwen3.8-27B,
API key: the dedicated proxy_api_key, not the upstream key.

Requests are bounded at 16 MiB. Each HTTP/1.1 response closes its connection;
local JSON has Content-Length and upstream success uses chunked framing.
Chunks are flushed immediately. A failed stream has no terminating chunk,
so clients can distinguish truncation from a complete response. Once HTTP
headers have been sent, the HTTP status cannot be changed retrospectively.
No request, response, header, key or exception detail is logged.
"""

import argparse
import hmac
import json
import re
import socket
import ssl
import sys
from http.client import HTTPException, HTTPSConnection, IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


UPSTREAM_HOST = "token-plan.cn-beijing.maas.aliyuncs.com"
UPSTREAM_URL = "https://" + UPSTREAM_HOST + "/compatible-mode/v1"
UPSTREAM_PATH = "/compatible-mode/v1/chat/completions"
MAX_BODY_BYTES = 16 * 1024 * 1024
CLIENT_TIMEOUT = 30
UPSTREAM_TIMEOUT = 120
CHUNK_BYTES = 64 * 1024


def validate_config(data):
    """Fail closed, with static diagnostics that cannot echo config values."""
    if not isinstance(data, dict):
        raise ValueError("Config must be an object")
    config = {
        "upstream_model": "Qwen3.8-27B",
        "alias": "Qwen3.8-27B",
        "bind": "0.0.0.0",
        "port": 8080,
        **data,
    }
    if config.get("upstream_url") not in (UPSTREAM_URL, UPSTREAM_URL + "/"):
        raise ValueError("Upstream URL is not allowed")
    model = config["upstream_model"]
    if not isinstance(model, str) or not re.fullmatch(r"qwen[A-Za-z0-9._-]*", model, flags=re.IGNORECASE):
        raise ValueError("Only Qwen upstream models are allowed")
    alias = config["alias"]
    if not isinstance(alias, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", alias):
        raise ValueError("Invalid model alias")
    for name in ("upstream_api_key", "proxy_api_key"):
        key = config.get(name)
        if not isinstance(key, str) or not re.fullmatch(r"[!-~]+", key):
            raise ValueError("API keys must be nonempty printable ASCII tokens")
    if hmac.compare_digest(config["upstream_api_key"], config["proxy_api_key"]):
        raise ValueError("Proxy requires a dedicated API key")
    if not isinstance(config["bind"], str) or not config["bind"]:
        raise ValueError("Invalid bind address")
    if type(config["port"]) is not int or not 0 <= config["port"] <= 65535:
        raise ValueError("Invalid port")
    return config


def load_config(path):
    try:
        with open(path, encoding="utf-8") as source:
            return validate_config(json.load(source))
    except (OSError, ValueError, RecursionError):
        raise ValueError("Unable to load a valid proxy config") from None


def reject_constant(value):
    raise ValueError("Invalid JSON constant")


class ProxyServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, config):
        self.config = validate_config(config)
        self.tls_context = ssl.create_default_context()
        super().__init__((self.config["bind"], self.config["port"]), ProxyHandler)

    def handle_error(self, request, client_address):
        # BaseServer's traceback can include request-controlled exception text.
        pass


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "HuaxiaTokenPlanProxy"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(CLIENT_TIMEOUT)

    def log_message(self, format, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        # Also sanitize parser/unsupported-method errors from the base class.
        self.error(code, "HTTP request rejected", "invalid_request_error")

    def json_response(self, status, data):
        body = json.dumps(data, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def error(self, status, message, kind="proxy_error"):
        self.json_response(status, {"error": {"message": message, "type": kind}})

    def authorized(self):
        values = self.headers.get_all("Authorization", [])
        expected = ("Bearer " + self.server.config["proxy_api_key"]).encode("ascii")
        if len(values) != 1 or not hmac.compare_digest(values[0].encode("utf-8"), expected):
            self.error(401, "Invalid proxy API key", "authentication_error")
            return False
        return True

    def do_GET(self):
        if self.path == "/health":
            self.json_response(200, {"status": "ok"})
        elif self.path == "/v1/models":
            if self.authorized():
                self.json_response(200, {"object": "list", "data": [{
                    "id": self.server.config["alias"], "object": "model",
                    "created": 0, "owned_by": "huaxia",
                }]})
        else:
            self.error(404, "Route not found")

    def read_payload(self):
        if self.headers.get_all("Transfer-Encoding"):
            self.error(400, "Transfer-Encoding is not supported")
            return None
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths:
            self.error(411, "Content-Length required")
            return None
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,20}", lengths[0]):
            self.error(400, "Invalid Content-Length")
            return None
        length = int(lengths[0])
        if length > MAX_BODY_BYTES:
            self.error(413, "Request body exceeds limit")
            return None
        try:
            raw = self.rfile.read(length)
        except (socket.timeout, OSError):
            self.error(408, "Request body read failed")
            return None
        if len(raw) != length:
            self.error(400, "Incomplete request body")
            return None
        try:
            payload = json.loads(raw.decode("utf-8"), parse_constant=reject_constant)
            if not isinstance(payload, dict):
                raise ValueError
            model = payload.get("model")
            config = self.server.config
            if not isinstance(model, str) or model not in (config["alias"], config["upstream_model"]):
                raise ValueError
            if "stream" in payload and type(payload["stream"]) is not bool:
                raise ValueError
            payload["model"] = config["upstream_model"]
            payload["enable_thinking"] = False
            return json.dumps(payload, ensure_ascii=True, allow_nan=False).encode("utf-8")
        except (ValueError, UnicodeError, RecursionError):
            self.error(400, "Invalid JSON payload or model", "invalid_request_error")
            return None

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.error(404, "Route not found")
            return
        if not self.authorized():
            return
        body = self.read_payload()
        if body is not None:
            self.forward(body)

    def forward(self, body):
        upstream = None
        response_started = False
        self.close_connection = True
        try:
            # Direct HTTPS avoids proxy env vars, arbitrary destinations and redirects.
            upstream = HTTPSConnection(
                UPSTREAM_HOST, timeout=UPSTREAM_TIMEOUT, context=self.server.tls_context
            )
            upstream.request("POST", UPSTREAM_PATH, body=body, headers={
                "Authorization": "Bearer " + self.server.config["upstream_api_key"],
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Accept-Encoding": "identity",
                "Connection": "close",
            })
            response = upstream.getresponse()
            if response.status != 200:
                status = response.status if 400 <= response.status <= 599 else 502
                self.error(status, "Upstream request failed", "upstream_error")
                return
            content_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type not in ("application/json", "text/event-stream"):
                self.error(502, "Invalid upstream response", "upstream_error")
                return
            # read1 returns available data instead of waiting for a full 64 KiB.
            chunk = response.read1(CHUNK_BYTES)
            if not chunk:
                self.error(502, "Empty upstream response", "upstream_error")
                return
            response_started = True
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            if content_type == "text/event-stream":
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            while chunk:
                self.wfile.write(format(len(chunk), "x").encode("ascii") + b"\r\n")
                self.wfile.write(chunk)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
                chunk = response.read1(CHUNK_BYTES)
            if response.length not in (None, 0):
                raise IncompleteRead(b"")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (OSError, HTTPException, ValueError) as error:
            if not response_started:
                status = 504 if isinstance(error, TimeoutError) else 502
                self.error(status, "Upstream connection failed", "upstream_error")
            # After headers, close without a final chunk: never forge a complete stream.
        finally:
            if upstream is not None:
                upstream.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Huaxia Qwen Token Plan proxy")
    parser.add_argument("--config", default="/run/config.json", help="Read-only JSON config path")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        with ProxyServer(config) as server:
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (ValueError, OSError):
        print("Proxy startup failed; check config and bind address.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
