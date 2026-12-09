"""Run read-only preflight probes and synthetic batches against a designated test receiver."""
import base64
import hashlib
import http.client
import ipaddress
import json
import os
import re
import secrets
import ssl
import struct
import sys
import time
import unicodedata
import uuid
import zlib
from contextlib import closing
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from urllib import error, parse, request

MAX_RESPONSE = 16 * 1024 * 1024
PRIVATE_NETS = tuple(ipaddress.ip_network(s) for s in
                     ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))


class TransportError(Exception):
    """The code is a fixed value controlled by this module, never a remote response."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def guarded(code):
    """Isolate driver, OS, response and credential errors at each public boundary."""
    def decorate(fn):
        @wraps(fn)
        def safe(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except TransportError:
                raise
            except Exception:
                raise TransportError(code) from None
        return safe
    return decorate


def require(value, code):
    if not value:
        raise TransportError(code)


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def require_private_peer(connection):
    ip = ipaddress.ip_address(connection.sock.getpeername()[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if not (ip.is_loopback or any(ip in net for net in PRIVATE_NETS)):
        connection.close()
        raise TransportError("PRIVATE_ENDPOINT_REQUIRED")


class PrivateConnection(http.client.HTTPConnection):
    def connect(self):
        super().connect()
        require_private_peer(self)


class PrivateHTTP(request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(PrivateConnection, req)


class PrivateTLSConnection(http.client.HTTPSConnection):
    def connect(self):
        super().connect()
        require_private_peer(self)


class PrivateHTTPS(request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(PrivateTLSConnection, req, context=self._context)


def endpoint(url, path=None):
    parts = parse.urlsplit(url)
    require(parts.scheme in {"http", "https"} and parts.hostname and parts.username is None
            and parts.password is None and not parts.query and not parts.fragment
            and not re.search(r"[\x00-\x20\x7f]", url), "ENDPOINT_INVALID")
    port = parts.port
    require(port is None or 0 < port < 65536, "ENDPOINT_INVALID")
    if path is not None:
        require(parts.path == path, "ENDPOINT_PATH_INVALID")
    return url


def opener(client_cert=False, internal=False):
    ctx = ssl.create_default_context(cafile=os.environ.get("HTTP_CA_FILE") or None)
    if client_cert:
        cert, key = (os.environ.get(k) for k in ("RECEIVER_CLIENT_CERT", "RECEIVER_CLIENT_KEY"))
        require(bool(cert) == bool(key), "TLS_PAIR_REQUIRED")
        if cert:
            require(Path(cert).is_absolute() and Path(key).is_absolute(), "TLS_PATH_INVALID")
            ctx.load_cert_chain(cert, key, password=b"")
    handler = PrivateHTTPS if internal else request.HTTPSHandler
    return request.build_opener(request.ProxyHandler({}), NoRedirect(), PrivateHTTP(), handler(context=ctx))


def encode(data):
    return json.dumps(data, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")


def json_request(client, url, auth, timeout, payload=None):
    headers = {"Accept": "application/json"}
    if auth:
        headers["Authorization"] = auth
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = request.Request(url, data=payload, headers=headers)
    with client.open(req, timeout=timeout) as stream:
        body = stream.read(MAX_RESPONSE + 1)
        require(len(body) <= MAX_RESPONSE, "RESPONSE_TOO_LARGE")
        result = json.loads(body)
        require(isinstance(result, dict), "RESPONSE_INVALID")
        return result


def sql_id(value):
    return hashlib.sha256(value.encode("utf-8")).digest()


def token(value):
    require(isinstance(value, str) and value and all(33 <= ord(c) <= 126 for c in value),
            "SOURCE_TOKEN_INVALID")
    return value


def fixture_mapping(actual, expected):
    # Check the reusable index contract, including exact-match subfields and strict nested types.
    if not isinstance(actual, dict):
        return False
    for key, val in expected.items():
        if isinstance(val, dict):
            if not fixture_mapping(actual.get(key), val):
                return False
        elif actual.get(key) != val:
            return False
    return True


def image_canary():
    """Generate an OCR-only challenge: the random digits do not appear in any request text or ID."""
    # Pre-rendered numeral pixels (32 x 60 per digit); no fonts or image libraries required on the target.
    glyphs = zlib.decompress(base64.b64decode(
        "eNq9lUFuKyEMhskbqbN7HIGepCzevcpEXfRaVFn0GuQG7uohleL+BiYZ0rSqKlGibxQBxja2MfM3Bxlm"
        "PzMvE7PacZ49J0OuYKOL5XuGOJuOeG+I7npkbrvn4ozybTpEn+gt+sUOsWf0iNCxGM6qcQPuMZd/AaVs"
        "x+jhNSfcb1RKcFGTjYjwazVIY8cVZF7WE4iwkUBwOAzLe4BYZcQq6XqX15Z1k1ZKbxnvr4G/M/Q2n613"
        "r0yu+pGuELFG1Xi/qznop/qffVtbZT8LajL/secFF0HQR9BLRf9U8mz8mNqlN9I/mCwcYD44Ng7gGTwC"
        "XcmmkuwBN1EhrhxBUMpswSH8NeNHQh53fBLZE7c1J6QOsB9z3r31OWG+iq3safF1fXyRK6NLOCKeQSGP"
        "lLwdCHM61VbJ3pbBKyRPetRMYWJCDhPkaA6OdLRk8H5bQd7knrhiBbzR2JsgkyFb9C67Whc0voRxv2aD"
        "7T2l1UtwbDy13HsAj425f8rOoewvbT0qXBy1Hjd6BH3uvZKbOpS+GG20l7132zuzDrVvtt59kt307A+9"
        "+tyPTdmDX5FBDeUS46naM9Rf6b1SN2Iz6lF7hCPAZvgMr4mFtGJ6IuwWCDkaDGRNVn8AGvjy13C42wQ5"
        "XcmbwNnti96M2s3Sjpaf1e87d6quxA=="
    ))
    marker = "".join(secrets.choice("23456789") for _ in range(6))
    border = 14
    width, height = 32 * len(marker) + 2 * border, 60 + 2 * border
    pixels = bytearray(b"\xff" * (width * height))
    for i, digit in enumerate(marker):
        for y in range(60):
            row = (int(digit) * 60 + y) * 4
            for x in range(32):
                if not glyphs[row + x // 8] & (128 >> (x % 8)):
                    pixels[(border + y) * width + border + 32 * i + x] = 0

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    rows = b"".join(b"\x00" + pixels[n:n + width] for n in range(0, len(pixels), width))
    data = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">2I5B", width, height, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))
    return marker, {"status": "available", "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                    "data_base64": base64.b64encode(data).decode("ascii")}


class Transport:
    @guarded("CONFIG_INVALID")
    def __init__(self, receiver_root, env_file, *, database, index, receiver_url, lookup_url,
                 namespace, timeout=120, source_id=None, source_key=None):
        self.root = Path(receiver_root).resolve(strict=True)
        self.env = Path(env_file).resolve(strict=True)
        self.database, self.index = database, index
        self.receiver_url = endpoint(receiver_url, "/v1/qidian/batches")
        self.lookup_url = endpoint(lookup_url, "/v1/entities/fuzzy-match")
        require(re.fullmatch(r"hxat-[0-9a-f]{32}", namespace), "NAMESPACE_INVALID")
        require(0 < timeout <= 1800, "TIMEOUT_INVALID")
        self.namespace, self.timeout = namespace, float(timeout)
        require((self.root / "runtime/mysql_store.py").is_file() and (self.root / "envfile.py").is_file(),
                "RECEIVER_ROOT_INVALID")
        sys.path.insert(0, str(self.root))
        from envfile import load_env
        load_env(self.env)
        self.source_id = source_id
        self.source_key = source_key

    @guarded("CONFIG_INVALID")
    def gate_config(self):
        from runtime.es_search import es_authorization, load_es
        from runtime.mysql_store import mysql_options_from_env
        from runtime.service import BankClient, Downstream

        # Require a separate, deliberately selected destination; credentials are never echoed.
        require(self.database and self.database == os.environ.get("MYSQL_DATABASE"), "DATABASE_IDENTITY_MISMATCH")
        require(self.index and self.index == os.environ.get("ES_INDEX"), "INDEX_IDENTITY_MISMATCH")
        self.mysql = mysql_options_from_env()
        self.http = opener()
        self.lookup_http = opener(internal=True)
        self.receiver_http = opener(client_cert=True)
        require(not os.environ.get("RECEIVER_CLIENT_CERT") or self.receiver_url.startswith("https://"),
                "TLS_REQUIRES_HTTPS")
        self.dify = BankClient(self.http)
        self.es = load_es(self.http)
        require(self.es is not None, "ES_REQUIRED")
        self.es_auth = es_authorization(self.es.key) if self.es.key else None
        Downstream(self.http)  # Validate the actual worker's downstream configuration without calling it.
        self.source_id = self.source_id or os.environ.get("QIDIAN_SOURCE_ID")
        source_token = self.source_key
        sources = os.environ.get("QIDIAN_SOURCE_KEYS_JSON", "").strip()
        if sources:
            registered = json.loads(sources)
            require(isinstance(registered, dict), "SOURCE_CONFIG_INVALID")
            if self.source_id is None and len(registered) == 1:
                self.source_id = next(iter(registered))
        else:
            registered = {os.environ.get("QIDIAN_SOURCE_ID"): os.environ.get("QIDIAN_API_KEY")}
        if source_token is None:
            source_token = registered.get(self.source_id)
        require(self.source_id and not re.search(r"[\x00-\x1f]", self.source_id), "SOURCE_ID_REQUIRED")
        self.auth = "Bearer " + token(source_token)
        require(registered.get(self.source_id) == source_token, "SOURCE_TOKEN_MISMATCH")
        return {"configured": True, "test_database_selected": True, "test_index_selected": True}

    def _store(self):
        import pymysql
        from runtime.mysql_store import MySQLStore
        connection = pymysql.connect(**self.mysql)
        try:
            with connection.cursor() as cur:
                cur.execute("START TRANSACTION READ ONLY")
                cur.execute("SELECT DATABASE() AS selected_db")
                require(cur.fetchone()["selected_db"] == self.database, "DATABASE_IDENTITY_MISMATCH")
        except Exception:
            connection.close()
            raise
        return MySQLStore(connection)

    @guarded("SCHEMA_INVALID")
    def gate_schema(self):
        from runtime import outbox
        with closing(self._store()) as store:
            store.check_schema()
            outbox.check_schema(store)
            with store.db.cursor() as cur:
                cur.execute("SELECT INDEX_NAME AS idx, COLUMN_NAME AS col FROM information_schema.statistics "
                            "WHERE table_schema=DATABASE() AND table_name='hx_runs' AND NON_UNIQUE=0 "
                            "ORDER BY INDEX_NAME,SEQ_IN_INDEX")
                indexes = {}
                for row in cur:
                    indexes.setdefault(row["idx"], []).append(row["col"])
                require(["message_key"] in indexes.values(), "SCHEMA_RUN_UNIQUENESS_MISSING")
                cur.execute("SELECT TABLE_NAME AS tbl,COLUMN_NAME AS col,REFERENCED_TABLE_NAME AS ref, "
                            "REFERENCED_COLUMN_NAME AS target FROM information_schema.key_column_usage "
                            "WHERE table_schema=DATABASE() AND referenced_table_schema=DATABASE() "
                            "AND table_name IN ('hx_messages','hx_runs','hx_revisions')")
                references = {(r["tbl"], r["col"], r["ref"], r["target"]) for r in cur}
                require({("hx_messages", "scope_key", "hx_conversations", "scope_key"),
                         ("hx_runs", "message_key", "hx_messages", "message_key"),
                         ("hx_revisions", "message_key", "hx_messages", "message_key")} <= references,
                        "SCHEMA_FOREIGN_KEYS_MISSING")
        return {"innodb_schema": True, "inbox_and_outbox": True}

    @guarded("DIFY_CHECK_FAILED")
    def gate_dify(self):
        self.dify.check_name()
        parameters = self.dify._request("/parameters", None)
        forms = parameters.get("user_input_form")
        require(isinstance(forms, list), "DIFY_INPUT_CONTRACT_INVALID")
        names = {field.get("variable") for item in forms if isinstance(item, dict)
                 for field in item.values() if isinstance(field, dict)}
        require({"message_json", "history_json", "state_json", "images"} <= names, "DIFY_INPUT_CONTRACT_INVALID")
        return {"app_name_matches": True, "required_inputs_present": True}

    @guarded("ES_INDEX_CHECK_FAILED")
    def gate_es(self, fixture_ids=(), *, documents=None, checksum=None):
        self.es.ping()
        base = self.es.base + "/" + parse.quote(self.index, safe="")
        response = json_request(self.http, base + "/_mapping", self.es_auth, self.es.timeout)
        require(set(response) == {self.index}, "INDEX_IDENTITY_MISMATCH")
        expected = json.loads((self.root / "runtime/entity_index.json").read_bytes())["mappings"]
        mapping = response[self.index].get("mappings")
        require(fixture_mapping(mapping, expected), "ES_MAPPING_MISMATCH")
        ids = list(dict.fromkeys(fixture_ids))
        expected_docs = None
        require((documents is None) == (checksum is None), "ES_FIXTURE_CONTRACT_INVALID")
        if documents is not None:
            require(isinstance(checksum, str) and re.fullmatch("[0-9a-f]{64}", checksum)
                    and mapping.get("_meta", {}).get("huaxia_accuracy_fixture") == checksum,
                    "ES_FIXTURE_IDENTITY_MISMATCH")
            expected_docs = {d["entity_id"]: d for d in documents}
            require(set(expected_docs) == set(ids) and bool(ids), "ES_FIXTURE_CONTRACT_INVALID")
            count = json_request(self.http, base + "/_count", self.es_auth, self.es.timeout)
            require(type(count.get("count")) is int and count["count"] == len(expected_docs)
                    and count.get("_shards", {}).get("failed") == 0, "ES_FIXTURE_COUNT_MISMATCH")
        if ids:
            rows = json_request(self.http, base + "/_mget", self.es_auth, self.es.timeout,
                                encode({"ids": ids})).get("docs")
            require(isinstance(rows, list) and len(rows) == len(ids), "ES_FIXTURES_MISSING")
            for expected_id, row in zip(ids, rows):
                require(isinstance(row, dict) and row.get("_index") == self.index
                        and row.get("_id") == expected_id and row.get("found") is True, "ES_FIXTURES_MISSING")
                doc = row.get("_source")
                require(isinstance(doc, dict) and doc.get("entity_id") == expected_id and doc.get("active") is True
                        and doc.get("reviewed") is True and doc.get("status") == "active", "ES_FIXTURES_INVALID")
                if expected_docs is not None:
                    require(json.dumps(doc, sort_keys=True, allow_nan=False) ==
                            json.dumps(expected_docs[expected_id], sort_keys=True, allow_nan=False),
                            "ES_FIXTURE_SOURCE_MISMATCH")
        return {"es_7_17": True, "mapping_matches": True, "visible_fixture_ids": len(ids)}

    @guarded("ES_LOOKUP_INVALID")
    def lookup(self, query):
        value = json_request(self.lookup_http, self.lookup_url, self.auth, self.timeout, encode(query))
        require(value.get("protocol") == "huaxia.entity-fuzzy.v1" and isinstance(value.get("matches"), list),
                "ES_LOOKUP_INVALID")
        return value

    @guarded("ES_LOOKUP_PROBE_FAILED")
    def gate_lookup(self, query, expected_entity_id):
        value = self.lookup(query)
        matches = value["matches"]
        require(any(isinstance(m, dict) and m.get("entity_id") == expected_entity_id for m in matches),
                "ES_LOOKUP_PROBE_MISS")
        return {"verified_match": True}

    def _send(self, messages):
        batch_id = uuid.uuid4().hex
        body = {"protocol": "huaxia.qidian.v1", "source_id": self.source_id, "batch_id": batch_id,
                "status": {"client_running": True, "logged_in": None, "online": None, "account_id": None,
                           "observed_at": datetime.now(timezone.utc).isoformat(), "capture_status": "uat",
                           "source_mode": "synthetic_acceptance"}, "messages": messages}
        payload = encode(body)
        try:
            ack = json_request(self.receiver_http, self.receiver_url, self.auth, self.timeout, payload)
        except error.HTTPError:
            raise TransportError("RECEIVER_HTTP_ERROR") from None
        require(all(ack.get(k) == body[k] for k in ("protocol", "source_id", "batch_id"))
                and ack.get("accepted") is True, "RECEIVER_ACK_MISMATCH")
        from runtime.outbox import digest
        with closing(self._store()) as store, store.db.cursor() as cur:
            cur.execute("SELECT source_id,batch_id,message_count FROM hx_received_batches WHERE batch_key=%s",
                        (digest([self.source_id, batch_id]),))
            row = cur.fetchone()
        require(row and row["source_id"] == self.source_id and row["batch_id"] == batch_id
                and row["message_count"] == len(messages), "MYSQL_BATCH_MISMATCH")
        return batch_id

    @guarded("RECEIVER_CHECK_FAILED")
    def gate_heartbeat(self):
        self._send([])
        return {"received_http_ack": True, "confirmed_mysql_batch": True}

    def _result(self, message):
        mid = message.get("message_id")
        for key in ("message_id", "conversation_id"):
            require(isinstance(message.get(key), str) and message[key].startswith(self.namespace + "-"),
                    "TEST_SCOPE_MISMATCH")
        if message.get("reply_to_message_id"):
            ref = message["reply_to_message_id"]
            require(isinstance(ref, str) and ref.startswith(self.namespace + "-"), "TEST_SCOPE_MISMATCH")
        require(isinstance(message.get("source_account_id"), str), "TEST_SCOPE_MISMATCH")
        from runtime.outbox import digest
        delivery = digest(["huaxia.results.v1", message["source_account_id"], message["conversation_id"], mid]).hex()
        self._send([message])
        deadline = time.monotonic() + self.timeout
        while True:
            with closing(self._store()) as store, store.db.cursor() as cur:
                cur.execute("""
                    SELECT m.message_id,m.status,m.error,m.parsed_json,r.run_id,r.result_json,o.payload_json
                    FROM hx_messages m LEFT JOIN hx_runs r ON r.message_key=m.message_key AND r.message_id=m.message_id
                    LEFT JOIN hx_result_outbox o ON o.delivery_id=%s
                    WHERE m.message_key=%s
                    """, (delivery, sql_id(mid)))
                row = cur.fetchone()
            require(row and row["message_id"] == mid, "MYSQL_RESULT_INCONSISTENT")
            if row["error"] is not None:
                raise TransportError("DIFY_RUNTIME_FAILED")
            if row["run_id"] and row["result_json"] and row["payload_json"]:
                full = json.loads(row["result_json"])
                envelope = json.loads(row["payload_json"])
                public = json.loads(row["parsed_json"])
                require(isinstance(full, dict) and isinstance(public, dict) and isinstance(envelope, dict)
                        and full.get("message_id") == public.get("message_id") == envelope.get("message_id") == mid
                        and envelope.get("protocol") == "huaxia.results.v1" and envelope.get("delivery_id") == delivery
                        and {k: v for k, v in full.items() if k != "state"} == public == envelope.get("result"),
                        "MYSQL_RESULT_INCONSISTENT")
                return full, public, row["run_id"]
            if time.monotonic() >= deadline:
                raise TransportError("PARSE_TIMEOUT")
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))

    @guarded("MESSAGE_EXECUTION_FAILED")
    def run_message(self, message):
        _, public, _ = self._result(message)
        return public

    @guarded("DIFY_CANARY_FAILED")
    def gate_parse(self):
        marker, image = image_canary()
        mid = self.namespace + "-vision-probe"
        message = {"message_id": mid, "source_account_id": self.namespace + "-account",
                   "conversation_id": self.namespace + "-vision-conversation", "sender_id": self.namespace + "-peer",
                   "message_time": datetime.now(timezone.utc).isoformat(), "message_direction": "received",
                   "raw_text": "", "content_type": "image", "source_text_complete": True, "original_images": [image]}
        full, public, run_id = self._result(message)
        src = full.get("state", {}).get("sources", {}).get(mid, {})
        actual = unicodedata.normalize("NFKC", src.get("raw_text") or "")
        require(marker in re.sub(r"\s+", "", actual), "VISION_CANARY_MISMATCH")
        require(public.get("processing_status") in ("ok", "needs_clarification")
                and public.get("conversation_id") == message["conversation_id"], "DIFY_CANARY_CONTRACT_INVALID")
        require(isinstance(run_id, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", run_id), "DIFY_RUN_ID_INVALID")
        detail = self.dify._request("/workflows/run/" + run_id, None)
        require(detail.get("id") == run_id and detail.get("status") == "succeeded"
                and isinstance(detail.get("workflow_id"), str) and detail["workflow_id"], "DIFY_RUN_NOT_CONFIRMED")
        return {"matching_receiver_result": True, "outbox_result_committed": True,
                "vision_canary": True, "dify_run_confirmed": True}
