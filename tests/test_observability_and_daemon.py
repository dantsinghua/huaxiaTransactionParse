"""全链路详尽分级日志（INGRESS/PARSE/DIFY/DELIVER/DB/ES/SYNC/REDIS）、纯标准库 Redis 客户端及无 root 启停守护脚本测试。"""
import json
import logging
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "deploy" / "intranet") not in sys.path:
    sys.path.insert(0, str(ROOT / "deploy" / "intranet"))

from runtime import entity_sync, obs_log  # noqa: E402
from runtime.redis_client import RedisClient, load_redis  # noqa: E402


class _MiniRedisState:
    def __init__(self, password="secret"):
        self.lock = threading.Lock()
        self.password = password
        self.kv = {}


class _MiniRespHandler(socketserver.StreamRequestHandler):
    def _read_frame(self):
        head = self.rfile.readline()
        if not head:
            return None
        if not head.startswith(b"*"):
            return None
        argc = int(head[1:-2])
        parts = []
        for _ in range(argc):
            bulk_head = self.rfile.readline()
            size = int(bulk_head[1:-2])
            data = self.rfile.read(size)
            self.rfile.read(2)
            parts.append(data.decode("utf-8"))
        return parts

    def _send_simple(self, text):
        self.wfile.write(f"+{text}\r\n".encode("utf-8"))

    def _send_err(self, text):
        self.wfile.write(f"-{text}\r\n".encode("utf-8"))

    def _send_int(self, num):
        self.wfile.write(f":{num}\r\n".encode("utf-8"))

    def _send_bulk(self, text):
        if text is None:
            self.wfile.write(b"$-1\r\n")
            return
        raw = text.encode("utf-8")
        self.wfile.write(f"${len(raw)}\r\n".encode("ascii") + raw + b"\r\n")

    def handle(self):
        authed = not bool(self.server.state.password)
        while True:
            cmd = self._read_frame()
            if cmd is None:
                break
            op = cmd[0].upper()
            if op == "AUTH":
                pwd = cmd[-1]
                if pwd == self.server.state.password:
                    authed = True
                    self._send_simple("OK")
                else:
                    self._send_err("WRONGPASS invalid username-password pair")
                continue
            if not authed:
                self._send_err("NOAUTH Authentication required")
                continue
            if op == "SELECT":
                self._send_simple("OK")
            elif op == "PING":
                self._send_simple("PONG")
            elif op == "INFO":
                info = (
                    "# Server\r\nredis_version:7.2.4\r\nuptime_in_seconds:3600\r\n"
                    "# Clients\r\nconnected_clients:4\r\n"
                    "# Memory\r\nused_memory_human:2.10M\r\n"
                    "# Replication\r\nrole:master\r\n"
                )
                self._send_bulk(info)
            elif op == "GET":
                with self.server.state.lock:
                    val = self.server.state.kv.get(cmd[1])
                self._send_bulk(val)
            elif op == "SET":
                key, val = cmd[1], cmd[2]
                upper_opts = [x.upper() for x in cmd[3:]]
                with self.server.state.lock:
                    if "NX" in upper_opts and key in self.server.state.kv:
                        self._send_bulk(None)
                    else:
                        self.server.state.kv[key] = val
                        self._send_simple("OK")
            elif op == "DEL":
                with self.server.state.lock:
                    existed = 1 if cmd[1] in self.server.state.kv else 0
                    self.server.state.kv.pop(cmd[1], None)
                self._send_int(existed)
            elif op == "INCR":
                with self.server.state.lock:
                    cur = int(self.server.state.kv.get(cmd[1], "0")) + 1
                    self.server.state.kv[cmd[1]] = str(cur)
                self._send_int(cur)
            elif op == "EVAL":
                key, token = cmd[3], cmd[4]
                with self.server.state.lock:
                    if self.server.state.kv.get(key) == token:
                        del self.server.state.kv[key]
                        self._send_int(1)
                    else:
                        self._send_int(0)
            else:
                self._send_err(f"ERR unknown command {op}")


class _MiniRedisServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, password="secret"):
        self.state = _MiniRedisState(password=password)
        super().__init__(("127.0.0.1", 0), _MiniRespHandler)


class ObservabilityAndDaemonTests(unittest.TestCase):
    def test_rotating_file_logging_and_redaction(self):
        self.assertEqual(
            obs_log.redact_url("redis://:s3cr3t@10.20.30.40:6379/2"),
            "redis://:***@10.20.30.40:6379/2",
        )
        self.assertEqual(
            obs_log.redact_url("https://dify.bank.intra/v1?api_key=abcdef&mode=fast"),
            "https://dify.bank.intra/v1?api_key=***&mode=fast",
        )
        with tempfile.TemporaryDirectory() as tmp:
            old_env = {k: os.environ.get(k) for k in ("LOG_DIR", "LOG_CONSOLE", "LOG_LEVEL")}
            try:
                os.environ["LOG_DIR"] = tmp
                os.environ["LOG_CONSOLE"] = "false"
                os.environ["LOG_LEVEL"] = "DEBUG"
                obs_log.setup_logging("receiver", force=True)
                obs_log.log_info("INGRESS", "batch_received", source_id="src-1", messages=3, sessions=["a1->b1"])
                obs_log.log_error("DB", "mysql_connect_failed", host="10.0.0.5", port=3306)

                rec_log = (Path(tmp) / "receiver.log").read_text(encoding="utf-8")
                err_log = (Path(tmp) / "error.log").read_text(encoding="utf-8")
                self.assertIn("[INGRESS] batch_received | source_id=src-1 messages=3 sessions=[a1->b1]", rec_log)
                self.assertIn("[DB] mysql_connect_failed | host=10.0.0.5 port=3306", rec_log)
                self.assertIn("[DB] mysql_connect_failed | host=10.0.0.5 port=3306", err_log)
                self.assertNotIn("batch_received", err_log)
            finally:
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
                root_logger = logging.getLogger("huaxia")
                for h in list(root_logger.handlers):
                    root_logger.removeHandler(h)
                    h.close()
                root_logger.addHandler(logging.NullHandler())

    def test_redis_client_lock_cache_epoch_and_graceful_degradation(self):
        server = _MiniRedisServer(password="bank-pass")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host, port = server.server_address
        old_url = os.environ.get("REDIS_URL")
        try:
            os.environ["REDIS_URL"] = f"redis://:bank-pass@{host}:{port}/1"
            client = load_redis()
            self.assertIsNotNone(client)
            self.assertIn(":***@", client.display_url)

            with self.assertLogs("huaxia", level="INFO") as captured:
                info = client.ping_info()
                self.assertEqual(info["redis_version"], "7.2.4")
                self.assertEqual(info["role"], "master")

                # 分布式会话锁获取、冲突与释放
                self.assertTrue(client.acquire_session_lock("parse", "scope-a1-b1", "lease-1", 60))
                self.assertFalse(client.acquire_session_lock("parse", "scope-a1-b1", "lease-2", 60))
                client.release_session_lock("parse", "scope-a1-b1", "lease-1")
                self.assertTrue(client.acquire_session_lock("parse", "scope-a1-b1", "lease-2", 60))
                client.release_session_lock("parse", "scope-a1-b1", "lease-2")

                # 心跳镜像与 ES 模糊匹配缓存 + entity-sync 版本号递增失效
                client.record_heartbeat("qidian-1", {"account_id": "a1", "capture_status": "ok"})
                query = {"entity_types": ["institution"], "text": "中信"}
                self.assertIsNone(client.cache_get_es_match("hx-master", query))
                payload = {"protocol": "huaxia.entity-fuzzy.v1", "matches": [{"entity_id": "org-1"}]}
                client.cache_set_es_match("hx-master", query, payload)
                self.assertEqual(client.cache_get_es_match("hx-master", query), payload)

                # entity-sync 更新主数据后递增 epoch，旧缓存自动失效
                self.assertEqual(client.bump_es_index_epoch("hx-master"), 1)
                self.assertIsNone(client.cache_get_es_match("hx-master", query))
                client.close()

            joined = "\n".join(captured.output)
            self.assertIn("redis_health_ok", joined)
            self.assertIn("session_lock_acquired", joined)
            self.assertIn("session_lock_busy", joined)
            self.assertIn("heartbeat_mirrored", joined)
            self.assertIn("es_cache_hit", joined)
            self.assertIn("es_cache_epoch_bumped", joined)
        finally:
            if old_url is None:
                os.environ.pop("REDIS_URL", None)
            else:
                os.environ["REDIS_URL"] = old_url
            server.shutdown()
            server.server_close()

        # 验证 Redis 宕机不可达时自动无损降级为 MySQL 锁（不中断业务）
        dead_client = RedisClient("127.0.0.1", 1, timeout=1)
        with self.assertLogs("huaxia", level="WARNING") as warn_logs:
            self.assertTrue(dead_client.acquire_session_lock("parse", "scope-fallback", "lease-x", 30))
        self.assertIn("session_lock_fallback_mysql", "\n".join(warn_logs.output))

    def test_entity_sync_emits_detailed_page_and_row_logs(self):
        class _Src:
            def __init__(self):
                self.done = False

            def fetch(self, cursor, batch):
                if self.done:
                    return []
                self.done = True
                return [
                    {
                        "entity_id": "bond-ok",
                        "entity_type": "bond",
                        "name": "24国开10",
                        "aliases_json": '["国开10"]',
                        "codes_json": '["240210.IB"]',
                        "metadata_json": "{}",
                        "version_no": 1,
                        "reviewed": 1,
                        "status": "active",
                        "active": 1,
                        "updated_at": datetime(2026, 12, 8, 9, 0, 0),
                    },
                    {
                        "entity_id": "bond-bad",
                        "entity_type": "bond",
                        "name": "坏数据行",
                        "aliases_json": "{bad-json",
                        "codes_json": "[]",
                        "metadata_json": "{}",
                        "version_no": 1,
                        "reviewed": 1,
                        "status": "active",
                        "active": 1,
                        "updated_at": datetime(2026, 12, 8, 9, 0, 1),
                    },
                ]

        class _Idx:
            def bulk(self, actions):
                return None

        with tempfile.TemporaryDirectory() as folder, self.assertLogs("huaxia", level="INFO") as logs:
            summary = entity_sync.run_sync(_Src(), _Idx(), Path(folder) / "state.json", 10, True)
        self.assertEqual(summary["indexed"], 1)
        self.assertEqual(summary["rejected"], 1)
        joined = "\n".join(logs.output)
        self.assertIn("sync_run_started", joined)
        self.assertIn("sync_row_rejected", joined)
        self.assertIn("bond-bad", joined)
        self.assertIn("sync_page_committed", joined)
        self.assertIn("sync_run_finished", joined)

    def test_non_root_service_ctl_start_auto_restart_status_logs_and_stop(self):
        """验证无 root / 无 sudo 场景下 start.sh -> 进程崩溃自动重拉 -> status.sh -> logs.sh -> stop.sh 完整闭环。"""
        pkg_dir = ROOT / "deploy" / "intranet" / "packaging"
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp)
            for script in ("service-ctl.sh", "start.sh", "stop.sh", "restart.sh", "status.sh", "logs.sh"):
                shutil.copyfile(pkg_dir / script, app / script)
                (app / script).chmod(0o755)

            (app / "receiver.env").write_text("MYSQL_HOST=127.0.0.1\n", encoding="utf-8")
            mock_receiver = app / "receiver"
            mock_receiver.write_text(
                "#!/bin/sh\n"
                "set -eu\n"
                "if [ \"${1:-}\" = \"check-config\" ]; then\n"
                "  echo '{\"event\":\"check-config\",\"status\":\"ok\"}'\n"
                "  exit 0\n"
                "fi\n"
                "mkdir -p \"${LOG_DIR:-./logs}\"\n"
                "printf '2026-12-08 09:30:00.000 [INFO] [pid:%s/MainThread] [PARSE] mock_worker_ready | status=ok\\n' \"$$\" >> \"${LOG_DIR:-./logs}/receiver.log\"\n"
                "trap 'exit 0' TERM INT\n"
                "while :; do sleep 1; done\n",
                encoding="utf-8",
            )
            mock_receiver.chmod(0o755)

            start_res = subprocess.run([str(app / "start.sh")], cwd=app, capture_output=True, text=True, timeout=10)
            self.assertEqual(start_res.returncode, 0, start_res.stderr)
            self.assertIn("启动成功", start_res.stdout)

            pid_file = app / "run" / "receiver.pid"
            sup_file = app / "run" / "receiver-supervisor.pid"
            self.assertTrue(pid_file.is_file())
            self.assertTrue(sup_file.is_file())
            first_pid = int(pid_file.read_text().strip())

            try:
                # 模拟工作进程意外崩溃（SIGKILL），验证守护进程在 ~3 秒后自动重新拉起新进程
                os.kill(first_pid, 9)
                new_pid = None
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    if pid_file.is_file():
                        txt = pid_file.read_text().strip()
                        if txt.isdigit() and int(txt) != first_pid:
                            try:
                                os.kill(int(txt), 0)
                                new_pid = int(txt)
                                break
                            except OSError:
                                pass
                    time.sleep(0.3)
                self.assertIsNotNone(new_pid, "supervisor failed to respawn crashed receiver")
                self.assertNotEqual(new_pid, first_pid)

                # 验证 status.sh 与模块化 logs.sh parse
                status_res = subprocess.run([str(app / "status.sh")], cwd=app, capture_output=True, text=True, timeout=10)
                self.assertEqual(status_res.returncode, 0)
                self.assertIn("RUNNING", status_res.stdout)

                logs_res = subprocess.run([str(app / "logs.sh"), "parse"], cwd=app, capture_output=True, text=True, timeout=10)
                self.assertEqual(logs_res.returncode, 0)
                self.assertIn("[PARSE] mock_worker_ready", logs_res.stdout)
            finally:
                stop_res = subprocess.run([str(app / "stop.sh")], cwd=app, capture_output=True, text=True, timeout=25)
                self.assertEqual(stop_res.returncode, 0, stop_res.stderr)

            self.assertFalse(pid_file.exists())
            self.assertFalse(sup_file.exists())
            self.assertTrue((app / "run" / "manual.disabled").is_file())

            # 手动 stop 后 ensure 不应违背运维意图强行重启
            ensure_res = subprocess.run([str(app / "service-ctl.sh"), "ensure"], cwd=app, capture_output=True, text=True, timeout=10)
            self.assertEqual(ensure_res.returncode, 0)
            self.assertFalse(pid_file.exists())


if __name__ == "__main__":
    unittest.main()
