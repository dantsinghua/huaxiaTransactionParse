"""Offline HTTP contract tests. All keys are fixtures; no vendor is contacted."""

import contextlib
import http.client
import importlib.util
import io
import json
from pathlib import Path
import socket
import ssl
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "tokenplan_proxy", ROOT / "scripts/qwen_tokenplan_proxy.py"
)
proxy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(proxy)

UPSTREAM_URL = "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
CONFIG = {
    "upstream_url": UPSTREAM_URL,
    "upstream_api_key": "fixture-vendor-secret",
    "proxy_api_key": "fixture-huaxia-secret",
    "bind": "127.0.0.1",
    "port": 0,
}
AUTH = {"Authorization": "Bearer fixture-huaxia-secret"}
FIRST = b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n'
LAST = b"data: [DONE]\n\n"


class FakeVendor(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.requests.append((self.path, dict(self.headers), json.loads(body)))
        mode = self.server.mode
        if mode == "stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"%x\r\n" % len(FIRST) + FIRST + b"\r\n")
            self.wfile.flush()
            self.server.release.wait(4)
            self.wfile.write(b"%x\r\n" % len(LAST) + LAST + b"\r\n0\r\n\r\n")
            self.wfile.flush()
            return
        if mode == "truncated":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(FIRST) + 100))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(FIRST)
            self.wfile.flush()
            self.close_connection = True
            return
        status = mode if isinstance(mode, int) else 200
        body = (b'{"id":"fixture","choices":[{"message":{"content":"ok"}}]}'
                if status == 200 else b'fixture-vendor-secret private body and headers')
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Secret", "fixture-vendor-secret")
        if status == 302:
            self.send_header("Location", "https://example.invalid/stolen")
        self.end_headers()
        self.wfile.write(body)


class ConfigTests(unittest.TestCase):
    def test_defaults_and_loading_from_synthetic_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            data = {k: v for k, v in CONFIG.items() if k not in ("bind", "port")}
            path.write_text(json.dumps(data), encoding="utf-8")
            config = proxy.load_config(path)
        self.assertEqual(config["upstream_model"], "Qwen3.8-27B")
        self.assertEqual(config["alias"], "Qwen3.8-27B")
        self.assertEqual((config["bind"], config["port"]), ("0.0.0.0", 8080))

    def test_untrusted_urls_and_non_qwen_models_rejected(self):
        for url in (
            "http://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
            UPSTREAM_URL + "/chat/completions", UPSTREAM_URL + "?url=evil",
            UPSTREAM_URL + "#fragment", UPSTREAM_URL.replace(".com/", ".com.evil/"),
            UPSTREAM_URL.replace("https://", "https://user:pass@"),
            "https://127.0.0.1/compatible-mode/v1",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                proxy.validate_config(dict(CONFIG, upstream_url=url))
        for model in ("gpt-4o", "GPT-4o", "claude", "not-qwen", "qwen\r\nInjected: yes"):
            with self.subTest(model=model), self.assertRaises(ValueError):
                proxy.validate_config(dict(CONFIG, upstream_model=model))

    def test_invalid_or_reused_keys_rejected_without_echo(self):
        for changes in (
            {"proxy_api_key": ""}, {"upstream_api_key": ""},
            {"proxy_api_key": CONFIG["upstream_api_key"]},
            {"upstream_api_key": "secret\r\nHeader: secret"},
            {"proxy_api_key": "secret\u4e2d"}, {"port": True}, {"port": 65536},
        ):
            with self.subTest(fields=list(changes)), self.assertRaises(ValueError) as caught:
                proxy.validate_config(dict(CONFIG, **changes))
            self.assertNotIn("secret", str(caught.exception))

    def test_startup_rejects_invalid_synthetic_config_without_echo(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text('{"fixture-vendor-secret": invalid}', encoding="utf-8")
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                result = proxy.main(["--config", str(path)])
        self.assertEqual(result, 1)
        self.assertNotIn("fixture-vendor-secret", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())


class ProxyHTTPTests(unittest.TestCase):
    def setUp(self):
        real_connect = socket.create_connection

        def local_only(address, *args, **kwargs):
            if address[0] != "127.0.0.1":
                raise AssertionError("Offline tests forbid non-loopback connections")
            return real_connect(address, *args, **kwargs)

        guard = patch.object(socket, "create_connection", side_effect=local_only)
        guard.start()
        self.addCleanup(guard.stop)
        self.vendor = ThreadingHTTPServer(("127.0.0.1", 0), FakeVendor)
        self.vendor.requests = []
        self.vendor.mode = "normal"
        self.vendor.release = threading.Event()
        self.vendor_thread = threading.Thread(
            target=self.vendor.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.vendor_thread.start()
        self.tls_calls = []

        def local_transport(host, *, timeout, context):
            self.tls_calls.append((host, context))
            return http.client.HTTPConnection(*self.vendor.server_address, timeout=timeout)

        self.transport = patch.object(proxy, "HTTPSConnection", side_effect=local_transport)
        self.transport.start()
        self.server = proxy.ProxyServer(proxy.validate_config(CONFIG))
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.thread.start()

    def tearDown(self):
        self.vendor.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        self.vendor.shutdown()
        self.vendor.server_close()
        self.vendor_thread.join(2)
        self.transport.stop()

    def connection(self):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=2)
        self.addCleanup(connection.close)
        return connection

    def request(self, method="POST", path="/v1/chat/completions", payload=None, headers=None):
        connection = self.connection()
        body = json.dumps(payload if payload is not None else {
            "model": "Qwen3.8-27B", "messages": []
        }) if method == "POST" else None
        connection.request(method, path, body, AUTH if headers is None else headers)
        response = connection.getresponse()
        data = response.read()
        return response, data

    def test_bearer_required_for_both_api_routes(self):
        for method, path in (("POST", "/v1/chat/completions"), ("GET", "/v1/models")):
            for value in (None, "Basic fixture-huaxia-secret", "Bearer wrong",
                          "Bearer fixture-vendor-secret", "Bearer fixture-huaxia-secret extra"):
                with self.subTest(method=method, value=value):
                    headers = {} if value is None else {"Authorization": value}
                    response, body = self.request(method, path, headers=headers)
                    self.assertEqual(response.status, 401)
                    self.assertEqual(int(response.getheader("Content-Length")), len(body))
                    self.assertNotIn(b"secret", body)
        self.assertEqual(self.vendor.requests, [])

    def test_health_public_models_private_and_local(self):
        response, body = self.request("GET", "/health", headers={})
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(body), {"status": "ok"})
        response, body = self.request("GET", "/v1/models")
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(body)["data"][0]["id"], "Qwen3.8-27B")
        self.assertEqual(self.vendor.requests, [])

    def test_payload_locked_other_fields_preserved_and_tls_verified(self):
        for model in ("Qwen3.8-27B", "Qwen3.8-27B"):
            payload = {"model": model, "enable_thinking": True,
                       "messages": [{"role": "user", "content": "example"}],
                       "stream": False, "max_tokens": 37, "temperature": 0.25}
            response, body = self.request(payload=payload, headers={
                **AUTH, "X-Private": "do-not-forward", "Cookie": "do-not-forward"
            })
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "ok")
            path, headers, sent = self.vendor.requests[-1]
            self.assertEqual(path, "/compatible-mode/v1/chat/completions")
            self.assertEqual(sent, dict(payload, model="Qwen3.8-27B", enable_thinking=False))
            self.assertEqual(headers["Authorization"], "Bearer fixture-vendor-secret")
            self.assertNotIn("X-Private", headers)
            self.assertNotIn("Cookie", headers)
            self.assertIsNone(response.getheader("X-Secret"))
        for host, context in self.tls_calls:
            self.assertEqual(host, "token-plan.cn-beijing.maas.aliyuncs.com")
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    def test_alias_and_gpt_and_other_qwen_requests_rejected(self):
        for model in ("wrong-alias", "gpt-4o", "qwen-plus", "https://example.invalid", None, []):
            with self.subTest(model=model):
                response, _ = self.request(payload={"model": model, "messages": []})
                self.assertEqual(response.status, 400)
        self.assertEqual(self.vendor.requests, [])

    def test_custom_qwen_model_alias_and_missing_thinking_flag(self):
        self.server.config = proxy.validate_config(dict(
            CONFIG, upstream_model="qwen-custom", alias="huaxia-only"
        ))
        for model in ("huaxia-only", "qwen-custom"):
            response, _ = self.request(payload={"model": model, "messages": [
                {"role": "user", "content": "\u534e\u590f"}
            ]})
            self.assertEqual(response.status, 200)
            self.assertEqual(self.vendor.requests[-1][2], {
                "model": "qwen-custom", "enable_thinking": False,
                "messages": [{"role": "user", "content": "\u534e\u590f"}],
            })
        response, _ = self.request(payload={"model": "Qwen3.8-27B"})
        self.assertEqual(response.status, 400)

    def test_stream_arrives_before_upstream_finishes_and_health_is_concurrent(self):
        self.vendor.mode = "stream"
        connection = self.connection()
        connection.request("POST", "/v1/chat/completions", json.dumps({
            "model": "Qwen3.8-27B", "messages": [], "stream": True
        }), AUTH)
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "text/event-stream")
        self.assertEqual(response.read(len(FIRST)), FIRST)
        self.assertFalse(self.vendor.release.is_set())
        health, _ = self.request("GET", "/health", headers={})
        self.assertEqual(health.status, 200)
        self.vendor.release.set()
        self.assertEqual(response.read(), LAST)
        self.assertIs(self.vendor.requests[-1][2]["stream"], True)
        self.assertIs(self.vendor.requests[-1][2]["enable_thinking"], False)

    def test_upstream_errors_keep_status_but_never_leak_body_headers_or_redirect(self):
        for status in (400, 401, 403, 429, 500, 503, 302):
            self.vendor.mode = status
            with self.subTest(status=status):
                response, body = self.request()
                self.assertEqual(response.status, 502 if status == 302 else status)
                self.assertIn("error", json.loads(body))
                self.assertNotIn(b"fixture-vendor-secret", body)
                self.assertNotIn(b"private body", body)
                self.assertIsNone(response.getheader("Location"))
                self.assertIsNone(response.getheader("X-Secret"))
        self.assertEqual(len(self.vendor.requests), 7)

    def test_transport_timeout_and_tls_failure_are_sanitized_non_200(self):
        for error, expected in ((TimeoutError("fixture-vendor-secret"), 504),
                                (ssl.SSLError("fixture-vendor-secret"), 502),
                                (ConnectionRefusedError("fixture-vendor-secret"), 502)):
            with self.subTest(error=type(error).__name__), patch.object(
                proxy, "HTTPSConnection", side_effect=error
            ):
                response, body = self.request()
                self.assertEqual(response.status, expected)
                self.assertNotIn(b"fixture-vendor-secret", body)

    def test_truncated_stream_is_not_clean_success(self):
        self.vendor.mode = "truncated"
        connection = self.connection()
        connection.request("POST", "/v1/chat/completions", json.dumps({
            "model": "Qwen3.8-27B", "messages": [], "stream": True
        }), AUTH)
        response = connection.getresponse()
        with self.assertRaises(http.client.IncompleteRead):
            response.read()

    def raw(self, request):
        with socket.create_connection(self.server.server_address, timeout=2) as client:
            client.sendall(request)
            result = b""
            while True:
                chunk = client.recv(65536)
                if not chunk:
                    return result
                result += chunk

    def test_bad_framing_and_oversized_body_rejected_before_read(self):
        cases = ((b"Content-Length: 16777217\r\n", 413),
                 (b"Content-Length: -1\r\n", 400),
                 (b"Content-Length: 0\r\nContent-Length: 0\r\n", 400),
                 (b"Transfer-Encoding: chunked\r\n", 400), (b"", 411))
        for framing, status in cases:
            with self.subTest(framing=framing):
                response = self.raw(
                    b"POST /v1/chat/completions HTTP/1.1\r\nHost: localhost\r\n"
                    b"Authorization: Bearer fixture-huaxia-secret\r\n" + framing + b"\r\n"
                )
                self.assertTrue(response.startswith(f"HTTP/1.1 {status} ".encode()), response)
                self.assertIn(b"Connection: close", response)
        self.assertEqual(self.vendor.requests, [])

    def test_duplicate_authorization_rejected(self):
        response = self.raw(
            b"GET /v1/models HTTP/1.1\r\nHost: localhost\r\n"
            b"Authorization: Bearer fixture-huaxia-secret\r\n"
            b"Authorization: Bearer fixture-vendor-secret\r\n\r\n"
        )
        self.assertTrue(response.startswith(b"HTTP/1.1 401 "))

    def test_absolute_url_or_query_cannot_select_a_destination(self):
        for path in ("https://example.invalid/v1/chat/completions",
                     "/v1/chat/completions?upstream_url=https://example.invalid"):
            with self.subTest(path=path):
                response, _ = self.request(path=path)
                self.assertEqual(response.status, 404)
        self.assertEqual(self.vendor.requests, [])

    def test_request_body_timeout_and_partial_body_are_non_200(self):
        for partial, expected in ((False, 408), (True, 400)):
            with self.subTest(partial=partial), patch.object(proxy, "CLIENT_TIMEOUT", 0.05):
                with socket.create_connection(self.server.server_address, timeout=2) as client:
                    client.sendall(
                        b"POST /v1/chat/completions HTTP/1.1\r\nHost: localhost\r\n"
                        b"Authorization: Bearer fixture-huaxia-secret\r\n"
                        b"Content-Length: 100\r\n\r\n{}"
                    )
                    if partial:
                        client.shutdown(socket.SHUT_WR)
                    response = http.client.HTTPResponse(client)
                    response.begin()
                    self.assertEqual(response.status, expected)
                    response.read()
        self.assertEqual(self.vendor.requests, [])

    def test_malformed_json_and_non_object_rejected(self):
        for body in (b"{", b"[]", b"null", b"\xff", b'{"temperature":NaN}',
                     b'{"model":"Qwen3.8-27B","stream":"false"}'):
            with self.subTest(body=body):
                connection = self.connection()
                connection.request("POST", "/v1/chat/completions", body, AUTH)
                response = connection.getresponse()
                self.assertEqual(response.status, 400)
                response.read()
        self.assertEqual(self.vendor.requests, [])

    def test_paths_and_logs_do_not_expose_input(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            response, body = self.request("GET", "/fixture-vendor-secret", headers={})
            self.assertEqual(response.status, 404)
            self.assertNotIn(b"fixture-vendor-secret", body)
            response, body = self.request("TRACE", "/fixture-vendor-secret")
            self.assertEqual(response.status, 501)
            self.assertNotIn(b"fixture-vendor-secret", body)
            self.request(payload={"model": "private-body-fixture"})
        self.assertEqual(stderr.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
