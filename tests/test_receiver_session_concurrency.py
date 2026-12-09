"""接收端（receiver）按会话（a1-b1 / a1-b2 / a1-b3）并行、同会话严格串行与 Outbox 保序投递回归测试。"""
import copy
import hashlib
import json
import sys
import threading
import time
import types
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "deploy" / "intranet") not in sys.path:
    sys.path.insert(0, str(ROOT / "deploy" / "intranet"))


def _ensure_pymysql_importable():
    try:
        import pymysql  # noqa: F401
        return
    except ImportError:
        stub = types.ModuleType("pymysql")
        cursors = types.ModuleType("pymysql.cursors")
        err = types.ModuleType("pymysql.err")

        class DictCursor:
            pass

        class IntegrityError(Exception):
            pass

        cursors.DictCursor = DictCursor
        err.IntegrityError = IntegrityError
        stub.cursors = cursors
        stub.err = err
        stub.connect = lambda **kwargs: None
        sys.modules["pymysql"] = stub
        sys.modules["pymysql.cursors"] = cursors
        sys.modules["pymysql.err"] = err


_ensure_pymysql_importable()

from huaxia.context_engine import initial_state  # noqa: E402
from huaxia.context_store import scope_key  # noqa: E402
from runtime import feed, outbox, service  # noqa: E402
from runtime.mysql_store import MySQLStore, _invalidated_lease_id  # noqa: E402


def _make_msg(account_id: str, peer_id: str, seq: int, text: str, images=None) -> dict:
    msg = {
        "message_id": f"{account_id}-{peer_id}-m{seq}",
        "source_account_id": account_id,
        "conversation_id": peer_id,
        "sender_id": peer_id,
        "sender_name": peer_id,
        "message_time": f"2026-12-08T09:00:{seq:02d}+08:00",
        "message_direction": "received",
        "raw_text": text,
        "content_type": "mixed" if images else "text",
        "source_sequence": seq,
        "source_text_complete": True,
    }
    if images is not None:
        msg["original_images"] = images
    return msg


class ThreadSafeSessionStoreDB:
    """线程安全的内存事务库，完整实现 hx_conversations / hx_messages / hx_result_outbox 会话租约与队头保序语义。"""

    def __init__(self):
        self.lock = threading.RLock()
        self.now = datetime(2026, 12, 8, 1, 0, 0, tzinfo=timezone.utc)
        self.conversations = {}
        self.messages = {}
        self.outbox_rows = {}
        self.runs = {}

    def ingest(self, messages):
        with self.lock:
            for message in messages:
                mid = message["message_id"]
                skey = scope_key(message)
                if skey not in self.conversations:
                    self.conversations[skey] = {
                        "scope_key": skey,
                        "version": 0,
                        "state": copy.deepcopy(initial_state(message)),
                        "lease_id": None,
                        "lease_until": None,
                        "updated_at": self.now,
                    }
                if mid in self.messages:
                    old = self.messages[mid]
                    new_imgs = copy.deepcopy(message.get("original_images"))
                    changed_images = bool(new_imgs) and new_imgs != old["original_images"]
                    if new_imgs is not None:
                        old["original_images"] = new_imgs
                    if changed_images:
                        # 与 MySQLStore._ingest 一致：将活跃租约标记为失效（!前缀），保留 lease_until 屏障直至该活跃 worker 自行退出
                        cur_lease = self.conversations[skey]["lease_id"]
                        if cur_lease is not None:
                            self.conversations[skey]["lease_id"] = _invalidated_lease_id(cur_lease)
                    continue
                self.messages[mid] = {
                    "message_id": mid,
                    "message_key": hashlib.sha256(mid.encode("utf-8")).digest(),
                    "scope_key": skey,
                    "occurred_at": message["message_time"],
                    "source_sequence": message.get("source_sequence", 0),
                    "received_at": self.now,
                    "raw": copy.deepcopy({k: v for k, v in message.items() if k != "original_images"}),
                    "original_images": copy.deepcopy(message.get("original_images")),
                    "source_complete": message.get("source_text_complete", True),
                    "status": "pending",
                    "parsed": None,
                    "attempts": 0,
                }


class ThreadSafeSessionStoreHandle:
    """每个 worker 线程独立持有的 Store 句柄，共享底层 ThreadSafeSessionStoreDB。"""

    def __init__(self, db: ThreadSafeSessionStoreDB):
        self._shared = db

    def close(self):
        return None

    def has_pending(self):
        with self._shared.lock:
            return any(m["status"] == "pending" for m in self._shared.messages.values())

    def claim(self, scope=None, lease_seconds=180, exclude_scopes=()):
        excluded = set(exclude_scopes or ())
        with self._shared.lock:
            now = self._shared.now
            candidates = []
            for skey, conv in self._shared.conversations.items():
                if scope and skey != scope:
                    continue
                if not scope and skey in excluded:
                    continue
                if conv["lease_until"] is not None and conv["lease_until"] > now:
                    continue
                has_msg = any(
                    m["scope_key"] == skey and m["status"] == "pending"
                    for m in self._shared.messages.values()
                )
                if has_msg:
                    candidates.append(conv)
            if not candidates:
                return None
            candidates.sort(key=lambda c: (c["updated_at"], c["scope_key"]))
            conv = candidates[0]
            skey = conv["scope_key"]
            pending = [
                m for m in self._shared.messages.values()
                if m["scope_key"] == skey and m["status"] == "pending"
            ]
            pending.sort(key=lambda m: (m["occurred_at"], m["source_sequence"], m["received_at"], m["message_key"]))
            row = pending[0]
            lease = uuid4().hex
            conv["lease_id"] = lease
            conv["lease_until"] = now + timedelta(seconds=lease_seconds)
            row["attempts"] += 1

            history_rows = [
                m for m in self._shared.messages.values()
                if m["scope_key"] == skey
                and m["status"] in ("processed", "needs_review")
                and m["parsed"] is not None
                and (m["occurred_at"], m["source_sequence"], m["received_at"], m["message_key"])
                < (row["occurred_at"], row["source_sequence"], row["received_at"], row["message_key"])
            ]
            history_rows.sort(key=lambda m: (m["occurred_at"], m["source_sequence"], m["received_at"], m["message_key"]))
            msg = copy.deepcopy(row["raw"])
            if row["original_images"] is not None:
                msg["original_images"] = copy.deepcopy(row["original_images"])
            msg["source_text_complete"] = bool(row["source_complete"])
            return {
                "scope_key": skey,
                "lease_id": lease,
                "version": conv["version"],
                "message": msg,
                "state": copy.deepcopy(conv["state"]),
                "history": [copy.deepcopy(h["raw"]) for h in history_rows[-16:]],
                "attempts": row["attempts"],
            }

    def commit_result(self, claim, response, elapsed_seconds, run_id=None):
        with self._shared.lock:
            now = self._shared.now
            skey = claim["scope_key"]
            mid = claim["message"]["message_id"]
            conv = self._shared.conversations.get(skey)
            inv_lease = _invalidated_lease_id(claim.get("lease_id"))
            if (
                not conv
                or conv["lease_until"] is None
                or conv["lease_until"] <= now
                or conv["lease_id"] != claim["lease_id"]
                or conv["version"] != claim["version"]
                or conv["state"] != claim["state"]
            ):
                if conv and conv["lease_id"] is None:
                    conv["lease_until"] = None
                elif conv and inv_lease and conv["lease_id"] == inv_lease:
                    conv["lease_id"] = None
                    conv["lease_until"] = None
                raise ValueError("STALE_RESPONSE_NOT_COMMITTED")
            row = self._shared.messages[mid]
            if row["status"] != "pending":
                raise ValueError("STALE_RESPONSE_NOT_COMMITTED")
            conv["version"] = response["state"]["version"]
            conv["state"] = copy.deepcopy(response["state"])
            conv["lease_id"] = None
            conv["lease_until"] = None
            conv["updated_at"] = now
            public = {k: v for k, v in response.items() if k != "state"}
            row["status"] = "processed"
            row["parsed"] = copy.deepcopy(public)
            rid = run_id or uuid4().hex
            self._shared.runs[rid] = copy.deepcopy(response)
            delivery_id = outbox.digest([
                "huaxia.results.v1",
                claim["message"]["source_account_id"],
                claim["message"]["conversation_id"],
                mid,
            ]).hex()
            payload = {
                "protocol": "huaxia.results.v1",
                "delivery_id": delivery_id,
                "message_id": mid,
                "result": public,
            }
            self._shared.outbox_rows[delivery_id] = {
                "delivery_id": delivery_id,
                "message_id": mid,
                "payload_json": outbox.canonical(payload),
                "status": "pending",
                "attempts": 0,
                "available_at": now,
                "lease_id": None,
                "last_error": None,
                "created_at": now,
            }

    def release(self, claim, backoff_seconds=0):
        delay = int(backoff_seconds or 0)
        inv_lease = _invalidated_lease_id(claim.get("lease_id"))
        with self._shared.lock:
            conv = self._shared.conversations.get(claim["scope_key"])
            if conv and conv["lease_id"] is not None and conv["lease_id"] in (claim["lease_id"], inv_lease):
                conv["lease_id"] = None
                conv["lease_until"] = (
                    self._shared.now + timedelta(seconds=delay) if delay > 0 else None
                )

    def fail(self, claim, error, retry=True):
        inv_lease = _invalidated_lease_id(claim.get("lease_id"))
        with self._shared.lock:
            now = self._shared.now
            conv = self._shared.conversations.get(claim["scope_key"])
            if not conv or not conv["lease_until"] or conv["lease_until"] <= now or conv["lease_id"] != claim["lease_id"]:
                if conv and conv["lease_id"] is None:
                    conv["lease_until"] = None
                elif conv and inv_lease and conv["lease_id"] == inv_lease:
                    conv["lease_id"] = None
                    conv["lease_until"] = None
                return
            conv["lease_id"] = None
            conv["lease_until"] = None
            row = self._shared.messages[claim["message"]["message_id"]]
            row["status"] = "pending" if retry else "needs_review"
            row["error"] = error


def _claim_outbox_from_shared(store_handle: ThreadSafeSessionStoreHandle, lease_seconds: int, exclude_scopes=()):
    db = store_handle._shared
    excluded = set(exclude_scopes or ())
    with db.lock:
        now = db.now
        due = []
        for row in db.outbox_rows.values():
            if row["status"] != "pending" or row["available_at"] > now:
                continue
            msg = db.messages.get(row["message_id"])
            skey = msg["scope_key"] if msg else None
            if skey and skey in excluded:
                continue
            if msg is not None:
                earlier_pending = any(
                    o2["status"] == "pending"
                    and db.messages[o2["message_id"]]["scope_key"] == skey
                    and (
                        db.messages[o2["message_id"]]["occurred_at"],
                        db.messages[o2["message_id"]]["source_sequence"],
                        db.messages[o2["message_id"]]["received_at"],
                        db.messages[o2["message_id"]]["message_key"],
                    ) < (
                        msg["occurred_at"],
                        msg["source_sequence"],
                        msg["received_at"],
                        msg["message_key"],
                    )
                    for o2 in db.outbox_rows.values()
                    if o2["message_id"] in db.messages
                )
                if earlier_pending:
                    continue
            due.append((row, skey))
        if not due:
            return None
        due.sort(key=lambda pair: (pair[0]["available_at"], pair[0]["delivery_id"]))
        chosen, skey = due[0]
        lease_id = uuid4().hex
        chosen["lease_id"] = lease_id
        chosen["attempts"] += 1
        chosen["available_at"] = now + timedelta(seconds=lease_seconds)
        return {
            "delivery_id": chosen["delivery_id"],
            "payload_json": chosen["payload_json"],
            "attempts": chosen["attempts"],
            "lease_id": lease_id,
            "scope_key": skey,
        }


def _finish_outbox_in_shared(store_handle: ThreadSafeSessionStoreHandle, row, error=None):
    db = store_handle._shared
    with db.lock:
        target = db.outbox_rows.get(row["delivery_id"])
        if not target or target["lease_id"] != row["lease_id"]:
            return
        if error is None:
            target["status"] = "delivered"
            target["lease_id"] = None
            target["last_error"] = None
        else:
            delay = min(3600, 5 * (2 ** min(row["attempts"], 10)))
            target["lease_id"] = None
            target["last_error"] = error
            target["available_at"] = db.now + timedelta(seconds=delay)


class FakeCursor:
    def __init__(self, responder):
        self.responder = responder
        self.queries = []
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, args=()):
        self.queries.append((sql, args))
        self._rows = list(self.responder(sql, args) or [])

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakeMySQLConnection:
    def __init__(self, responder):
        self.responder = responder
        self.queries = []
        self.commits = 0
        self.rollbacks = 0

    def begin(self):
        return None

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        return None

    def cursor(self):
        cur = FakeCursor(self._handle)
        return cur

    def _handle(self, sql, args):
        self.queries.append((sql, args))
        return self.responder(sql, args)


class ReceiverSessionConcurrencyTests(unittest.TestCase):
    def test_different_sessions_parse_in_parallel_while_same_session_stays_serial(self):
        """a1-b1 / a1-b2 / a1-b3 跨会话并行调用 Dify，单会话内 m1 -> m2 -> m3 严格串行且版本递增。"""
        shared_db = ThreadSafeSessionStoreDB()
        # 交错注入 3 个会话（a1-b1, a1-b2, a1-b3），每个会话 3 条消息
        interleaved = []
        for seq in (1, 2, 3):
            for peer in ("b1", "b2", "b3"):
                interleaved.append(_make_msg("a1", peer, seq, f"{peer} 第{seq}条资金询价 7d 1.8{seq}% 2e"))
        shared_db.ingest(interleaved)

        metrics_lock = threading.Lock()
        active_global = 0
        peak_global = 0
        active_by_session = {"b1": 0, "b2": 0, "b3": 0}
        max_by_session = {"b1": 0, "b2": 0, "b3": 0}
        order_by_session = {"b1": [], "b2": [], "b3": []}
        versions_seen = {"b1": [], "b2": [], "b3": []}
        check_name_calls = 0
        all_three_barrier = threading.Barrier(3, timeout=3.0)
        first_wave_seen = set()

        class FakeBankClient:
            timeout = 10

            def check_name(self):
                nonlocal check_name_calls
                with metrics_lock:
                    check_name_calls += 1

            def parse(self, message, state, history, images, master_data=None):
                nonlocal active_global, peak_global
                peer = message["conversation_id"]
                with metrics_lock:
                    active_global += 1
                    peak_global = max(peak_global, active_global)
                    active_by_session[peer] += 1
                    max_by_session[peer] = max(max_by_session[peer], active_by_session[peer])
                    order_by_session[peer].append(message["message_id"])
                    versions_seen[peer].append(state["version"])
                    is_first_wave = peer not in first_wave_seen
                    if is_first_wave:
                        first_wave_seen.add(peer)
                try:
                    if is_first_wave:
                        # 证明 b1 / b2 / b3 三个不同会话可同时进入 Dify parse！
                        all_three_barrier.wait()
                    else:
                        time.sleep(0.02)
                    next_state = copy.deepcopy(state)
                    next_state["version"] = state["version"] + 1
                    next_state.setdefault("trace", []).append(message["message_id"])
                    result = {
                        "message_id": message["message_id"],
                        "conversation_id": peer,
                        "processing_status": "ok",
                        "privacy_filtered": False,
                        "changes": [],
                        "state": next_state,
                    }
                    proof = {"workflow_run_id": f"run-{message['message_id']}", "elapsed_seconds": 0.02}
                    return result, proof
                finally:
                    with metrics_lock:
                        active_by_session[peer] -= 1
                        active_global -= 1

        coordinator = service.ScopeCoordinator()
        stopping = threading.Event()
        ok = service.run_lane_parallel(
            "parse",
            4,
            lambda: ThreadSafeSessionStoreHandle(shared_db),
            FakeBankClient,
            None,
            lambda: None,
            20,
            stopping,
            coordinator,
        )
        self.assertTrue(ok)
        # 1. 三个不同会话（a1-b1, a1-b2, a1-b3）实现了真正并行解析
        self.assertGreaterEqual(peak_global, 3)
        # 2. 每个会话内部的最大并发严格等于 1，顺序严格为 m1 -> m2 -> m3，状态版本严格为 0 -> 1 -> 2
        for peer in ("b1", "b2", "b3"):
            self.assertEqual(max_by_session[peer], 1, f"session a1-{peer} violated serial execution")
            self.assertEqual(
                order_by_session[peer],
                [f"a1-{peer}-m1", f"a1-{peer}-m2", f"a1-{peer}-m3"],
            )
            self.assertEqual(versions_seen[peer], [0, 1, 2])
            skey = scope_key(_make_msg("a1", peer, 1, ""))
            self.assertEqual(shared_db.conversations[skey]["version"], 3)
            self.assertEqual(
                shared_db.conversations[skey]["state"]["trace"],
                [f"a1-{peer}-m1", f"a1-{peer}-m2", f"a1-{peer}-m3"],
            )

        # 3. 队列清空后再次执行 work_once('parse')，不应再向 Dify 发起无意义的 GET /info 请求
        before_idle = check_name_calls
        idle_ok = service.work_once(
            "parse",
            lambda: ThreadSafeSessionStoreHandle(shared_db),
            FakeBankClient(),
            None,
            None,
            20,
            stopping,
            coordinator=coordinator,
        )
        self.assertTrue(idle_ok)
        self.assertEqual(check_name_calls, before_idle)

    def test_midflight_image_update_never_runs_same_session_concurrently_and_reclaims_cleanly(self):
        """会话解析中途补齐原图时：绝不允许第二个线程并发重入同会话，旧结果丢弃后立即用新原图重跑。"""
        shared_db = ThreadSafeSessionStoreDB()
        placeholder_img = [{"status": "missing_original", "reason": "pending_pull"}]
        real_bytes = b"\x89PNG\r\n\x1a\nfake-image"
        full_img = [{
            "status": "available",
            "size_bytes": len(real_bytes),
            "sha256": hashlib.sha256(real_bytes).hexdigest(),
            "data_base64": "iVBORw0KGgoZmFrZS1pbWFnZQ==",
        }]
        # 修正合法的 base64
        import base64
        full_img[0]["data_base64"] = base64.b64encode(real_bytes).decode("ascii")

        shared_db.ingest([
            _make_msg("a1", "b1", 1, "看图报价", images=placeholder_img),
            _make_msg("a1", "b1", 2, "好的收到"),
        ])

        in_first_call = threading.Event()
        allow_first_finish = threading.Event()
        lock = threading.Lock()
        active_b1 = 0
        max_active_b1 = 0
        calls = []

        class RaceClient:
            timeout = 10

            def check_name(self):
                return None

            def parse(self, message, state, history, images, master_data=None):
                nonlocal active_b1, max_active_b1
                with lock:
                    active_b1 += 1
                    max_active_b1 = max(max_active_b1, active_b1)
                    call_no = len(calls) + 1
                    calls.append((message["message_id"], len(images), state["version"]))
                try:
                    if call_no == 1:
                        in_first_call.set()
                        allow_first_finish.wait(timeout=3.0)
                    next_state = copy.deepcopy(state)
                    next_state["version"] = state["version"] + 1
                    return {
                        "message_id": message["message_id"],
                        "conversation_id": message["conversation_id"],
                        "processing_status": "ok",
                        "privacy_filtered": False,
                        "changes": [],
                        "state": next_state,
                    }, {"workflow_run_id": f"run-{call_no}", "elapsed_seconds": 0.01}
                finally:
                    with lock:
                        active_b1 -= 1

        coordinator = service.ScopeCoordinator()
        stopping = threading.Event()

        t1 = threading.Thread(
            target=service.work_once,
            args=("parse", lambda: ThreadSafeSessionStoreHandle(shared_db), RaceClient(), None, None, 10, stopping, coordinator),
        )
        t1.start()
        self.assertTrue(in_first_call.wait(timeout=2.0))

        # 在 t1 仍在调用 Dify 时，模拟采集端补送了同一条消息的原图，并启动第二个 worker 线程尝试争抢
        shared_db.ingest([_make_msg("a1", "b1", 1, "看图报价", images=full_img)])
        t2 = threading.Thread(
            target=service.work_once,
            args=("parse", lambda: ThreadSafeSessionStoreHandle(shared_db), RaceClient(), None, None, 10, stopping, coordinator),
        )
        t2.start()
        t2.join(timeout=2.0)

        # 此时 t1 尚未结束，t2 绝不能重入 a1-b1！
        with lock:
            self.assertEqual(len(calls), 1)
            self.assertEqual(max_active_b1, 1)

        # 放行 t1：t1 提交时检测到租约已失效（STALE_RESPONSE_NOT_COMMITTED），自动清租约并在下一轮用完整原图重跑 m1 -> m2
        allow_first_finish.set()
        t1.join(timeout=3.0)

        self.assertEqual(max_active_b1, 1)
        # calls: 第1次无原图(0张，被丢弃) -> 第2次带原图(1张，version=0->1) -> 第3次处理 m2(0张，version=1->2)
        self.assertEqual(calls, [
            ("a1-b1-m1", 0, 0),
            ("a1-b1-m1", 1, 0),
            ("a1-b1-m2", 0, 1),
        ])

    def test_outbox_delivers_different_sessions_in_parallel_and_preserves_fifo_on_retry(self):
        """Outbox 投递：a1-b1 的 m1 首次失败退避重试期间，m2/m3 绝不越序抢发，但 a1-b2 / a1-b3 并行正常投递。"""
        shared_db = ThreadSafeSessionStoreDB()
        msgs = [
            _make_msg("a1", "b1", 1, "b1-1"),
            _make_msg("a1", "b1", 2, "b1-2"),
            _make_msg("a1", "b1", 3, "b1-3"),
            _make_msg("a1", "b2", 1, "b2-1"),
            _make_msg("a1", "b2", 2, "b2-2"),
            _make_msg("a1", "b3", 1, "b3-1"),
            _make_msg("a1", "b3", 2, "b3-2"),
        ]
        shared_db.ingest(msgs)
        handle = ThreadSafeSessionStoreHandle(shared_db)
        # 按序生成所有解析结果与待投递 Outbox 记录
        for peer in ("b1", "b2", "b3"):
            skey = scope_key(_make_msg("a1", peer, 1, ""))
            while True:
                claim = handle.claim(scope=skey)
                if not claim:
                    break
                next_state = copy.deepcopy(claim["state"])
                next_state["version"] += 1
                handle.commit_result(
                    claim,
                    {
                        "message_id": claim["message"]["message_id"],
                        "conversation_id": peer,
                        "processing_status": "ok",
                        "privacy_filtered": False,
                        "changes": [],
                        "state": next_state,
                    },
                    0.01,
                    run_id=f"run-{claim['message']['message_id']}",
                )

        delivered_by_peer = {"b1": [], "b2": [], "b3": []}
        lock = threading.Lock()
        active_deliver = 0
        peak_deliver = 0
        b1_m1_failed_once = False
        b2_b3_barrier = threading.Barrier(2, timeout=2.0)
        barrier_peers = set()

        class FakeDownstream:
            timeout = 10

            def send(self, row):
                nonlocal active_deliver, peak_deliver, b1_m1_failed_once
                payload = json.loads(row["payload_json"])
                mid = payload["message_id"]
                peer = mid.split("-")[1]
                should_wait_barrier = False
                with lock:
                    active_deliver += 1
                    peak_deliver = max(peak_deliver, active_deliver)
                    if peer in ("b2", "b3") and peer not in barrier_peers:
                        barrier_peers.add(peer)
                        should_wait_barrier = True
                try:
                    if should_wait_barrier:
                        b2_b3_barrier.wait()
                    if mid == "a1-b1-m1":
                        with lock:
                            if not b1_m1_failed_once:
                                b1_m1_failed_once = True
                                raise service.ContractError("DOWNSTREAM_ACK_MISMATCH")
                    with lock:
                        delivered_by_peer[peer].append(mid)
                finally:
                    with lock:
                        active_deliver -= 1

        orig_claim = outbox.claim_delivery
        orig_finish = outbox.finish_delivery
        outbox.claim_delivery = _claim_outbox_from_shared
        outbox.finish_delivery = _finish_outbox_in_shared
        try:
            coordinator = service.ScopeCoordinator()
            stopping = threading.Event()
            # 第一轮并行投递：a1-b1-m1 失败退避，a1-b1-m2/m3 必须被队头阻塞不得抢发；a1-b2 和 a1-b3 并行全部投完！
            first_ok = service.run_lane_parallel(
                "deliver",
                3,
                lambda: ThreadSafeSessionStoreHandle(shared_db),
                lambda: None,
                None,
                FakeDownstream,
                20,
                stopping,
                coordinator,
            )
            self.assertFalse(first_ok)  # 因为 a1-b1-m1 首次投递失败
            self.assertGreaterEqual(peak_deliver, 2)
            self.assertEqual(delivered_by_peer["b2"], ["a1-b2-m1", "a1-b2-m2"])
            self.assertEqual(delivered_by_peer["b3"], ["a1-b3-m1", "a1-b3-m2"])
            # 关键断言：a1-b1-m1 重试退避期间，m2 和 m3 绝不能越序投递！
            self.assertEqual(delivered_by_peer["b1"], [])

            # 推进时钟跨过退避窗口，再次投递：a1-b1 严格按 m1 -> m2 -> m3 顺序投完！
            shared_db.now += timedelta(seconds=30)
            second_ok = service.run_lane_parallel(
                "deliver",
                3,
                lambda: ThreadSafeSessionStoreHandle(shared_db),
                lambda: None,
                None,
                FakeDownstream,
                20,
                stopping,
                coordinator,
            )
            self.assertTrue(second_ok)
            self.assertEqual(delivered_by_peer["b1"], ["a1-b1-m1", "a1-b1-m2", "a1-b1-m3"])
        finally:
            outbox.claim_delivery = orig_claim
            outbox.finish_delivery = orig_finish

    def test_mysql_sql_uses_standard_for_update_and_excludes_active_scopes(self):
        """核验 MySQLStore 与 Outbox SQL：不使用 SKIP LOCKED（兼容 MySQL 5.7/OceanBase），且包含 exclude_scopes 与队头约束。"""
        conn = FakeMySQLConnection(lambda sql, args: [])
        store = MySQLStore(conn)
        self.assertIsNone(store.claim(lease_seconds=120, exclude_scopes=("scope-a", "scope-b")))
        claim_sql, claim_args = conn.queries[0]
        self.assertIn("FOR UPDATE", claim_sql)
        self.assertNotIn("SKIP LOCKED", claim_sql)
        self.assertIn("c.scope_key NOT IN (%s,%s)", claim_sql)
        self.assertEqual(claim_args, ("scope-a", "scope-b"))

        # 核验 commit_result 发现 lease_id 被置空（中途原图更新）时，主动清理 lease_until 并抛出 STALE_RESPONSE_NOT_COMMITTED
        def stale_responder(sql, args):
            if "FROM hx_conversations WHERE scope_key=%s FOR UPDATE" in sql:
                return [{"state_json": "{}", "version": 0, "lease_id": None, "lease_active": 1}]
            return []

        stale_conn = FakeMySQLConnection(stale_responder)
        stale_store = MySQLStore(stale_conn)
        fake_msg = _make_msg("a1", "b1", 1, "出 7d 1.80")
        fake_claim = {
            "scope_key": "s1",
            "lease_id": "old-lease",
            "version": 0,
            "message": fake_msg,
            "state": initial_state(fake_msg),
        }
        fake_resp = {
            "message_id": fake_msg["message_id"],
            "conversation_id": fake_msg["conversation_id"],
            "processing_status": "ok",
            "privacy_filtered": False,
            "changes": [],
            "state": {**initial_state(fake_msg), "version": 1},
        }
        with self.assertRaises(ValueError) as ctx:
            stale_store.commit_result(fake_claim, fake_resp, 0.1, run_id="r1")
        self.assertEqual(str(ctx.exception), "STALE_RESPONSE_NOT_COMMITTED")
        self.assertEqual(stale_conn.commits, 1)
        self.assertTrue(
            any("SET lease_until=NULL WHERE scope_key=%s AND lease_id IS NULL" in q for q, _ in stale_conn.queries)
        )

        # 核验 outbox.claim_delivery 生成会话队头 NOT EXISTS + exclude_scopes SQL
        outbox_conn = FakeMySQLConnection(lambda sql, args: [])
        outbox_store = MySQLStore(outbox_conn)
        self.assertIsNone(outbox.claim_delivery(outbox_store, 90, exclude_scopes=("scope-x",)))
        ob_sql, ob_args = outbox_conn.queries[0]
        self.assertIn("NOT EXISTS", ob_sql)
        self.assertIn("m2.scope_key=m.scope_key", ob_sql)
        self.assertIn("m.scope_key NOT IN (%s)", ob_sql)
        self.assertEqual(ob_args, ("scope-x",))

    def test_batch_endpoint_wakes_parse_workers_only_on_non_empty_batches(self):
        """HTTP 批次入口在收到含消息的批次时立即触发唤醒回调，纯心跳空批次不触发多余唤醒。"""
        accepted_batches = []
        woken = []

        class DummyStore:
            def close(self):
                return None

        token = hashlib.sha256(b"Bearer test-key").digest()
        config = type("Cfg", (), {"tokens": {token: "src-1"}, "host": "127.0.0.1", "port": 0, "tls": None})()
        server = feed.make_server(config, DummyStore)
        server.on_batch_accepted = lambda: woken.append(True)

        orig_accept = outbox.accept_batch
        outbox.accept_batch = lambda store, body: accepted_batches.append(len(body["messages"]))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            host, port = server.server_address
            url = f"http://{host}:{port}/v1/qidian/batches"

            def _post(messages, batch_hex):
                payload = {
                    "protocol": "huaxia.qidian.v1",
                    "source_id": "src-1",
                    "batch_id": batch_hex,
                    "status": {
                        "client_running": True,
                        "logged_in": True,
                        "online": True,
                        "account_id": "a1",
                        "observed_at": "2026-12-08T01:00:00Z",
                        "capture_status": "ok",
                    },
                    "messages": messages,
                }
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Authorization": "Bearer test-key", "Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            # 1. 心跳空批次：入库成功但不触发 parse 唤醒
            ack1 = _post([], "1" * 32)
            self.assertTrue(ack1["accepted"])
            self.assertEqual(woken, [])

            # 2. 含消息批次：入库成功并立即触发 parse 唤醒
            ack2 = _post([_make_msg("a1", "b1", 1, "出7天 1.8%")], "2" * 32)
            self.assertTrue(ack2["accepted"])
            self.assertEqual(len(woken), 1)
            self.assertEqual(accepted_batches, [0, 1])
        finally:
            outbox.accept_batch = orig_accept
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
