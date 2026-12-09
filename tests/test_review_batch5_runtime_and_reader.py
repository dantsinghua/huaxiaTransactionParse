"""Batch 5 针对性回归测试套件（P1-11 / P1-14 / P2-6 standalone）。

覆盖：
1. P1-11(a) MySQLStore 僵尸 Worker 租约屏障保护：Worker 2 租约因中途原图补齐被标记为 '!' 失效令牌期间，
   超时苏醒的僵尸 Worker 1 调用 release / commit_result / fail 绝不能清空 Worker 2 的 lease_until 屏障；
   唯有 Worker 2 自身调用 commit_result / fail / release 时才能清理该失效租约，使 Worker 3 立即用新原图重跑。
2. P1-11(b) service.drain 瞬态故障指数退避（PARSE_RETRY_BASE_SECONDS）与最大重试上限（PARSE_MAX_ATTEMPTS -> needs_review），
   自定义单参数 store.release 兼容兜底，以及 BankClient.check_name() 的 DIFY_INFO_CACHE_SECONDS TTL 缓存与 force=True 穿透。
3. P1-11(c) outbox.finish_delivery 毒丸消息达到 OUTBOX_MAX_ATTEMPTS 后转入 status='dead_letter'，
   立即解除同会话后续待投递记录的队头阻塞，且 schema.extra.mysql.sql 定义生成列 message_key 与索引 ix_hx_outbox_msg_key。
4. P1-14(a) windows_reader.discovery._login_only 多进程企点（1 个可见登录窗 + 多个 0 窗口渲染/辅助进程）精准识别，
   以及 _client_processes 面对瞬态子进程退出（ProcessIdToSessionId 返回 0）安全跳过不抛 PROCESS_SESSION_UNAVAILABLE。
5. P1-14(b) windows_reader.sender.Spool 旧库字段平滑迁移、瞬态 503/网络异常保留重试、连续 QIDIAN_MAX_BAD_BATCH_ATTEMPTS 次
   不可恢复 HTTP 422/409 自动移入 quarantine 隔离表并推进 marks 游标解除采集阻塞。
6. P2-6(standalone) deploy/standalone/windows/bootstrap.ps1 的 wait_kernel Boot-Stamp 持久化与 Test-WaitKernel
   在 Windows 重启或 wsl --shutdown 后的自动清零状态机与脚本结构不变量核验。
"""
from __future__ import annotations

import copy
import ctypes
from ctypes import wintypes as w
import http.server
import io
import json
import os
from pathlib import Path
import re
import socketserver
import sqlite3
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.error

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "deploy" / "intranet") not in sys.path:
    sys.path.insert(0, str(ROOT / "deploy" / "intranet"))

from tests.test_qtrade_post_to_receiver_strict import (  # noqa: E402
    TransactionalMemoryMySQLDB,
    VALID_1X1_PNG,
    _make_png_attachment,
    _msg_blob,
    _valid_status,
    _valid_wire_message,
)

from huaxia.context_client import DifyRunError  # noqa: E402
from runtime import feed, outbox, service  # noqa: E402
from runtime.mysql_store import MySQLStore, _id, _invalidated_lease_id  # noqa: E402
from windows_reader import discovery as reader_discovery  # noqa: E402
from windows_reader import sender as reader_sender  # noqa: E402
from windows_reader import source as reader_source  # noqa: E402


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _ok_parse_result(claim: dict, next_version: int | None = None) -> dict:
    msg = claim["message"]
    next_state = copy.deepcopy(claim["state"])
    next_state["version"] = (claim["version"] + 1) if next_version is None else next_version
    next_state["last_message_id"] = msg["message_id"]
    seen = list(next_state.get("seen_message_ids") or [])
    seen.append(msg["message_id"])
    next_state["seen_message_ids"] = seen
    return {
        "message_id": msg["message_id"],
        "conversation_id": msg["conversation_id"],
        "processing_status": "ok",
        "privacy_filtered": False,
        "changes": [],
        "state": next_state,
    }


class Batch5RuntimeAndReaderTests(unittest.TestCase):
    # -----------------------------------------------------------------------
    # 1. P1-11(a): Zombie Worker lease_until 屏障保护
    # -----------------------------------------------------------------------

    def test_01_zombie_worker_never_clears_active_worker_invalidated_lease_barrier(self):
        """僵尸 Worker 1 调用 release / commit_result / fail 绝不破坏活跃 Worker 2 的失效态 lease_until 屏障；Worker 2 退出即刻放行 Worker 3。"""
        mem_db = TransactionalMemoryMySQLDB()
        store = MySQLStore(mem_db.connect())

        placeholder = [{"status": "missing_original", "reason": "pending_pull"}]
        full_img = [_make_png_attachment(VALID_1X1_PNG)]

        msg_a = _valid_wire_message(
            conversation_id="qidian:10001:buddy_zombie_a",
            message_id="zombie-race-m1",
            seq=1,
            text="看图询价 7D",
            content_type="mixed",
            source_text_complete=False,
            images=placeholder,
        )
        store.ingest([msg_a])

        # 1) Worker 1 获取租约（60s），随后网络卡死超时（推进 65s）
        claim_1 = store.claim(lease_seconds=60)
        self.assertIsNotNone(claim_1)
        scope = claim_1["scope_key"]
        mem_db.advance_seconds(65)

        # 2) Worker 2 在 Worker 1 租约过期后合法接管同会话租约（180s）
        claim_2 = store.claim(scope=scope, lease_seconds=180)
        self.assertIsNotNone(claim_2)
        self.assertNotEqual(claim_2["lease_id"], claim_1["lease_id"])
        self.assertEqual(len(claim_2["lease_id"]), 32)

        # 3) Worker 2 调用 Dify 中途，采集端补齐了完整原图 -> lease_id 被转为 '!' 前缀的 32 位失效令牌，lease_until 保持不变
        msg_a_full = copy.deepcopy(msg_a)
        msg_a_full["original_images"] = full_img
        msg_a_full["source_text_complete"] = True
        store.ingest([msg_a_full])

        conv_after_ingest = mem_db.tables["hx_conversations"][scope]
        expected_inv_2 = _invalidated_lease_id(claim_2["lease_id"])
        self.assertTrue(expected_inv_2.startswith("!"))
        self.assertEqual(len(expected_inv_2), 32)
        self.assertEqual(conv_after_ingest["lease_id"], expected_inv_2)
        barrier_until = conv_after_ingest["lease_until"]
        self.assertGreater(barrier_until, mem_db.utc_now())

        # 4) 僵尸 Worker 1 此时迟到苏醒，依次尝试 release / release(backoff) / commit_result / fail：
        #    绝不能清空或篡改 Worker 2 持有的 lease_until 屏障！
        store.release(claim_1)
        store.release(claim_1, backoff_seconds=45)
        with self.assertRaisesRegex(ValueError, "STALE_RESPONSE_NOT_COMMITTED"):
            store.commit_result(claim_1, _ok_parse_result(claim_1), 0.1, run_id="zombie-run-1")
        store.fail(claim_1, "HTTP_422", retry=False)

        conv_still_protected = mem_db.tables["hx_conversations"][scope]
        self.assertEqual(conv_still_protected["lease_id"], expected_inv_2)
        self.assertEqual(conv_still_protected["lease_until"], barrier_until)
        self.assertEqual(mem_db.tables["hx_messages"][_id("zombie-race-m1")]["status"], "pending")

        # Worker 2 尚未退出前，Worker 3 尝试认领必须返回 None（严禁同会话并发重入）
        self.assertIsNone(store.claim(scope=scope, lease_seconds=180))

        # 5) Worker 2 完成旧调用并尝试 commit_result：收到 STALE_RESPONSE_NOT_COMMITTED，且精准清空自己的失效租约！
        with self.assertRaisesRegex(ValueError, "STALE_RESPONSE_NOT_COMMITTED"):
            store.commit_result(claim_2, _ok_parse_result(claim_2), 0.1, run_id="stale-run-2")
        conv_cleared = mem_db.tables["hx_conversations"][scope]
        self.assertIsNone(conv_cleared["lease_id"])
        self.assertIsNone(conv_cleared["lease_until"])

        # 6) 无需等待 180s，Worker 3 立即可重新认领并拿到最新完整原图落库！
        claim_3 = store.claim(scope=scope, lease_seconds=180)
        self.assertIsNotNone(claim_3)
        self.assertEqual(len(service.original_images(claim_3["message"])), 1)
        self.assertTrue(claim_3["message"]["source_text_complete"])
        store.commit_result(claim_3, _ok_parse_result(claim_3), 0.05, run_id="fresh-run-3")
        self.assertEqual(mem_db.tables["hx_messages"][_id("zombie-race-m1")]["status"], "processed")

        # 7) 同时验证 Worker 2 走 fail() 路径退出时：同样拒绝僵尸 Worker 1，而由 Worker 2 自身清理失效租约并保持消息 pending
        msg_b = _valid_wire_message(
            conversation_id="qidian:10001:buddy_zombie_b",
            message_id="zombie-race-m2",
            seq=1,
            text="看图询价 14D",
            content_type="mixed",
            source_text_complete=False,
            images=placeholder,
        )
        store.ingest([msg_b])
        c1_b = store.claim(lease_seconds=30)
        scope_b = c1_b["scope_key"]
        mem_db.advance_seconds(35)
        c2_b = store.claim(scope=scope_b, lease_seconds=180)
        msg_b_full = copy.deepcopy(msg_b)
        msg_b_full["original_images"] = full_img
        msg_b_full["source_text_complete"] = True
        store.ingest([msg_b_full])

        # 僵尸 c1_b 调用 fail 不会清除 c2_b 的屏障
        store.fail(c1_b, "DIFY_WORKFLOW_FAILED", retry=False)
        self.assertIsNotNone(mem_db.tables["hx_conversations"][scope_b]["lease_until"])
        self.assertIsNone(store.claim(scope=scope_b, lease_seconds=180))

        # 活跃 c2_b 调用 fail：识别到自身失效租约，跳过标记 needs_review 并清除 lease_id/lease_until
        store.fail(c2_b, "DIFY_WORKFLOW_FAILED", retry=False)
        self.assertIsNone(mem_db.tables["hx_conversations"][scope_b]["lease_id"])
        self.assertIsNone(mem_db.tables["hx_conversations"][scope_b]["lease_until"])
        self.assertEqual(mem_db.tables["hx_messages"][_id("zombie-race-m2")]["status"], "pending")
        c3_b = store.claim(scope=scope_b, lease_seconds=180)
        self.assertIsNotNone(c3_b)
        self.assertEqual(len(service.original_images(c3_b["message"])), 1)

    # -----------------------------------------------------------------------
    # 2. P1-11(b): service.drain 指数退避 + 最大重试上限 & BankClient /info TTL 缓存
    # -----------------------------------------------------------------------

    def test_02_drain_exponential_backoff_retry_cap_and_bank_client_info_ttl_cache(self):
        """service.drain 对瞬态错误执行指数退避并在达到 PARSE_MAX_ATTEMPTS 时转入 needs_review；BankClient.check_name 缓存 /info。"""
        mem_db = TransactionalMemoryMySQLDB()
        store = MySQLStore(mem_db.connect())

        m_poison = _valid_wire_message(
            conversation_id="qidian:10001:buddy_backoff",
            message_id="poison-503-msg",
            seq=1,
            text="持续触发503的毒丸消息",
        )
        m_next = _valid_wire_message(
            conversation_id="qidian:10001:buddy_backoff",
            message_id="healthy-followup-msg",
            seq=2,
            text="紧随其后的正常消息",
        )
        m_net_poison = _valid_wire_message(
            conversation_id="qidian:10001:buddy_net_cap",
            message_id="poison-dify-transient-msg",
            seq=1,
            text="持续触发DifyRunError瞬态超时的消息",
        )
        store.ingest([m_poison, m_next])

        class ControlledClient:
            timeout = 10

            def parse(self, message, state, history, original_images=(), master_data=None):
                mid = message["message_id"]
                if mid == "poison-503-msg":
                    raise urllib.error.HTTPError(
                        url="http://dify.intra/v1/workflows/run",
                        code=503,
                        msg="Service Unavailable",
                        hdrs=None,
                        fp=io.BytesIO(b""),
                    )
                if mid == "poison-dify-transient-msg":
                    err = DifyRunError("503 Service Unavailable", run_id="run-transient")
                    err.attempts = [{"transient": True}]
                    raise err
                next_st = copy.deepcopy(state)
                next_st["version"] = state["version"] + 1
                next_st["last_message_id"] = mid
                next_st["seen_message_ids"] = list(next_st.get("seen_message_ids") or []) + [mid]
                return (
                    {
                        "message_id": mid,
                        "conversation_id": message["conversation_id"],
                        "processing_status": "ok",
                        "privacy_filtered": False,
                        "changes": [],
                        "state": next_st,
                    },
                    {"workflow_run_id": f"run-{mid}", "elapsed_seconds": 0.01},
                )

        stopping = threading.Event()
        client = ControlledClient()
        env = {
            "PARSE_MAX_ATTEMPTS": "3",
            "PARSE_RETRY_BASE_SECONDS": "4",
        }
        with patch.dict(os.environ, env, clear=False):
            # 第 1 次尝试（attempt=1 < 3）：抛出 503，退避 4 * 2^0 = 4s
            with self.assertRaises(urllib.error.HTTPError):
                service.drain(store, client, None, 10, stopping)
            self.assertEqual(mem_db.tables["hx_messages"][_id("poison-503-msg")]["status"], "pending")
            # 退避窗口内（仅推进 3s）不可被重复认领，防止忙等打爆 Dify
            mem_db.advance_seconds(3)
            self.assertIsNone(store.claim(lease_seconds=60))

            # 跨过 4s 退避窗口 -> 第 2 次尝试（attempt=2 < 3）：抛出 503，退避 4 * 2^1 = 8s
            mem_db.advance_seconds(2)
            with self.assertRaises(urllib.error.HTTPError):
                service.drain(store, client, None, 10, stopping)
            mem_db.advance_seconds(6)
            self.assertIsNone(store.claim(lease_seconds=60))

            # 跨过 8s 退避窗口 -> 第 3 次尝试（attempt=3 >= PARSE_MAX_ATTEMPTS）：
            # 不再无限重试！毒丸消息被标为 needs_review (HTTP_503)，且同轮循环立即解封并成功处理同会话的 healthy-followup-msg！
            mem_db.advance_seconds(3)
            handled, failed = service.drain(store, client, None, 10, stopping)
            self.assertEqual((handled, failed), (2, 1))

        poison_row = mem_db.tables["hx_messages"][_id("poison-503-msg")]
        healthy_row = mem_db.tables["hx_messages"][_id("healthy-followup-msg")]
        self.assertEqual((poison_row["status"], poison_row["error"], poison_row["attempts"]), ("needs_review", "HTTP_503", 3))
        self.assertEqual(healthy_row["status"], "processed")

        # 验证瞬态 DifyRunError 在 PARSE_MAX_ATTEMPTS=1 时同样精准落为 DIFY_WORKFLOW_FAILED
        store.ingest([m_net_poison])
        with patch.dict(os.environ, {"PARSE_MAX_ATTEMPTS": "1", "PARSE_RETRY_BASE_SECONDS": "0"}, clear=False):
            handled2, failed2 = service.drain(store, client, None, 10, stopping)
            self.assertEqual((handled2, failed2), (1, 1))
        dify_poison_row = mem_db.tables["hx_messages"][_id("poison-dify-transient-msg")]
        self.assertEqual((dify_poison_row["status"], dify_poison_row["error"]), ("needs_review", "DIFY_WORKFLOW_FAILED"))

        # 验证仅接受 1 个位置参数的自定义测试 Store 桩不会因 backoff_seconds 抛 TypeError
        released_legacy = []

        class LegacyOneArgStore:
            def claim(self, lease_seconds=180):
                if released_legacy:
                    return None
                return {
                    "scope_key": "legacy-scope",
                    "lease_id": "a" * 32,
                    "version": 0,
                    "attempts": 1,
                    "message": m_poison,
                    "state": {"version": 0},
                    "history": [],
                }

            def release(self, claim):
                released_legacy.append(claim["scope_key"])

        with patch.dict(os.environ, {"PARSE_MAX_ATTEMPTS": "4", "PARSE_RETRY_BASE_SECONDS": "5"}, clear=False):
            with self.assertRaises(urllib.error.HTTPError):
                service.drain(LegacyOneArgStore(), client, None, 2, stopping)
        self.assertEqual(released_legacy, ["legacy-scope"])

        # 验证 BankClient.check_name() 的 TTL 缓存、force=True 强制校验及过期失效
        info_hits = 0
        current_wf_name = "huaxia-ttl-wf"

        class InfoHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                nonlocal info_hits
                if self.path == "/v1/info":
                    info_hits += 1
                    body = json.dumps({"name": current_wf_name}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        info_srv = _ThreadedHTTPServer(("127.0.0.1", 0), InfoHandler)
        threading.Thread(target=info_srv.serve_forever, daemon=True).start()
        self.addCleanup(info_srv.shutdown)
        self.addCleanup(info_srv.server_close)
        ih, ip = info_srv.server_address

        fake_clock = [1000.0]
        dify_env = {
            "DIFY_BASE_URL": f"http://{ih}:{ip}/v1",
            "DIFY_API_KEY": "ttl-test-token",
            "DIFY_WORKFLOW_NAME": "huaxia-ttl-wf",
            "DIFY_INFO_CACHE_SECONDS": "60",
            "HTTP_TIMEOUT_SECONDS": "5",
        }
        with patch.dict(os.environ, dify_env, clear=False), patch.object(
            service.time, "monotonic", side_effect=lambda: fake_clock[0]
        ):
            bclient = service.BankClient(feed.make_opener())
            bclient.check_name()
            self.assertEqual(info_hits, 1)

            # TTL 窗口内连续调用 4 次，0 次额外 HTTP 请求
            for delta in (1.0, 15.0, 30.0, 59.9):
                fake_clock[0] = 1000.0 + delta
                bclient.check_name()
            self.assertEqual(info_hits, 1)

            # force=True（例如 check-dify CLI）必须穿透缓存直接请求 /v1/info
            bclient.check_name(force=True)
            self.assertEqual(info_hits, 2)

            # 超过 60s TTL 后自动重新向 /v1/info 核验；若远端工作流名称发生漂移则立即拦截
            fake_clock[0] += 61.0
            current_wf_name = "wrong-drifted-wf"
            with self.assertRaisesRegex(feed.ContractError, "DIFY_WORKFLOW_NAME_MISMATCH"):
                bclient.check_name()
            self.assertEqual(info_hits, 3)

    # -----------------------------------------------------------------------
    # 3. P1-11(c): Outbox 毒丸死信隔离（dead_letter）与 schema.extra.mysql.sql 生成列索引
    # -----------------------------------------------------------------------

    def test_03_outbox_dead_letter_unblocks_subsequent_session_deliveries_and_schema_has_message_key_index(self):
        """会话队头 Outbox 记录达到 OUTBOX_MAX_ATTEMPTS 后转入 dead_letter，立即解除同会话后续消息投递阻塞且保留死信行。"""
        ddl = (ROOT / "deploy" / "intranet" / "runtime" / "schema.extra.mysql.sql").read_text(encoding="utf-8")
        self.assertIn(
            "message_key BINARY(32) GENERATED ALWAYS AS (UNHEX(SHA2(message_id,256))) STORED",
            ddl,
        )
        self.assertIn("KEY ix_hx_outbox_msg_key (status,message_key)", ddl)

        mem_db = TransactionalMemoryMySQLDB()
        store = MySQLStore(mem_db.connect())

        m1 = _valid_wire_message(
            conversation_id="qidian:10001:buddy_dlq",
            message_id="dlq-head-m1",
            seq=1,
            text="下游永久拒收的第1条消息",
        )
        m2 = _valid_wire_message(
            conversation_id="qidian:10001:buddy_dlq",
            message_id="dlq-tail-m2",
            seq=2,
            text="同会话等待投递的第2条消息",
        )
        m_other = _valid_wire_message(
            conversation_id="qidian:10001:buddy_other",
            message_id="other-session-m1",
            seq=1,
            text="其他会话不受影响的消息",
        )
        store.ingest([m1, m2, m_other])

        # 依次完成 3 条消息的解析入队（生成 3 条 pending outbox 记录）
        for _ in range(3):
            claim = store.claim(lease_seconds=60)
            self.assertIsNotNone(claim)
            store.commit_result(claim, _ok_parse_result(claim), 0.01, run_id=f"run-{claim['message']['message_id']}")

        delivered_ids = []

        class PoisonFirstDownstream:
            timeout = 10
            url = "http://downstream.intra/sink"

            def send(self, row):
                payload = json.loads(row["payload_json"])
                mid = payload["message_id"]
                if mid == "dlq-head-m1":
                    raise urllib.error.HTTPError(
                        url=self.url,
                        code=422,
                        msg="Unprocessable Entity",
                        hdrs=None,
                        fp=io.BytesIO(b""),
                    )
                delivered_ids.append(mid)

        dest = PoisonFirstDownstream()
        stopping = threading.Event()
        coordinator = service.ScopeCoordinator()

        with patch.dict(os.environ, {"OUTBOX_MAX_ATTEMPTS": "3"}, clear=False):
            # 第 1 轮：dlq-head-m1 失败（attempts=1 < 3 -> pending 退避），dlq-tail-m2 被队头严格阻塞，other-session-m1 成功投递
            sent1, fail1 = service.deliver(store, dest, 10, stopping, coordinator=coordinator)
            self.assertEqual((sent1, fail1), (1, 1))
            self.assertEqual(delivered_ids, ["other-session-m1"])

            # 第 2 轮：推进时钟跨过退避窗口，dlq-head-m1 第 2 次失败（attempts=2 < 3 -> 仍为 pending），dlq-tail-m2 仍不得越序
            mem_db.advance_seconds(30)
            sent2, fail2 = service.deliver(store, dest, 10, stopping, coordinator=coordinator)
            self.assertEqual((sent2, fail2), (0, 1))
            self.assertEqual(delivered_ids, ["other-session-m1"])

            # 第 3 轮：推进时钟跨过退避窗口，dlq-head-m1 第 3 次失败（attempts=3 >= OUTBOX_MAX_ATTEMPTS）-> 转入 dead_letter！
            # 同轮 deliver 循环中 dlq-tail-m2 队头阻塞立即解除并成功投递！
            mem_db.advance_seconds(60)
            sent3, fail3 = service.deliver(store, dest, 10, stopping, coordinator=coordinator)
            self.assertEqual((sent3, fail3), (1, 1))
            self.assertEqual(delivered_ids, ["other-session-m1", "dlq-tail-m2"])

        by_mid = {
            json.loads(ob["payload_json"])["message_id"]: ob
            for ob in mem_db.tables["hx_result_outbox"].values()
        }
        self.assertEqual(by_mid["dlq-head-m1"]["status"], "dead_letter")
        self.assertIsNone(by_mid["dlq-head-m1"]["lease_id"])
        self.assertEqual(by_mid["dlq-head-m1"]["last_error"], "HTTP_422")
        self.assertEqual(by_mid["dlq-head-m1"]["attempts"], 3)
        self.assertEqual(by_mid["dlq-tail-m2"]["status"], "delivered")
        self.assertEqual(by_mid["other-session-m1"]["status"], "delivered")

    # -----------------------------------------------------------------------
    # 4. P1-14(a): windows_reader.discovery 多进程登录窗检测与瞬态子进程退出容错
    # -----------------------------------------------------------------------

    def test_04_discovery_multiprocess_login_window_and_transient_child_pid_skip(self):
        """多进程 QiDian.exe 存在 0 窗口渲染/辅助子进程时 _login_only 仍返回 True；瞬态退出子进程不抛 PROCESS_SESSION_UNAVAILABLE。"""

        def _run_login_only(pids, windows):
            """在 Linux 下模拟 Win32 user32.EnumWindows / IsWindowVisible / GetWindowTextW 行为。"""

            class FakeUser32:
                def __init__(self):
                    self.EnumWindows = SimpleNamespace(argtypes=None)
                    self.GetWindowThreadProcessId = SimpleNamespace(argtypes=None)
                    self.GetWindowTextW = SimpleNamespace(argtypes=None)
                    self.IsWindowVisible = SimpleNamespace(argtypes=None)

                    def _enum_windows(cb, lparam):
                        for hwnd_idx in range(len(windows)):
                            if not cb(hwnd_idx + 1, lparam):
                                break
                        return 1

                    def _get_pid(hwnd, pid_ptr):
                        win_pid, _vis, _title = windows[hwnd - 1]
                        ctypes.cast(pid_ptr, ctypes.POINTER(w.DWORD)).contents.value = win_pid
                        return 1

                    def _is_visible(hwnd):
                        _win_pid, vis, _title = windows[hwnd - 1]
                        return 1 if vis else 0

                    def _get_text(hwnd, buf, max_count):
                        _win_pid, _vis, title = windows[hwnd - 1]
                        clipped = title[: max(0, max_count - 1)]
                        buf.value = clipped
                        return len(clipped)

                    self.EnumWindows = _enum_windows
                    self.GetWindowThreadProcessId = _get_pid
                    self.GetWindowTextW = _get_text
                    self.IsWindowVisible = _is_visible

            fake_ui = FakeUser32()
            with patch.object(ctypes, "WinDLL", return_value=fake_ui, create=True), patch.object(
                ctypes, "WINFUNCTYPE", side_effect=lambda *sig: (lambda fn: fn), create=True
            ):
                return reader_discovery._login_only(pids)

        # 1) 典型多进程企点未登录态：主进程 101 有 1 个可见登录窗口，辅助进程 102/103 无任何顶层可见窗口 -> True
        pids_multi = {101: (1000, Path("/app/QiDian.exe")), 102: (1001, Path("/app/QiDian.exe")), 103: (1002, Path("/app/QiDian.exe"))}
        self.assertTrue(
            _run_login_only(
                pids_multi,
                [
                    (101, True, "腾讯企点登录"),
                    (102, False, "Hidden Helper"),
                    (999, True, "其他无关进程窗口"),
                ],
            )
        )

        # 2) 已登录主聊天窗口可见（即使辅助进程 0 窗口，甚至残留隐藏/可见登录窗）-> False
        self.assertFalse(
            _run_login_only(
                pids_multi,
                [
                    (101, True, "华夏理财 - 腾讯企点"),
                ],
            )
        )
        self.assertFalse(
            _run_login_only(
                pids_multi,
                [
                    (101, True, "腾讯企点登录"),
                    (102, True, "会话主窗口"),
                ],
            )
        )

        # 3) 最小化到托盘（0 个可见顶层窗口）-> False（绝不误判为未登录）
        self.assertFalse(
            _run_login_only(
                pids_multi,
                [
                    (101, False, "腾讯企点登录"),
                ],
            )
        )

        # 4) 验证 _client_processes()：快照中短命子进程 2001 在查询 ProcessIdToSessionId 时已退出（返回 0），必须安全跳过
        my_pid = os.getpid()
        proc_rows = [
            (2001, "QiDian.exe", None),   # ProcessIdToSessionId 返回 0（已退出）
            (2002, "QiDian.exe", 7),      # 同 session 正常存活进程
            (2003, "QiDian.exe", 9),      # 其他远程桌面 session 进程
            (2004, "explorer.exe", 7),    # 非企点进程
        ]
        cursor_idx = [0]
        last_err = [0]

        class _WinFunc:
            def __init__(self, fn):
                self._fn = fn
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self._fn(*args)

        class FakeKernel32:
            def __init__(self):
                self.CreateToolhelp32Snapshot = _WinFunc(self._snap)
                self.CloseHandle = _WinFunc(lambda h: 1)
                self.Process32FirstW = _WinFunc(self._first)
                self.Process32NextW = _WinFunc(self._next)
                self.ProcessIdToSessionId = _WinFunc(self._pid_to_sess)
                self.OpenProcess = _WinFunc(self._open_proc)
                self.GetProcessTimes = _WinFunc(self._times)
                self.QueryFullProcessImageNameW = _WinFunc(self._img_name)

            def _snap(self, flags, pid):
                return 42

            def _fill(self, entry_ptr):
                if cursor_idx[0] >= len(proc_rows):
                    last_err[0] = 18  # ERROR_NO_MORE_FILES
                    return 0
                pid, exe_name, _sess = proc_rows[cursor_idx[0]]
                cursor_idx[0] += 1
                ent = ctypes.cast(entry_ptr, ctypes.POINTER(type(entry_ptr._obj))).contents
                ent.pid = pid
                ent.exe = exe_name
                return 1

            def _first(self, snap, entry_ptr):
                cursor_idx[0] = 0
                return self._fill(entry_ptr)

            def _next(self, snap, entry_ptr):
                return self._fill(entry_ptr)

            def _pid_to_sess(self, pid, sess_ptr):
                out = ctypes.cast(sess_ptr, ctypes.POINTER(w.DWORD)).contents
                if pid == my_pid:
                    out.value = 7
                    return 1
                for row_pid, _exe, row_sess in proc_rows:
                    if row_pid == pid:
                        if row_sess is None:
                            last_err[0] = 87  # ERROR_INVALID_PARAMETER (process exited)
                            return 0
                        out.value = row_sess
                        return 1
                return 0

            def _open_proc(self, access, inherit, pid):
                return 100 + pid

            def _times(self, handle, c_ptr, e_ptr, k_ptr, u_ptr):
                ft = ctypes.cast(c_ptr, ctypes.POINTER(w.FILETIME)).contents
                ft.dwHighDateTime = 1
                ft.dwLowDateTime = 500
                return 1

            def _img_name(self, handle, flags, buf, size_ptr):
                img = r"C:\Program Files\Tencent\QiDian\Bin\QiDian.exe"
                buf.value = img
                ctypes.cast(size_ptr, ctypes.POINTER(w.DWORD)).contents.value = len(img)
                return 1

        fake_k32 = FakeKernel32()
        with patch.object(ctypes, "WinDLL", return_value=fake_k32, create=True), patch.object(
            ctypes, "get_last_error", side_effect=lambda: last_err[0], create=True
        ):
            sess_id, found = reader_discovery._client_processes()

        self.assertEqual(sess_id, 7)
        self.assertEqual(set(found.keys()), {2002})
        self.assertEqual(found[2002][0], (1 << 32) | 500)

    # -----------------------------------------------------------------------
    # 5. P1-14(b): windows_reader.sender.Spool 瞬态重试保留 vs 不可恢复批次隔离（quarantine）
    # -----------------------------------------------------------------------

    def test_05_spool_migrates_legacy_db_retries_transient_and_quarantines_poison_batches(self):
        """Spool 平滑迁移旧表结构；瞬态 503 永不丢数据；连续 QIDIAN_MAX_BAD_BATCH_ATTEMPTS 次 422/409 自动移入 quarantine 并推进游标。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state_dir = base / "collector_state"
            state_dir.mkdir(parents=True)
            acc_dir = base / "data" / "10001"
            acc_dir.mkdir(parents=True)
            msg_db_path = acc_dir / "Msg3.0.db"

            # 1) 预置旧版 collector.sqlite3（outbound 缺少 marks_json / attempts / last_error 且无 quarantine 表）
            legacy_sqlite = state_dir / "collector.sqlite3"
            with sqlite3.connect(legacy_sqlite) as ldb:
                ldb.executescript(
                    """
                    CREATE TABLE binding (singleton INTEGER PRIMARY KEY CHECK(singleton=1), source_id TEXT NOT NULL);
                    INSERT INTO binding VALUES(1, 'seat-q');
                    CREATE TABLE marks (account TEXT, tbl TEXT, pos INTEGER, anchor TEXT, PRIMARY KEY(account,tbl));
                    CREATE TABLE outbound (seq INTEGER PRIMARY KEY, payload TEXT NOT NULL, is_heartbeat INTEGER NOT NULL);
                    """
                )

            now_ts = int(time.time()) - 60
            with sqlite3.connect(msg_db_path) as sdb:
                sdb.execute('CREATE TABLE "buddy_20002" (Time INTEGER,Rand INTEGER,SenderUin INTEGER,MsgContent BLOB,Info BLOB)')
                sdb.execute('INSERT INTO "buddy_20002" VALUES (?,?,20002,?,NULL)', (now_ts, 1, _msg_blob("毒丸批次消息1")))
                sdb.execute('INSERT INTO "buddy_20002" VALUES (?,?,10001,?,NULL)', (now_ts + 1, 2, _msg_blob("毒丸批次消息2")))

            env = {
                "QIDIAN_SOURCE_ID": "seat-q",
                "QIDIAN_API_KEY": "seat-q-secret-token",
                "RECEIVER_URL": "http://127.0.0.1:18080/v1/qidian/batches",
                "QIDIAN_ACCOUNT_ID": "10001",
                "QIDIAN_SOURCE_MODE": "snapshot",
                "QIDIAN_DB": str(msg_db_path),
                "QIDIAN_STATE_DIR": str(state_dir),
                "QIDIAN_MAX_BAD_BATCH_ATTEMPTS": "3",
            }
            with patch.dict(os.environ, env, clear=False):
                cfg = reader_sender.config()
                spool = reader_sender.Spool(cfg)
                self.addCleanup(spool.db.close)

                outbound_cols = {r[1] for r in spool.db.execute("PRAGMA table_info(outbound)").fetchall()}
                self.assertTrue({"seq", "payload", "is_heartbeat", "marks_json", "attempts", "last_error"} <= outbound_cols)
                self.assertEqual(spool.quarantined_count(), 0)

                fake_inspect = lambda **kw: (
                    {
                        "client_running": True,
                        "logged_in": True,
                        "online": True,
                        "account_id": "10001",
                        "capture_status": "configured_snapshot",
                        "data_path": str(msg_db_path),
                    },
                    msg_db_path,
                )

                pub, _loc, rows1 = reader_sender.collect(cfg, spool, fake_inspect, reader_source.load_batch)
                self.assertEqual(len(rows1), 2)
                spool.queue(pub, rows1)
                self.assertTrue(spool.has_pending_data())

                mode = ["503"]
                accepted_payloads = []

                class ControlledTransport:
                    def send(self, payload):
                        cur = mode[0]
                        if cur == "503":
                            raise urllib.error.HTTPError("http://127.0.0.1/v1/qidian/batches", 503, "Busy", None, io.BytesIO(b""))
                        if cur == "422":
                            raise urllib.error.HTTPError("http://127.0.0.1/v1/qidian/batches", 422, "Invalid", None, io.BytesIO(b""))
                        if cur == "409":
                            raise urllib.error.HTTPError("http://127.0.0.1/v1/qidian/batches", 409, "Conflict", None, io.BytesIO(b""))
                        accepted_payloads.append(json.loads(payload))

                transport = ControlledTransport()

                # 2) 连续 4 次瞬态 HTTP 503（超过阈值 3）：绝不能被误判为毒丸隔离！数据保留在 outbound 且 marks 不推进
                for expected_attempt in range(1, 5):
                    with self.assertRaises(urllib.error.HTTPError) as ctx503:
                        spool.flush(transport)
                    self.assertEqual(ctx503.exception.code, 503)
                    att, lerr = spool.db.execute("SELECT attempts,last_error FROM outbound").fetchone()
                    self.assertEqual((att, lerr), (expected_attempt, "HTTP_503"))
                self.assertEqual(spool.quarantined_count(), 0)
                self.assertEqual(spool.marks("10001"), ({}, {}))
                self.assertTrue(spool.has_pending_data())

                # 重置 attempts=0 后模拟全新批次连续遭遇 3 次 HTTP 422 不可恢复错误：
                spool.db.execute("UPDATE outbound SET attempts=0,last_error=NULL")
                mode[0] = "422"
                # 第 1、2 次 422：attempts < 3，仍抛异常重试且不推进游标
                for expected_attempt in (1, 2):
                    with self.assertRaises(urllib.error.HTTPError) as ctx422:
                        spool.flush(transport)
                    self.assertEqual(ctx422.exception.code, 422)
                    att, lerr = spool.db.execute("SELECT attempts,last_error FROM outbound").fetchone()
                    self.assertEqual((att, lerr), (expected_attempt, "HTTP_422"))
                    self.assertEqual(spool.quarantined_count(), 0)
                    self.assertEqual(spool.marks("10001"), ({}, {}))

                # 第 3 次 422（达到 QIDIAN_MAX_BAD_BATCH_ATTEMPTS=3）：
                # 自动移入 quarantine 表、推进 marks 越过 rowid=1..2、清空 outbound 阻塞！
                sent_on_quarantine = spool.flush(transport)
                self.assertEqual(sent_on_quarantine, 0)
                self.assertEqual(spool.quarantined_count(), 1)
                self.assertEqual(spool.last_quarantine_error(), "HTTP_422")
                self.assertFalse(spool.has_pending_data())
                self.assertEqual(
                    spool.marks("10001"),
                    ({"buddy_20002": 2}, {"buddy_20002": rows1[1][2]["message_id"]}),
                )

                # 3) 写入第 3 条正常消息 -> collect() 已解除阻塞，仅采集增量 rowid=3 并正常发送成功！
                with sqlite3.connect(msg_db_path) as sdb:
                    sdb.execute('INSERT INTO "buddy_20002" VALUES (?,?,20002,?,NULL)', (now_ts + 2, 3, _msg_blob("后续正常消息3")))
                mode[0] = "200"
                pub3, _loc3, rows3 = reader_sender.collect(cfg, spool, fake_inspect, reader_source.load_batch)
                self.assertEqual([r[2]["raw_text"] for r in rows3], ["后续正常消息3"])
                spool.queue(pub3, rows3)
                self.assertEqual(spool.flush(transport), 1)
                self.assertEqual(len(accepted_payloads), 1)
                self.assertEqual(accepted_payloads[0]["messages"][0]["raw_text"], "后续正常消息3")
                self.assertEqual(spool.marks("10001")[0], {"buddy_20002": 3})

                # 4) 再模拟第 2 个被 409 隔离的批次（outbound 曾被清空并重用 seq=1），验证 quarantine 主键绝不冲突
                with sqlite3.connect(msg_db_path) as sdb:
                    sdb.execute('INSERT INTO "buddy_20002" VALUES (?,?,20002,?,NULL)', (now_ts + 3, 4, _msg_blob("冲突毒丸消息4")))
                pub4, _, rows4 = reader_sender.collect(cfg, spool, fake_inspect, reader_source.load_batch)
                spool.queue(pub4, rows4)
                mode[0] = "409"
                for _ in range(2):
                    with self.assertRaises(urllib.error.HTTPError):
                        spool.flush(transport)
                self.assertEqual(spool.flush(transport), 0)
                self.assertEqual(spool.quarantined_count(), 2)
                self.assertEqual(spool.last_quarantine_error(), "HTTP_409")
                self.assertEqual(spool.marks("10001")[0], {"buddy_20002": 4})

    # -----------------------------------------------------------------------
    # 6. P2-6 (Standalone): bootstrap.ps1 wait_kernel 自动清零逻辑与脚本结构核验
    # -----------------------------------------------------------------------

    def test_06_standalone_bootstrap_ps1_wait_kernel_boot_stamp_and_auto_clear_semantics(self):
        """核验 bootstrap.ps1 结构不变量与 Test-WaitKernel 在同次启动运行中、wsl --shutdown 后、Windows 重启后及旧布尔状态下的精确行为。"""
        ps1_path = ROOT / "deploy" / "standalone" / "windows" / "bootstrap.ps1"
        raw_bytes = ps1_path.read_bytes()
        # PowerShell 脚本保持无 BOM UTF-8 与标准括号闭合
        self.assertFalse(raw_bytes.startswith(b"\xef\xbb\xbf"))
        script = raw_bytes.decode("utf-8")

        # 1) 关键结构与 AST/正则不变量核验
        self.assertIn("function Test-WaitKernel($State)", script)
        self.assertNotIn("$State.wait_kernel=$true", script)
        self.assertNotIn("if ($state.wait_kernel) { Fail 'WSL_KERNEL_RESTART_REQUIRED' }", script)
        self.assertRegex(script, r"\$State\.wait_kernel\s*=\s*\(Boot-Stamp\)\s*;\s*Save-State\s+\$State")

        # Check 与 Status 两个分支均必须通过 Test-WaitKernel 判定而非死锁布尔值
        check_and_status_calls = re.findall(
            r"if\s*\(\s*Test-WaitKernel\s+\$state\s*\)\s*\{\s*Fail\s+'WSL_KERNEL_RESTART_REQUIRED'\s*\}",
            script,
        )
        self.assertEqual(len(check_and_status_calls), 2)

        # 提取 Test-WaitKernel 函数体并校验关键条件与大括号平衡
        m_fn = re.search(
            r"function\s+Test-WaitKernel\(\$State\)\s*\{(?P<body>.*?)\n\}",
            script,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(m_fn, "Test-WaitKernel function block missing")
        fn_body = m_fn.group("body")
        self.assertIn("if (-not $State.wait_kernel) { return $false }", fn_body)
        self.assertIn("$State.wait_kernel -is [string]", fn_body)
        self.assertIn("($State.wait_kernel -eq (Boot-Stamp)) -and (Has-RunningWsl2)", fn_body)
        self.assertIn("$State.wait_kernel = $false", fn_body)
        self.assertIn("Save-State $State", fn_body)

        # 核验整份 PowerShell 脚本剔除字符串与注释后的 {} / () 完全配对闭合
        stripped = re.sub(r"'[^']*'|\"(?:\\.|[^\"])*\"|#[^\r\n]*", "", script)
        self.assertEqual(stripped.count("{"), stripped.count("}"))
        self.assertEqual(stripped.count("("), stripped.count(")"))

        # 2) 复刻 bootstrap.ps1 的 Read-State / Save-State / Test-WaitKernel 状态机，对真实 JSON 状态文件验证全部迁移路径
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "bootstrap-state.json"

            def save_state(st: dict) -> None:
                marker.write_text(json.dumps(st, separators=(",", ":")), encoding="utf-8")

            def read_state() -> dict:
                if marker.is_file():
                    st = json.loads(marker.read_text(encoding="utf-8"))
                    if "wait_kernel" not in st:
                        st["wait_kernel"] = False
                    return st
                return {"owner": "huaxia-qidian-v1", "phase": "new", "wait_boot": "", "wait_kernel": False}

            def eval_test_wait_kernel(st: dict, *, boot_stamp_fn, has_running_wsl2_fn) -> bool:
                wk = st.get("wait_kernel")
                if not wk:
                    return False
                if isinstance(wk, str):
                    pending = (wk == boot_stamp_fn()) and bool(has_running_wsl2_fn())
                else:
                    pending = bool(has_running_wsl2_fn())
                if pending:
                    return True
                st["wait_kernel"] = False
                save_state(st)
                return False

            # 场景 A：默认 wait_kernel=False -> 快速路径直接返回 False，不触发 WMI 或 wsl.exe 调用
            st0 = read_state()
            self.assertFalse(
                eval_test_wait_kernel(
                    st0,
                    boot_stamp_fn=lambda: (_ for _ in ()).throw(AssertionError("should not query Boot-Stamp")),
                    has_running_wsl2_fn=lambda: (_ for _ in ()).throw(AssertionError("should not query WSL2")),
                )
            )

            # 场景 B：Prepare 写入当前 Boot-Stamp "639008352000000000"，用户既未重启也未执行 wsl --shutdown -> 仍需重启内核 (True)
            save_state({
                "owner": "huaxia-qidian-v1",
                "phase": "importing",
                "wait_boot": "",
                "wait_kernel": "639008352000000000",
            })
            st_pending = read_state()
            self.assertTrue(
                eval_test_wait_kernel(
                    st_pending,
                    boot_stamp_fn=lambda: "639008352000000000",
                    has_running_wsl2_fn=lambda: True,
                )
            )
            self.assertEqual(read_state()["wait_kernel"], "639008352000000000")

            # 场景 C：未重启 Windows（Boot-Stamp 不变），但用户执行了 wsl --shutdown（Has-RunningWsl2=False）-> 自动清零并落盘 false！
            self.assertFalse(
                eval_test_wait_kernel(
                    st_pending,
                    boot_stamp_fn=lambda: "639008352000000000",
                    has_running_wsl2_fn=lambda: False,
                )
            )
            self.assertIs(read_state()["wait_kernel"], False)

            # 场景 D：用户重启了 Windows（Boot-Stamp 变为新值），哪怕开机后已有 WSL2 实例运行（已加载新 .wslconfig 内核）-> 自动清零并落盘 false！
            save_state({
                "owner": "huaxia-qidian-v1",
                "phase": "importing",
                "wait_boot": "",
                "wait_kernel": "639008352000000000",
            })
            st_rebooted = read_state()
            self.assertFalse(
                eval_test_wait_kernel(
                    st_rebooted,
                    boot_stamp_fn=lambda: "639008399999999999",
                    has_running_wsl2_fn=lambda: True,
                )
            )
            self.assertIs(read_state()["wait_kernel"], False)

            # 场景 E：兼容升级前遗留的布尔值 "wait_kernel": true -> WSL2 仍在跑时返回 True，WSL2 停机后自动清零落盘 false
            save_state({
                "owner": "huaxia-qidian-v1",
                "phase": "importing",
                "wait_boot": "",
                "wait_kernel": True,
            })
            st_legacy = read_state()
            self.assertTrue(
                eval_test_wait_kernel(
                    st_legacy,
                    boot_stamp_fn=lambda: "639008352000000000",
                    has_running_wsl2_fn=lambda: True,
                )
            )
            self.assertFalse(
                eval_test_wait_kernel(
                    st_legacy,
                    boot_stamp_fn=lambda: "639008352000000000",
                    has_running_wsl2_fn=lambda: False,
                )
            )
            self.assertIs(read_state()["wait_kernel"], False)


if __name__ == "__main__":
    unittest.main()
