"""QTrade / 企点采集端 HTTP POST -> 内网 message_receiver 全链路安全、契约、幂等容错与并发保序严格测试套件。

100% Python 标准库 unittest，离线沙箱可运行，覆盖：
1. 真实 SQLite TLV 原始库（含 TD dwMsgSeq 与 Protobuf Elem.45 回复引用）-> windows_reader 采集打包
   -> 真实 HTTP POST /v1/qidian/batches -> BatchHandler 鉴权与 X-Huaxia-Batch-ID 回执核验
   -> 事务级内存 InnoDB 兼容引擎驱动真实 MySQLStore + outbox
   -> ScopeCoordinator 多线程并发消费 -> 真实 HTTP Mock Dify (/info, /files/upload, /workflows/run)
   -> 真实 HTTP Mock Downstream 幂等投递全闭环；
2. 鉴权、跨席位防伪造（source_id 绑定 + X-Huaxia-Verified-Source）、路径/大小/非法 JSON 边界与 NoRedirect 防凭据泄露；
3. 报文契约与原图附件完整性硬校验（protocol/batch_id/status/100条上限、source_text_complete 严格布尔、
   16张图片上限/Base64/size_bytes/sha256 篡改拦截、text->image/mixed 自动升级、残缺图片集零子集推断）；
4. 幂等重放、防篡改冲突（BATCH_ID_CONFLICT / MESSAGE_ID_CONTENT_CONFLICT 原子回滚）与游标断点续传；
5. 6 会话 x 6 条 = 36 条消息跨多批并发 HTTP POST + 多 worker ScopeCoordinator 跨会话并行、同会话 0 乱序 0 重入严格审计。
"""
from __future__ import annotations

import base64
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import sqlite3
import sys
import tempfile
import threading
import time
import types
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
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

from pymysql.err import IntegrityError as PyMySQLIntegrityError  # noqa: E402
from runtime import feed, outbox, service  # noqa: E402
from runtime.mysql_store import MySQLStore  # noqa: E402
from windows_reader import discovery as reader_discovery  # noqa: E402
from windows_reader import sender as reader_sender  # noqa: E402
from windows_reader import source as reader_source  # noqa: E402


# ---------------------------------------------------------------------------
# 1. 原生企点 SQLite / TLV / TD / Protobuf Elem.45 回复引用构造工具
# ---------------------------------------------------------------------------

VALID_1X1_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


def _tlv(tag: int, value: bytes) -> bytes:
    return bytes([tag]) + len(value).to_bytes(2, "little") + value


def _varint(value: int) -> bytes:
    out = bytearray()
    while value > 127:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def _pb_scalar(field: int, value: int) -> bytes:
    return _varint(field << 3) + _varint(value)


def _pb_bytes(field: int, value: bytes) -> bytes:
    return _varint((field << 3) | 2) + _varint(len(value)) + value


def _td_dw_msg_seq(seq_num: int) -> bytes:
    raw = "dwMsgSeq".encode("utf-16le")
    mask = (len(raw) & 255) ^ (len(raw) >> 8)
    encoded = bytes((~b & 255) ^ mask for b in raw)
    return (
        _tlv(
            0,
            b"TD\x01\x01\x01\x00\x06"
            + len(raw).to_bytes(2, "little")
            + encoded
            + b"\x04\x00\x00\x00"
            + seq_num.to_bytes(4, "little"),
        )
    )


def _reply_tlv(orig_seq: int, sender_uin: int, orig_time: int, quoted_preview: str = "") -> bytes:
    extra = b""
    if quoted_preview:
        extra = _pb_bytes(5, _pb_bytes(1, _pb_bytes(1, quoted_preview.encode("utf-8"))))
    source_msg = _pb_scalar(1, orig_seq) + _pb_scalar(2, sender_uin) + _pb_scalar(3, orig_time) + extra
    return _tlv(25, _tlv(1, _pb_bytes(45, source_msg)))


def _image_tlv(rel_path: str, md5_bytes: bytes | None = None) -> bytes:
    inner = _tlv(2, rel_path.encode("utf-16le"))
    if md5_bytes is not None:
        inner = _tlv(1, md5_bytes) + inner
    return _tlv(3, inner)


def _msg_blob(text: str = "", extra: bytes = b"") -> bytes:
    body = b"MSG\0" + bytes(24)
    if text != "":
        body += _tlv(1, _tlv(1, text.encode("utf-16le")))
    return body + extra


def _make_png_attachment(raw_bytes: bytes = VALID_1X1_PNG) -> dict:
    return {
        "status": "available",
        "size_bytes": len(raw_bytes),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "data_base64": base64.b64encode(raw_bytes).decode("ascii"),
    }


def _valid_status(account_id: str | None = "10001", observed_at: str = "2026-12-08T01:00:00+00:00") -> dict:
    return {
        "client_running": True,
        "logged_in": True,
        "online": True,
        "account_id": account_id,
        "observed_at": observed_at,
        "capture_status": "ready",
    }


def _valid_wire_message(
    account_id: str = "10001",
    conversation_id: str = "qidian:10001:buddy_20002",
    seq: int = 1,
    text: str = "出7天 5000万 1.85%",
    *,
    message_id: str | None = None,
    sender_id: str = "20002",
    direction: str = "received",
    content_type: str = "text",
    source_text_complete: object = True,
    images: list | None = None,
    message_time: str | None = None,
) -> dict:
    ts = message_time or f"2026-12-08T01:00:{(seq % 60):02d}+00:00"
    msg = {
        "message_id": message_id or f"msg-{account_id}-{conversation_id}-{seq}",
        "source_account_id": account_id,
        "conversation_id": conversation_id,
        "conversation_type": "private",
        "sender_id": sender_id,
        "message_direction": direction,
        "message_time": ts,
        "raw_text": text,
        "source_sequence": seq,
        "content_type": content_type,
        "source_text_complete": source_text_complete,
        "original_images": [] if images is None else images,
    }
    return msg


# ---------------------------------------------------------------------------
# 2. 支持真实事务提交/回滚（ACID）与真实 MySQLStore/outbox SQL 的内存 InnoDB 兼容层
# ---------------------------------------------------------------------------


class TransactionalMemoryMySQLDB:
    """支持真实 MySQLStore 与 outbox 全部 SQL 语义（含主键唯一约束 1062、事务原子回滚、会话租约与队头保序）的内存引擎。"""

    def __init__(self):
        self.lock = threading.RLock()
        self.clock_offset = timedelta(0)
        self.tables = {
            "hx_received_batches": {},   # batch_key -> dict
            "hx_receiver_status": {},    # source_key -> dict
            "hx_conversations": {},      # scope_key -> dict
            "hx_messages": {},           # message_key -> dict
            "hx_revisions": {},          # (scope_key, inquiry_key, version) -> dict
            "hx_runs": {},               # run_key -> dict
            "hx_result_outbox": {},      # delivery_id -> dict
        }

    def utc_now(self) -> datetime:
        return datetime.now(timezone.utc).replace(tzinfo=None) + self.clock_offset

    def advance_seconds(self, seconds: float) -> None:
        with self.lock:
            self.clock_offset += timedelta(seconds=seconds)

    def connect(self) -> "_MemoryMySQLConnection":
        return _MemoryMySQLConnection(self)


class _MemoryMySQLCursor:
    def __init__(self, conn: "_MemoryMySQLConnection"):
        self._conn = conn
        self._rows: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql: str, args: tuple = ()):
        self._rows = self._conn._execute(sql, tuple(args))
        return len(self._rows)

    def fetchone(self):
        return copy.deepcopy(self._rows[0]) if self._rows else None

    def fetchall(self):
        return copy.deepcopy(self._rows)


class _MemoryMySQLConnection:
    def __init__(self, engine: TransactionalMemoryMySQLDB):
        self._engine = engine
        self._in_tx = False
        self._snapshot = None

    def begin(self):
        self._engine.lock.acquire()
        self._in_tx = True
        self._snapshot = copy.deepcopy(self._engine.tables)

    def commit(self):
        if self._in_tx:
            self._snapshot = None
            self._in_tx = False
            self._engine.lock.release()

    def rollback(self):
        if self._in_tx:
            self._engine.tables = self._snapshot
            self._snapshot = None
            self._in_tx = False
            self._engine.lock.release()

    def close(self):
        if self._in_tx:
            self.rollback()

    def cursor(self):
        return _MemoryMySQLCursor(self)

    def _execute(self, sql: str, args: tuple) -> list[dict]:
        norm = " ".join(sql.strip().split())
        with self._engine.lock:
            now = self._engine.utc_now()
            t = self._engine.tables

            # 1. hx_received_batches
            if norm.startswith("INSERT INTO hx_received_batches"):
                batch_key, source_id, batch_id, payload_hash, msg_count = args
                if batch_key in t["hx_received_batches"]:
                    raise PyMySQLIntegrityError(1062, "Duplicate entry for batch_key")
                t["hx_received_batches"][batch_key] = {
                    "batch_key": batch_key,
                    "source_id": source_id,
                    "batch_id": batch_id,
                    "payload_hash": payload_hash,
                    "message_count": msg_count,
                    "received_at": now,
                }
                return []

            if norm.startswith("SELECT payload_hash FROM hx_received_batches WHERE batch_key=%s"):
                row = t["hx_received_batches"].get(args[0])
                return [{"payload_hash": row["payload_hash"]}] if row else []

            # 2. hx_receiver_status
            if norm.startswith("INSERT INTO hx_receiver_status"):
                source_key, source_id, batch_id, status_json, observed = args
                existing = t["hx_receiver_status"].get(source_key)
                if existing is None or observed >= existing["observed_at"]:
                    t["hx_receiver_status"][source_key] = {
                        "source_key": source_key,
                        "source_id": source_id,
                        "batch_id": batch_id,
                        "status_json": status_json,
                        "observed_at": observed,
                        "received_at": now,
                    }
                return []

            # 3. hx_messages 写入与幂等核验
            if norm == "SELECT scope_key FROM hx_messages WHERE message_key=%s":
                row = t["hx_messages"].get(args[0])
                return [{"scope_key": row["scope_key"]}] if row else []

            if norm == "SELECT scope_key,raw_json FROM hx_messages WHERE message_key=%s":
                row = t["hx_messages"].get(args[0])
                return [{"scope_key": row["scope_key"], "raw_json": row["raw_json"]}] if row else []

            if norm.startswith("SELECT raw_json,original_images_json,source_complete FROM hx_messages WHERE message_key=%s"):
                row = t["hx_messages"].get(args[0])
                if not row:
                    return []
                return [{
                    "raw_json": row["raw_json"],
                    "original_images_json": row["original_images_json"],
                    "source_complete": row["source_complete"],
                }]

            if norm.startswith("UPDATE hx_messages SET original_images_json=COALESCE(%s,original_images_json)"):
                images, quality, key = args
                row = t["hx_messages"][key]
                if images is not None:
                    row["original_images_json"] = images
                if quality is not None:
                    row["source_complete"] = int(bool(quality))
                return []

            if norm.startswith("INSERT INTO hx_messages"):
                key, mid, scope, occurred_at, seq, raw_json, images, quality = args
                if key in t["hx_messages"]:
                    raise PyMySQLIntegrityError(1062, "Duplicate entry for message_key")
                t["hx_messages"][key] = {
                    "message_key": key,
                    "message_id": mid,
                    "scope_key": scope,
                    "occurred_at": occurred_at,
                    "source_sequence": seq,
                    "received_at": now,
                    "raw_json": raw_json,
                    "original_images_json": images,
                    "source_complete": None if quality is None else int(bool(quality)),
                    "status": "pending",
                    "parsed_json": None,
                    "privacy_filtered": 0,
                    "error": None,
                    "attempts": 0,
                }
                return []

            if norm == "SELECT 1 FROM hx_messages WHERE status='pending' LIMIT 1":
                for row in t["hx_messages"].values():
                    if row["status"] == "pending":
                        return [{"1": 1}]
                return []

            # 4. hx_conversations 状态与会话级排他租约
            if norm.startswith("INSERT INTO hx_conversations"):
                scope, state_json = args
                if scope not in t["hx_conversations"]:
                    t["hx_conversations"][scope] = {
                        "scope_key": scope,
                        "version": 0,
                        "state_json": state_json,
                        "lease_id": None,
                        "lease_until": None,
                        "updated_at": now,
                    }
                return []

            if norm == "UPDATE hx_conversations SET lease_id=NULL WHERE scope_key=%s":
                conv = t["hx_conversations"].get(args[0])
                if conv is not None:
                    conv["lease_id"] = None
                return []

            if norm.startswith("UPDATE hx_conversations SET lease_id=IF(lease_id IS NULL"):
                conv = t["hx_conversations"].get(args[0])
                if conv is not None and conv["lease_id"] is not None and not conv["lease_id"].startswith("!"):
                    conv["lease_id"] = "!" + conv["lease_id"][1:]
                return []

            if norm == "SELECT state_json FROM hx_conversations WHERE scope_key=%s FOR UPDATE":
                conv = t["hx_conversations"].get(args[0])
                return [{"state_json": conv["state_json"]}] if conv else []

            if norm == "UPDATE hx_conversations SET state_json=%s WHERE scope_key=%s":
                state_json, scope = args
                t["hx_conversations"][scope]["state_json"] = state_json
                return []

            if norm.startswith("SELECT c.* FROM hx_conversations c WHERE"):
                excluded: set[str] = set()
                target_scope: str | None = None
                if "AND c.scope_key=%s" in norm:
                    target_scope = args[0]
                elif "AND c.scope_key NOT IN" in norm:
                    excluded = set(args)
                candidates = []
                for skey, conv in t["hx_conversations"].items():
                    if target_scope and skey != target_scope:
                        continue
                    if not target_scope and skey in excluded:
                        continue
                    if conv["lease_until"] is not None and conv["lease_until"] > now:
                        continue
                    has_pending = any(
                        m["scope_key"] == skey and m["status"] == "pending"
                        for m in t["hx_messages"].values()
                    )
                    if has_pending:
                        candidates.append(conv)
                candidates.sort(key=lambda c: (c["updated_at"], c["scope_key"]))
                return [candidates[0]] if candidates else []

            if norm.startswith("SELECT * FROM hx_messages WHERE scope_key=%s AND status='pending'"):
                scope = args[0]
                pending = [
                    m for m in t["hx_messages"].values()
                    if m["scope_key"] == scope and m["status"] == "pending"
                ]
                pending.sort(key=lambda m: (m["occurred_at"], m["source_sequence"], m["received_at"], m["message_key"]))
                return [pending[0]] if pending else []

            if norm.startswith("UPDATE hx_conversations SET lease_id=%s,lease_until=TIMESTAMPADD"):
                lease, lease_seconds, scope = args
                conv = t["hx_conversations"][scope]
                conv["lease_id"] = lease
                conv["lease_until"] = now + timedelta(seconds=int(lease_seconds))
                return []

            if norm == "UPDATE hx_messages SET attempts=attempts+1 WHERE message_key=%s":
                t["hx_messages"][args[0]]["attempts"] += 1
                return []

            if norm.startswith("SELECT raw_json FROM hx_messages WHERE scope_key=%s AND status IN ('processed','needs_review')"):
                scope, occ, seq, rec, mkey = args
                hist = [
                    m for m in t["hx_messages"].values()
                    if m["scope_key"] == scope
                    and m["status"] in ("processed", "needs_review")
                    and m["privacy_filtered"] == 0
                    and m["parsed_json"] is not None
                    and (m["occurred_at"], m["source_sequence"], m["received_at"], m["message_key"]) < (occ, seq, rec, mkey)
                ]
                hist.sort(
                    key=lambda m: (m["occurred_at"], m["source_sequence"], m["received_at"], m["message_key"]),
                    reverse=True,
                )
                return [{"raw_json": m["raw_json"]} for m in hist[:16]]

            # 5. commit_result / release / fail
            if norm.startswith("SELECT state_json, version, lease_id, (lease_until>UTC_TIMESTAMP(6)) AS lease_active FROM hx_conversations"):
                conv = t["hx_conversations"].get(args[0])
                if not conv:
                    return []
                active = 1 if (conv["lease_until"] is not None and conv["lease_until"] > now) else 0
                return [{
                    "state_json": conv["state_json"],
                    "version": conv["version"],
                    "lease_id": conv["lease_id"],
                    "lease_active": active,
                }]

            if norm.startswith("SELECT state_json, lease_id, (lease_until>UTC_TIMESTAMP(6)) AS lease_active FROM hx_conversations"):
                conv = t["hx_conversations"].get(args[0])
                if not conv:
                    return []
                active = 1 if (conv["lease_until"] is not None and conv["lease_until"] > now) else 0
                return [{
                    "state_json": conv["state_json"],
                    "lease_id": conv["lease_id"],
                    "lease_active": active,
                }]

            if norm == "UPDATE hx_conversations SET lease_until=NULL WHERE scope_key=%s AND lease_id IS NULL":
                conv = t["hx_conversations"].get(args[0])
                if conv and conv["lease_id"] is None:
                    conv["lease_until"] = None
                return []

            if norm == "UPDATE hx_conversations SET lease_id=NULL,lease_until=NULL WHERE scope_key=%s AND lease_id=%s":
                scope, expected_lease = args
                conv = t["hx_conversations"].get(scope)
                if conv and expected_lease is not None and conv["lease_id"] == expected_lease:
                    conv["lease_id"] = None
                    conv["lease_until"] = None
                return []

            if norm == "SELECT status FROM hx_messages WHERE message_key=%s AND scope_key=%s FOR UPDATE":
                key, scope = args
                row = t["hx_messages"].get(key)
                if not row or row["scope_key"] != scope:
                    return []
                return [{"status": row["status"]}]

            if norm.startswith("UPDATE hx_conversations SET version=%s,state_json=%s,lease_id=NULL,lease_until=NULL"):
                ver, state_json, scope = args
                conv = t["hx_conversations"][scope]
                conv["version"] = ver
                conv["state_json"] = state_json
                conv["lease_id"] = None
                conv["lease_until"] = None
                conv["updated_at"] = now
                return []

            if norm.startswith("UPDATE hx_messages SET status=%s,parsed_json=%s,privacy_filtered=%s,error=NULL WHERE message_key=%s"):
                status, parsed_json, p_filt, key = args
                row = t["hx_messages"][key]
                row["status"] = status
                row["parsed_json"] = parsed_json
                row["privacy_filtered"] = int(bool(p_filt))
                row["error"] = None
                return []

            if norm.startswith("INSERT INTO hx_revisions"):
                scope, iq_key, iq_id, ver, mkey, mid, rev_json = args
                pk = (scope, iq_key, ver)
                if pk in t["hx_revisions"]:
                    raise PyMySQLIntegrityError(1062, "Duplicate revision")
                t["hx_revisions"][pk] = {
                    "scope_key": scope,
                    "inquiry_key": iq_key,
                    "inquiry_id": iq_id,
                    "version": ver,
                    "message_key": mkey,
                    "message_id": mid,
                    "revision_json": rev_json,
                }
                return []

            if norm.startswith("INSERT INTO hx_runs"):
                rkey, rid, scope, mkey, mid, elapsed, res_json = args
                if rkey in t["hx_runs"] or any(r["message_key"] == mkey for r in t["hx_runs"].values()):
                    raise PyMySQLIntegrityError(1062, "Duplicate run")
                t["hx_runs"][rkey] = {
                    "run_key": rkey,
                    "run_id": rid,
                    "scope_key": scope,
                    "message_key": mkey,
                    "message_id": mid,
                    "finished_at": now,
                    "elapsed_seconds": elapsed,
                    "result_json": res_json,
                }
                return []

            if norm.startswith("UPDATE hx_conversations SET lease_id=NULL,lease_until=NULL WHERE scope_key=%s AND (lease_id=%s OR lease_id IS NULL)"):
                scope, lease_id = args
                conv = t["hx_conversations"].get(scope)
                if conv and conv["lease_id"] in (lease_id, None):
                    conv["lease_id"] = None
                    conv["lease_until"] = None
                return []

            if norm == "UPDATE hx_conversations SET lease_id=NULL,lease_until=NULL WHERE scope_key=%s AND lease_id IN (%s,%s)":
                scope, lease_a, lease_b = args
                conv = t["hx_conversations"].get(scope)
                if conv and conv["lease_id"] is not None and conv["lease_id"] in (lease_a, lease_b):
                    conv["lease_id"] = None
                    conv["lease_until"] = None
                return []

            if norm == "UPDATE hx_conversations SET lease_id=NULL,lease_until=TIMESTAMPADD(SECOND,%s,UTC_TIMESTAMP(6)) WHERE scope_key=%s AND lease_id IN (%s,%s)":
                backoff_s, scope, lease_a, lease_b = args
                conv = t["hx_conversations"].get(scope)
                if conv and conv["lease_id"] is not None and conv["lease_id"] in (lease_a, lease_b):
                    conv["lease_id"] = None
                    conv["lease_until"] = now + timedelta(seconds=int(backoff_s))
                return []

            if norm == "UPDATE hx_conversations SET lease_id=NULL,lease_until=NULL,state_json=%s WHERE scope_key=%s":
                state_json, scope = args
                conv = t["hx_conversations"][scope]
                conv["lease_id"] = None
                conv["lease_until"] = None
                conv["state_json"] = state_json
                return []

            if norm.startswith("UPDATE hx_messages SET status=%s,error=%s WHERE scope_key=%s AND message_key=%s AND status='pending'"):
                next_st, err_txt, scope, key = args
                row = t["hx_messages"].get(key)
                if row and row["scope_key"] == scope and row["status"] == "pending":
                    row["status"] = next_st
                    row["error"] = err_txt
                return []

            # 6. hx_result_outbox 入队、保序认领、锁冲突释放与完成
            if norm.startswith("INSERT INTO hx_result_outbox"):
                delivery_id, mid, payload_json = args
                if delivery_id in t["hx_result_outbox"]:
                    raise PyMySQLIntegrityError(1062, "Duplicate delivery_id")
                t["hx_result_outbox"][delivery_id] = {
                    "delivery_id": delivery_id,
                    "message_id": mid,
                    "payload_json": payload_json,
                    "status": "pending",
                    "attempts": 0,
                    "available_at": now,
                    "lease_id": None,
                    "last_error": None,
                    "ack_json": None,
                    "created_at": now,
                    "delivered_at": None,
                }
                return []

            if norm.startswith("SELECT o.delivery_id,o.payload_json,o.attempts,m.scope_key FROM hx_result_outbox o"):
                excluded_scopes = set(args)
                due = []
                for ob in t["hx_result_outbox"].values():
                    if ob["status"] != "pending" or ob["available_at"] > now:
                        continue
                    mkey = hashlib.sha256(ob["message_id"].encode("utf-8")).digest()
                    m = t["hx_messages"].get(mkey)
                    skey = m["scope_key"] if m else None
                    if skey and skey in excluded_scopes:
                        continue
                    if m is not None:
                        earlier = False
                        for ob2 in t["hx_result_outbox"].values():
                            if ob2["status"] != "pending":
                                continue
                            m2 = t["hx_messages"].get(hashlib.sha256(ob2["message_id"].encode("utf-8")).digest())
                            if m2 and m2["scope_key"] == skey and (
                                (m2["occurred_at"], m2["source_sequence"], m2["received_at"], m2["message_key"])
                                < (m["occurred_at"], m["source_sequence"], m["received_at"], m["message_key"])
                            ):
                                earlier = True
                                break
                        if earlier:
                            continue
                    due.append((ob, skey))
                if not due:
                    return []
                due.sort(key=lambda item: (item[0]["available_at"], item[0]["delivery_id"]))
                chosen, skey = due[0]
                return [{
                    "delivery_id": chosen["delivery_id"],
                    "payload_json": chosen["payload_json"],
                    "attempts": chosen["attempts"],
                    "scope_key": skey,
                }]

            if norm.startswith("UPDATE hx_result_outbox SET lease_id=%s,attempts=attempts+1"):
                lease_id, lease_seconds, delivery_id = args
                ob = t["hx_result_outbox"][delivery_id]
                ob["lease_id"] = lease_id
                ob["attempts"] += 1
                ob["available_at"] = now + timedelta(seconds=int(lease_seconds))
                return []

            if norm.startswith("UPDATE hx_result_outbox SET lease_id=NULL,attempts=IF(attempts>0,attempts-1,0)"):
                delivery_id, lease_id = args
                ob = t["hx_result_outbox"].get(delivery_id)
                if ob and ob["lease_id"] == lease_id and ob["status"] == "pending":
                    ob["lease_id"] = None
                    ob["attempts"] = max(0, ob["attempts"] - 1)
                    ob["available_at"] = now + timedelta(seconds=1)
                return []

            if norm.startswith("UPDATE hx_result_outbox SET status='delivered'"):
                ack, delivery_id, lease_id = args
                ob = t["hx_result_outbox"].get(delivery_id)
                if ob and ob["lease_id"] == lease_id:
                    ob["status"] = "delivered"
                    ob["lease_id"] = None
                    ob["last_error"] = None
                    ob["delivered_at"] = now
                    ob["ack_json"] = ack
                return []

            if norm.startswith("UPDATE hx_result_outbox SET status='dead_letter'"):
                err_txt, delivery_id, lease_id = args
                ob = t["hx_result_outbox"].get(delivery_id)
                if ob and ob["lease_id"] == lease_id:
                    ob["status"] = "dead_letter"
                    ob["lease_id"] = None
                    ob["last_error"] = err_txt
                return []

            if norm.startswith("UPDATE hx_result_outbox SET lease_id=NULL,last_error=%s"):
                err_txt, delay, delivery_id, lease_id = args
                ob = t["hx_result_outbox"].get(delivery_id)
                if ob and ob["lease_id"] == lease_id:
                    ob["lease_id"] = None
                    ob["last_error"] = err_txt
                    ob["available_at"] = now + timedelta(seconds=int(delay))
                return []

            raise AssertionError(f"Unhandled SQL in TransactionalMemoryMySQLDB: {norm}")


# ---------------------------------------------------------------------------
# 3. 真实 HTTP Mock Dify 服务 & 真实 HTTP Mock Downstream 服务
# ---------------------------------------------------------------------------


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _start_mock_dify_server(
    expected_api_key: str = "dify-secret-key",
    workflow_name: str = "huaxia-intranet-context",
    barrier: threading.Barrier | None = None,
    barrier_sessions: int = 0,
    per_call_delay: float = 0.01,
):
    state = {
        "lock": threading.Lock(),
        "info_calls": 0,
        "uploads": {},
        "runs": [],
        "active_global": 0,
        "peak_global": 0,
        "active_by_conv": {},
        "max_by_conv": {},
        "intra_session_violations": 0,
        "order_by_conv": {},
        "versions_by_conv": {},
        "history_lens_by_conv": {},
        "barrier_entered": set(),
    }

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send(self, code: int, body: dict):
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _authed(self) -> bool:
            return self.headers.get("Authorization") == f"Bearer {expected_api_key}"

        def do_GET(self):
            if not self._authed():
                return self._send(401, {"error": "unauthorized"})
            if self.path == "/v1/info":
                with state["lock"]:
                    state["info_calls"] += 1
                return self._send(200, {"name": workflow_name, "mode": "workflow"})
            return self._send(404, {"error": "not_found"})

        def do_POST(self):
            if not self._authed():
                return self._send(401, {"error": "unauthorized"})
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)

            if self.path == "/v1/files/upload":
                ctype = self.headers.get("Content-Type", "")
                m = re.search(r"boundary=([^\s;]+)", ctype)
                if not m:
                    return self._send(400, {"error": "missing_boundary"})
                boundary = ("--" + m.group(1)).encode("ascii")
                file_bytes = None
                for part in raw.split(boundary):
                    if b'name="file"' in part and b"\r\n\r\n" in part:
                        payload = part.split(b"\r\n\r\n", 1)[1]
                        if payload.endswith(b"\r\n"):
                            payload = payload[:-2]
                        file_bytes = payload
                        break
                if not file_bytes:
                    return self._send(400, {"error": "missing_file_bytes"})
                fid = "file-" + uuid4().hex[:12]
                with state["lock"]:
                    state["uploads"][fid] = {
                        "bytes": file_bytes,
                        "sha256": hashlib.sha256(file_bytes).hexdigest(),
                        "size": len(file_bytes),
                    }
                return self._send(201, {"id": fid})

            if self.path == "/v1/workflows/run":
                payload = json.loads(raw.decode("utf-8"))
                inputs = payload["inputs"]
                message = json.loads(inputs["message_json"])
                conv_state = json.loads(inputs["state_json"])
                history = json.loads(inputs["history_json"])
                images = inputs.get("images") or []
                conv_id = message["conversation_id"]
                mid = message["message_id"]

                wait_barrier = False
                with state["lock"]:
                    state["active_global"] += 1
                    state["peak_global"] = max(state["peak_global"], state["active_global"])
                    cur_in_conv = state["active_by_conv"].get(conv_id, 0) + 1
                    state["active_by_conv"][conv_id] = cur_in_conv
                    state["max_by_conv"][conv_id] = max(state["max_by_conv"].get(conv_id, 0), cur_in_conv)
                    if cur_in_conv > 1:
                        state["intra_session_violations"] += 1
                    state["order_by_conv"].setdefault(conv_id, []).append(mid)
                    state["versions_by_conv"].setdefault(conv_id, []).append(conv_state["version"])
                    state["history_lens_by_conv"].setdefault(conv_id, []).append(len(history))
                    state["runs"].append({
                        "message": message,
                        "state_in": copy.deepcopy(conv_state),
                        "history": history,
                        "images": images,
                    })
                    if (
                        barrier is not None
                        and conv_id not in state["barrier_entered"]
                        and len(state["barrier_entered"]) < barrier_sessions
                    ):
                        state["barrier_entered"].add(conv_id)
                        wait_barrier = True

                decremented = False
                try:
                    if wait_barrier and barrier is not None:
                        barrier.wait(timeout=4.0)
                    elif per_call_delay > 0:
                        time.sleep(per_call_delay)

                    next_state = copy.deepcopy(conv_state)
                    next_state["version"] = conv_state["version"] + 1
                    next_state["last_message_id"] = mid
                    seen = list(next_state.get("seen_message_ids") or [])
                    seen.append(mid)
                    next_state["seen_message_ids"] = seen

                    result_obj = {
                        "message_id": mid,
                        "conversation_id": conv_id,
                        "processing_status": "ok",
                        "privacy_filtered": False,
                        "changes": [],
                    }
                    run_id = "wfrun-" + uuid4().hex[:16]
                    with state["lock"]:
                        state["active_by_conv"][conv_id] -= 1
                        state["active_global"] -= 1
                        decremented = True
                    return self._send(200, {
                        "workflow_run_id": run_id,
                        "data": {
                            "id": run_id,
                            "workflow_id": "wf-huaxia-v1",
                            "status": "succeeded",
                            "elapsed_time": 0.01,
                            "outputs": {
                                "result_json": json.dumps(result_obj, ensure_ascii=False),
                                "state_json": json.dumps(next_state, ensure_ascii=False),
                            },
                        },
                    })
                finally:
                    if not decremented:
                        with state["lock"]:
                            state["active_by_conv"][conv_id] -= 1
                            state["active_global"] -= 1

            return self._send(404, {"error": "not_found"})

    srv = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, state


def _start_mock_downstream_server(expected_api_key: str = "downstream-secret-key"):
    state = {
        "lock": threading.Lock(),
        "received": [],
        "by_conv": {},
        "active_by_conv": {},
        "max_by_conv": {},
        "idempotency_keys": [],
    }

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send(self, code: int, body: dict):
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            if self.headers.get("Authorization") != f"Bearer {expected_api_key}":
                return self._send(401, {"error": "unauthorized"})
            if self.headers.get_content_type() != "application/json":
                return self._send(415, {"error": "json_required"})
            idem = self.headers.get("Idempotency-Key")
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if payload.get("protocol") != "huaxia.results.v1" or idem != payload.get("delivery_id"):
                return self._send(422, {"error": "contract_mismatch"})
            conv_id = payload["result"].get("conversation_id", "?")
            with state["lock"]:
                cur = state["active_by_conv"].get(conv_id, 0) + 1
                state["active_by_conv"][conv_id] = cur
                state["max_by_conv"][conv_id] = max(state["max_by_conv"].get(conv_id, 0), cur)
            decremented = False
            try:
                time.sleep(0.004)
                with state["lock"]:
                    state["received"].append(payload)
                    state["idempotency_keys"].append(idem)
                    state["by_conv"].setdefault(conv_id, []).append(payload["message_id"])
                    state["active_by_conv"][conv_id] -= 1
                    decremented = True
                return self._send(200, {"delivery_id": payload["delivery_id"], "accepted": True})
            finally:
                if not decremented:
                    with state["lock"]:
                        state["active_by_conv"][conv_id] -= 1

    srv = _ThreadedHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, state


def _start_receiver_server(
    mem_db: TransactionalMemoryMySQLDB,
    sources_map: dict[str, str],
    *,
    on_batch_accepted=None,
    redis_client=None,
):
    env_patch = {
        "QIDIAN_SOURCE_KEYS_JSON": json.dumps(sources_map),
        "QIDIAN_LISTEN_HOST": "127.0.0.1",
        "QIDIAN_LISTEN_PORT": "1",  # make_server 前临时占位，随后绑定端口 0
    }
    with patch.dict(os.environ, env_patch, clear=False):
        os.environ.pop("QIDIAN_TLS_CERT", None)
        os.environ.pop("QIDIAN_TLS_KEY", None)
        cfg = feed.ReceiverConfig()
    cfg.port = 0
    server = feed.make_server(cfg, lambda: MySQLStore(mem_db.connect()))
    server.on_batch_accepted = on_batch_accepted
    server.redis = redis_client
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _raw_http_post(
    host: str,
    port: int,
    path: str,
    body_bytes: bytes,
    headers: list[tuple[str, str]],
) -> tuple[int, http.client.HTTPMessage, bytes]:
    conn = http.client.HTTPConnection(host, port, timeout=10)
    try:
        conn.putrequest("POST", path)
        for k, v in headers:
            conn.putheader(k, v)
        conn.endheaders()
        if body_bytes:
            conn.send(body_bytes)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, resp.headers, data
    finally:
        conn.close()


# ===========================================================================
# 测试维度 1：真实 HTTP 全链路闭环测试
# ===========================================================================


class EndToEndClosedLoopTests(unittest.TestCase):
    def test_01_full_chain_sqlite_tlv_to_sender_post_receiver_dify_and_downstream(self):
        """SQLite TLV 原始库（含回复引用 + 原图）-> windows_reader 采集打包 -> 真实 HTTP POST -> Receiver 落库 -> Dify 解析 -> 下游投递闭环。"""
        mem_db = TransactionalMemoryMySQLDB()
        coordinator = service.ScopeCoordinator()
        receiver_srv = _start_receiver_server(
            mem_db,
            {"seat-01": "token-seat-01-secret"},
            on_batch_accepted=coordinator.parse_wakeup.notify_all,
        )
        dify_srv, dify_state = _start_mock_dify_server(
            expected_api_key="dify-live-key",
            workflow_name="huaxia-qidian-context-v1",
        )
        down_srv, down_state = _start_mock_downstream_server(expected_api_key="downstream-live-key")
        self.addCleanup(receiver_srv.shutdown)
        self.addCleanup(receiver_srv.server_close)
        self.addCleanup(dify_srv.shutdown)
        self.addCleanup(dify_srv.server_close)
        self.addCleanup(down_srv.shutdown)
        self.addCleanup(down_srv.server_close)

        rec_host, rec_port = receiver_srv.server_address
        dify_host, dify_port = dify_srv.server_address
        down_host, down_port = down_srv.server_address

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            account_dir = tmp_path / "data" / "10001"
            (account_dir / "Image").mkdir(parents=True)
            db_path = account_dir / "Msg3.0.db"
            state_dir = tmp_path / "collector_state"

            # 写入真实 1x1 PNG 原图文件
            img_file = account_dir / "Image" / "quote_snap.png"
            img_file.write_bytes(VALID_1X1_PNG)
            img_md5 = hashlib.md5(VALID_1X1_PNG, usedforsecurity=False).digest()

            now_ts = int(time.time()) - 60
            with sqlite3.connect(db_path) as sdb:
                for tbl in ("buddy_20002", "group_30003"):
                    sdb.execute(
                        f'CREATE TABLE "{tbl}" (Time INTEGER,Rand INTEGER,SenderUin INTEGER,MsgContent BLOB,Info BLOB)'
                    )
                # 消息 1：对手方发来询价（带受信 TD dwMsgSeq=777）
                sdb.execute(
                    'INSERT INTO "buddy_20002" VALUES (?,?,20002,?,?)',
                    (now_ts, 11, _msg_blob("出7天 5000万 1.85% 押利率", _td_dw_msg_seq(777)), b"private-contact-blob"),
                )
                # 消息 2：本方交易员引用回复消息 1（Protobuf Elem.45 SourceMsg 指向 seq=777, sender=20002, time=now_ts）
                sdb.execute(
                    'INSERT INTO "buddy_20002" VALUES (?,?,10001,?,?)',
                    (
                        now_ts + 5,
                        12,
                        _msg_blob("这笔利率改1.83%可以吗", _reply_tlv(777, 20002, now_ts, "出7天 5000万 1.85%")),
                        b"",
                    ),
                )
                # 消息 3：群聊中带原图的报价消息
                sdb.execute(
                    'INSERT INTO "group_30003" VALUES (?,?,20088,?,?)',
                    (
                        now_ts + 10,
                        13,
                        _msg_blob("看图现券报价", _image_tlv("UserDataImage:quote_snap.png", img_md5)),
                        b"",
                    ),
                )

            env = {
                "QIDIAN_SOURCE_ID": "seat-01",
                "QIDIAN_API_KEY": "token-seat-01-secret",
                "RECEIVER_URL": f"http://{rec_host}:{rec_port}/v1/qidian/batches",
                "QIDIAN_ACCOUNT_ID": "10001",
                "QIDIAN_SOURCE_MODE": "snapshot",
                "QIDIAN_DB": str(db_path),
                "QIDIAN_STATE_DIR": str(state_dir),
                "DIFY_BASE_URL": f"http://{dify_host}:{dify_port}/v1",
                "DIFY_API_KEY": "dify-live-key",
                "DIFY_WORKFLOW_NAME": "huaxia-qidian-context-v1",
                "DOWNSTREAM_URL": f"http://{down_host}:{down_port}/sink",
                "DOWNSTREAM_API_KEY": "downstream-live-key",
                "HTTP_TIMEOUT_SECONDS": "10",
            }
            with patch.dict(os.environ, env, clear=False):
                cfg = reader_sender.config()
                spool = reader_sender.Spool(cfg)
                self.addCleanup(spool.db.close)
                http_sender = reader_sender.Sender(cfg)

                fake_inspect = lambda **kw: (
                    {
                        "client_running": True,
                        "logged_in": True,
                        "online": True,
                        "account_id": "10001",
                        "capture_status": "configured_snapshot",
                        "data_path": str(db_path),
                    },
                    db_path,
                )

                # 若沙箱未安装 Pillow，在测试内注入最小 PNG Image 验证桩，使采集端能完整产出 available 原图字节流
                pil_patch = None
                try:
                    import PIL  # noqa: F401
                except ImportError:
                    pil_mod = types.ModuleType("PIL")
                    pil_img_mod = types.ModuleType("PIL.Image")

                    class _StubUnidentifiedError(Exception):
                        pass

                    class _StubDecompBombError(Exception):
                        pass

                    class _StubOpenedImage:
                        def __init__(self, stream):
                            raw = stream.read()
                            if not raw.startswith(b"\x89PNG\r\n\x1a\n") or b"IEND" not in raw:
                                raise _StubUnidentifiedError("bad_png")
                            self.format = "PNG"
                            self.width = 1
                            self.height = 1

                        def __enter__(self):
                            return self

                        def __exit__(self, *args):
                            return False

                        def verify(self):
                            return None

                    pil_img_mod.open = _StubOpenedImage
                    pil_img_mod.DecompressionBombError = _StubDecompBombError
                    pil_mod.Image = pil_img_mod
                    pil_mod.UnidentifiedImageError = _StubUnidentifiedError
                    pil_patch = patch.dict(sys.modules, {"PIL": pil_mod, "PIL.Image": pil_img_mod})
                    pil_patch.start()
                    self.addCleanup(pil_patch.stop)

                public_status, _local, rows = reader_sender.collect(cfg, spool, fake_inspect, reader_source.load_batch)
                self.assertEqual(len(rows), 3)
                # 核验回复引用在采集端已精确解析至消息 1 的 message_id，且引用摘要未污染正文
                m1_wire, m2_wire, m3_wire = rows[0][2], rows[1][2], rows[2][2]
                self.assertEqual(m2_wire["reply_to_message_id"], m1_wire["message_id"])
                self.assertEqual(m2_wire["reply_reference"]["status"], "resolved")
                self.assertEqual(m2_wire["raw_text"], "这笔利率改1.83%可以吗")
                self.assertEqual(m3_wire["content_type"], "mixed")
                self.assertEqual(m3_wire["original_images"][0]["status"], "available")
                self.assertEqual(m3_wire["original_images"][0]["sha256"], hashlib.sha256(VALID_1X1_PNG).hexdigest())

                # 入队时尚未收到服务端 ACK，游标绝不提前推进
                spool.queue(public_status, rows)
                self.assertEqual(spool.marks("10001"), ({}, {}))

                # 拦截并核验 Sender 实际发出的 HTTP 请求头与响应头 X-Huaxia-Batch-ID
                captured_wire = {}
                orig_open = http_sender.http.open

                def _spy_open(req, timeout=45):
                    captured_wire["method"] = req.get_method()
                    captured_wire["url"] = req.full_url
                    captured_wire["headers"] = dict(req.header_items())
                    captured_wire["body"] = json.loads(req.data.decode("utf-8"))
                    resp = orig_open(req, timeout=timeout)
                    captured_wire["resp_status"] = resp.status
                    captured_wire["resp_batch_header"] = resp.headers.get_all("X-Huaxia-Batch-ID")
                    return resp

                http_sender.http.open = _spy_open
                sent_batches = spool.flush(http_sender)
                self.assertEqual(sent_batches, 1)

                # 1. 验证 HTTP Wire Header / Body / X-Huaxia-Batch-ID 100% 契约吻合
                self.assertEqual(captured_wire["method"], "POST")
                self.assertEqual(captured_wire["headers"]["Authorization"], "Bearer token-seat-01-secret")
                self.assertEqual(captured_wire["headers"]["Content-type"], "application/json")
                wire_batch_id = captured_wire["body"]["batch_id"]
                self.assertRegex(wire_batch_id, r"^[a-f0-9]{32}$")
                self.assertEqual(captured_wire["body"]["protocol"], "huaxia.qidian.v1")
                self.assertEqual(captured_wire["body"]["source_id"], "seat-01")
                self.assertEqual(captured_wire["resp_status"], 200)
                self.assertEqual(captured_wire["resp_batch_header"], [wire_batch_id])

                # 2. ACK 校验通过后，本地游标精确推进且待发队列清空
                marks, anchors = spool.marks("10001")
                self.assertEqual(marks, {"buddy_20002": 2, "group_30003": 1})
                self.assertEqual(anchors, {"buddy_20002": m2_wire["message_id"], "group_30003": m3_wire["message_id"]})
                self.assertFalse(spool.has_pending_data())

                # 3. 验证 Receiver 落库完整性（含回复引用保留与敏感 Info 零泄露）
                self.assertEqual(len(mem_db.tables["hx_received_batches"]), 1)
                self.assertEqual(len(mem_db.tables["hx_messages"]), 3)
                stored_m2 = json.loads(
                    mem_db.tables["hx_messages"][hashlib.sha256(m2_wire["message_id"].encode()).digest()]["raw_json"]
                )
                self.assertEqual(stored_m2["reply_to_message_id"], m1_wire["message_id"])
                self.assertEqual(stored_m2["reply_reference"]["message_id"], m1_wire["message_id"])
                self.assertNotIn("private-contact-blob", json.dumps(stored_m2))

                # 4. 启动多线程 ScopeCoordinator 消费（Parse -> Mock Dify；Deliver -> Mock Downstream）
                stopping = threading.Event()
                store_factory = lambda: MySQLStore(mem_db.connect())
                parsed_ok = service.run_lane_parallel(
                    "parse",
                    2,
                    store_factory,
                    lambda: service.BankClient(feed.make_opener()),
                    None,
                    lambda: service.Downstream(feed.make_opener()),
                    20,
                    stopping,
                    coordinator,
                )
                self.assertTrue(parsed_ok)
                self.assertEqual(len(dify_state["runs"]), 3)
                # 验证原图以原始字节上传至 Dify /v1/files/upload 且 SHA-256 完全一致
                self.assertEqual(len(dify_state["uploads"]), 1)
                uploaded_img = next(iter(dify_state["uploads"].values()))
                self.assertEqual(uploaded_img["bytes"], VALID_1X1_PNG)
                self.assertEqual(uploaded_img["sha256"], hashlib.sha256(VALID_1X1_PNG).hexdigest())
                # 验证回复引用完整透传给 Dify 工作流，且 source_evidence 已剥离
                dify_m2 = next(r["message"] for r in dify_state["runs"] if r["message"]["message_id"] == m2_wire["message_id"])
                self.assertEqual(dify_m2["reply_to_message_id"], m1_wire["message_id"])
                self.assertIn("reply_reference", dify_m2)
                self.assertNotIn("source_evidence", dify_m2)

                delivered_ok = service.run_lane_parallel(
                    "deliver",
                    2,
                    store_factory,
                    lambda: service.BankClient(feed.make_opener()),
                    None,
                    lambda: service.Downstream(feed.make_opener()),
                    20,
                    stopping,
                    coordinator,
                )
                self.assertTrue(delivered_ok)
                self.assertEqual(len(down_state["received"]), 3)
                self.assertEqual(len(set(down_state["idempotency_keys"])), 3)
                self.assertTrue(
                    all(ob["status"] == "delivered" for ob in mem_db.tables["hx_result_outbox"].values())
                )

    def test_02_empty_heartbeat_deduplication_and_status_monotonicity(self):
        """空消息心跳：采集端只保留最新未确认心跳；接收端状态按 observed_at 单调递增且不误唤醒解析线程。"""
        mem_db = TransactionalMemoryMySQLDB()
        woken = []
        srv = _start_receiver_server(mem_db, {"seat-hb": "hb-secret-key"}, on_batch_accepted=lambda: woken.append(1))
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        host, port = srv.server_address

        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "QIDIAN_SOURCE_ID": "seat-hb",
                "QIDIAN_API_KEY": "hb-secret-key",
                "RECEIVER_URL": f"http://{host}:{port}/v1/qidian/batches",
                "QIDIAN_STATE_DIR": tmp,
            }
            with patch.dict(os.environ, env, clear=False):
                cfg = reader_sender.config()
                spool = reader_sender.Spool(cfg)
                self.addCleanup(spool.db.close)
                http_sender = reader_sender.Sender(cfg)

                # 连续入队 2 个心跳，未发送前本地只保留最新 1 条心跳
                spool.queue(_valid_status("10001", "2026-12-08T02:00:00Z"), [])
                spool.queue(_valid_status("10001", "2026-12-08T02:05:00Z"), [])
                hb_cnt, = spool.db.execute("SELECT COUNT(*) FROM outbound").fetchone()
                self.assertEqual(hb_cnt, 1)
                self.assertEqual(spool.flush(http_sender), 1)
                self.assertEqual(woken, [])

                # 模拟乱序迟到的旧时间戳心跳：不得覆盖已落库的较新 status_json
                stale_status = _valid_status("10001", "2026-12-08T01:00:00Z")
                stale_status["capture_status"] = "client_not_running"
                spool.queue(stale_status, [])
                self.assertEqual(spool.flush(http_sender), 1)
                stored_status = next(iter(mem_db.tables["hx_receiver_status"].values()))
                self.assertEqual(json.loads(stored_status["status_json"])["capture_status"], "ready")


# ===========================================================================
# 测试维度 2：鉴权、防伪造与网络安全边界
# ===========================================================================


class SecurityAndTransportBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mem_db = TransactionalMemoryMySQLDB()
        cls.srv = _start_receiver_server(
            cls.mem_db,
            {
                "seat-alpha": "alpha-secret-token-01",
                "seat-beta": "beta-secret-token-02",
            },
        )
        cls.host, cls.port = cls.srv.server_address

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def _valid_batch_bytes(self, source_id: str = "seat-alpha") -> bytes:
        return json.dumps({
            "protocol": "huaxia.qidian.v1",
            "source_id": source_id,
            "batch_id": uuid4().hex,
            "status": _valid_status(),
            "messages": [],
        }).encode("utf-8")

    def test_01_auth_missing_wrong_duplicate_and_non_ascii_tokens_rejected(self):
        body = self._valid_batch_bytes("seat-alpha")
        base_headers = [("Content-Type", "application/json"), ("Content-Length", str(len(body)))]

        # 1. 无 Authorization
        code, _, raw = _raw_http_post(self.host, self.port, "/v1/qidian/batches", body, base_headers)
        self.assertEqual((code, json.loads(raw)["error"]), (401, "AUTH_REQUIRED"))

        # 2. 错误 Token / 非 Bearer
        for bad_auth in ("Bearer wrong-token", "Basic YWxwaGE=", "alpha-secret-token-01"):
            code, _, raw = _raw_http_post(
                self.host, self.port, "/v1/qidian/batches", body, base_headers + [("Authorization", bad_auth)]
            )
            self.assertEqual((code, json.loads(raw)["error"]), (401, "AUTH_REQUIRED"))

        # 3. 重复 Authorization 头（防网关头走私绕过）
        code, _, raw = _raw_http_post(
            self.host,
            self.port,
            "/v1/qidian/batches",
            body,
            base_headers + [
                ("Authorization", "Bearer alpha-secret-token-01"),
                ("Authorization", "Bearer alpha-secret-token-01"),
            ],
        )
        self.assertEqual((code, json.loads(raw)["error"]), (401, "AUTH_REQUIRED"))

        # 4. 非 ASCII Token（请求侧 401 拒绝 + 配置侧硬拦截）
        non_ascii_hdr = "Bearer 密钥\xff".encode("utf-8").decode("iso-8859-1")
        code, _, raw = _raw_http_post(
            self.host, self.port, "/v1/qidian/batches", body, base_headers + [("Authorization", non_ascii_hdr)]
        )
        self.assertEqual((code, json.loads(raw)["error"]), (401, "AUTH_REQUIRED"))

        for bad_token in ("", "token with space", "中文密钥", "tok\nnewline", "tok\x7f"):
            self.assertFalse(reader_sender.valid_ascii_token(bad_token))
            with self.assertRaises(feed.ContractError):
                feed.api_token("QIDIAN_API_KEY", bad_token)

    def test_02_cross_seat_source_spoofing_and_gateway_header_mismatch_rejected(self):
        # 1. 持有 seat-alpha 的合法 Bearer Token，却伪造报文 source_id="seat-beta" -> 422 QIDIAN_SOURCE_MISMATCH
        spoof_body = self._valid_batch_bytes("seat-beta")
        code, _, raw = _raw_http_post(
            self.host,
            self.port,
            "/v1/qidian/batches",
            spoof_body,
            [
                ("Content-Type", "application/json"),
                ("Content-Length", str(len(spoof_body))),
                ("Authorization", "Bearer alpha-secret-token-01"),
            ],
        )
        self.assertEqual((code, json.loads(raw)["error"]), (422, "QIDIAN_SOURCE_MISMATCH"))

        # 2. X-Huaxia-Verified-Source 网关证书身份与 Bearer Token 绑定的席位不一致 -> 401 AUTH_REQUIRED
        legit_body = self._valid_batch_bytes("seat-alpha")
        code, _, raw = _raw_http_post(
            self.host,
            self.port,
            "/v1/qidian/batches",
            legit_body,
            [
                ("Content-Type", "application/json"),
                ("Content-Length", str(len(legit_body))),
                ("Authorization", "Bearer alpha-secret-token-01"),
                ("X-Huaxia-Verified-Source", "seat-beta"),
            ],
        )
        self.assertEqual((code, json.loads(raw)["error"]), (401, "AUTH_REQUIRED"))

        # 3. 多个 X-Huaxia-Verified-Source 头 -> 401 AUTH_REQUIRED
        code, _, raw = _raw_http_post(
            self.host,
            self.port,
            "/v1/qidian/batches",
            legit_body,
            [
                ("Content-Type", "application/json"),
                ("Content-Length", str(len(legit_body))),
                ("Authorization", "Bearer alpha-secret-token-01"),
                ("X-Huaxia-Verified-Source", "seat-alpha"),
                ("X-Huaxia-Verified-Source", "seat-alpha"),
            ],
        )
        self.assertEqual((code, json.loads(raw)["error"]), (401, "AUTH_REQUIRED"))

        # 4. X-Huaxia-Verified-Source、Bearer Token、body.source_id 三方一致 -> 200 OK
        code, hdrs, raw = _raw_http_post(
            self.host,
            self.port,
            "/v1/qidian/batches",
            legit_body,
            [
                ("Content-Type", "application/json"),
                ("Content-Length", str(len(legit_body))),
                ("Authorization", "Bearer alpha-secret-token-01"),
                ("X-Huaxia-Verified-Source", "seat-alpha"),
            ],
        )
        ack = json.loads(raw)
        self.assertEqual(code, 200)
        self.assertTrue(ack["accepted"])
        self.assertEqual(hdrs.get("X-Huaxia-Batch-ID"), ack["batch_id"])

    def test_03_http_routing_framing_size_limits_and_malformed_json(self):
        auth = ("Authorization", "Bearer alpha-secret-token-01")
        body = self._valid_batch_bytes("seat-alpha")

        # 1. 非精确路径 /v1/qidian/batches 一律 404
        for bad_path in ("/v1/qidian/batches/", "/v1/qidian/batches?x=1", "/v1/qidian/batch", "/healthz"):
            code, _, raw = _raw_http_post(
                self.host,
                self.port,
                bad_path,
                body,
                [auth, ("Content-Type", "application/json"), ("Content-Length", str(len(body)))],
            )
            self.assertEqual((code, json.loads(raw)["error"]), (404, "NOT_FOUND"))

        # 2. Content-Type 非 application/json -> 415
        code, _, raw = _raw_http_post(
            self.host,
            self.port,
            "/v1/qidian/batches",
            body,
            [auth, ("Content-Type", "text/plain"), ("Content-Length", str(len(body)))],
        )
        self.assertEqual((code, json.loads(raw)["error"]), (415, "JSON_REQUIRED"))

        # 3. Transfer-Encoding: chunked 或重复 Content-Length -> 400 CONTENT_LENGTH_REQUIRED
        code, _, raw = _raw_http_post(
            self.host,
            self.port,
            "/v1/qidian/batches",
            b"",
            [auth, ("Content-Type", "application/json"), ("Content-Length", "2"), ("Transfer-Encoding", "chunked")],
        )
        self.assertEqual((code, json.loads(raw)["error"]), (400, "CONTENT_LENGTH_REQUIRED"))

        # 4. 超大报文（> 64 MiB）或空长度（0）-> 413 BODY_SIZE_INVALID（不读取正文直接拒绝）
        for bad_len in ("0", str(64 * 1024 * 1024 + 1)):
            code, _, raw = _raw_http_post(
                self.host,
                self.port,
                "/v1/qidian/batches",
                b"",
                [auth, ("Content-Type", "application/json"), ("Content-Length", bad_len)],
            )
            self.assertEqual((code, json.loads(raw)["error"]), (413, "BODY_SIZE_INVALID"))

        # 5. 非法 JSON / JSON null / 非标准 NaN -> 400 INVALID_JSON
        for bad_json in (b"{broken", b"null", b'{"x":NaN}', b"\xff\xfe"):
            code, _, raw = _raw_http_post(
                self.host,
                self.port,
                "/v1/qidian/batches",
                bad_json,
                [auth, ("Content-Type", "application/json"), ("Content-Length", str(len(bad_json)))],
            )
            self.assertEqual((code, json.loads(raw)["error"]), (400, "INVALID_JSON"))

        # 6. 非对象 JSON（数组 / 字符串 / 数值 / 布尔）-> 422 QIDIAN_SOURCE_MISMATCH
        for non_obj in (b"[]", b'"str"', b"123", b"true"):
            code, _, raw = _raw_http_post(
                self.host,
                self.port,
                "/v1/qidian/batches",
                non_obj,
                [auth, ("Content-Type", "application/json"), ("Content-Length", str(len(non_obj)))],
            )
            self.assertEqual((code, json.loads(raw)["error"]), (422, "QIDIAN_SOURCE_MISMATCH"))

    def test_04_no_redirect_prevents_ssrf_and_credential_leakage(self):
        """NoRedirect 硬拒绝 301/302/307/308 重定向，严防 SSRF 与 Authorization Bearer 凭据外泄。"""
        leaked_requests = []

        class SinkHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                leaked_requests.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()

            def do_GET(self):
                leaked_requests.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()

        sink_srv = _ThreadedHTTPServer(("127.0.0.1", 0), SinkHandler)
        threading.Thread(target=sink_srv.serve_forever, daemon=True).start()
        self.addCleanup(sink_srv.shutdown)
        self.addCleanup(sink_srv.server_close)
        sink_host, sink_port = sink_srv.server_address
        target_url = f"http://{sink_host}:{sink_port}/steal"

        class RedirectHandler(http.server.BaseHTTPRequestHandler):
            code_to_send = 307

            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(self.code_to_send)
                self.send_header("Location", target_url)
                self.send_header("Content-Length", "0")
                self.end_headers()

        redir_srv = _ThreadedHTTPServer(("127.0.0.1", 0), RedirectHandler)
        threading.Thread(target=redir_srv.serve_forever, daemon=True).start()
        self.addCleanup(redir_srv.shutdown)
        self.addCleanup(redir_srv.server_close)
        r_host, r_port = redir_srv.server_address

        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "QIDIAN_SOURCE_ID": "seat-alpha",
                "QIDIAN_API_KEY": "alpha-secret-token-01",
                "RECEIVER_URL": f"http://{r_host}:{r_port}/v1/qidian/batches",
                "QIDIAN_STATE_DIR": tmp,
            }
            with patch.dict(os.environ, env, clear=False):
                cfg = reader_sender.config()
                http_sender = reader_sender.Sender(cfg)
                payload = reader_sender.encode({
                    "protocol": "huaxia.qidian.v1",
                    "source_id": "seat-alpha",
                    "batch_id": uuid4().hex,
                    "status": _valid_status(),
                    "messages": [],
                })
                for rcode in (301, 302, 307, 308):
                    RedirectHandler.code_to_send = rcode
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        http_sender.send(payload)
                    self.assertEqual(ctx.exception.code, rcode)

                # 同时核验 runtime/feed.py 的 make_opener() 同样禁止重定向
                opener = feed.make_opener()
                req = urllib.request.Request(
                    f"http://{r_host}:{r_port}/v1/workflows/run",
                    data=b"{}",
                    headers={"Authorization": "Bearer dify-secret", "Content-Type": "application/json"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    feed.fetch_json(opener, req, 5)
                self.assertEqual(ctx2.exception.code, 308)

        # 重定向目标收到 0 次请求，Bearer 密钥零泄露
        self.assertEqual(leaked_requests, [])

        # 核验明文 HTTP 仅允许回环与 RFC1918/ULA 私网网段，拒绝公网 IP
        self.assertTrue(reader_sender.intranet_address("127.0.0.1"))
        self.assertTrue(reader_sender.intranet_address("10.18.2.9"))
        self.assertTrue(reader_sender.intranet_address("172.16.5.4"))
        self.assertTrue(reader_sender.intranet_address("192.168.1.10"))
        self.assertFalse(reader_sender.intranet_address("8.8.8.8"))
        self.assertFalse(reader_sender.intranet_address("172.32.0.1"))


# ===========================================================================
# 测试维度 3：报文契约与附件完整性硬校验
# ===========================================================================


class ContractAndAttachmentValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mem_db = TransactionalMemoryMySQLDB()
        cls.srv = _start_receiver_server(cls.mem_db, {"seat-c": "contract-token-99"})
        cls.host, cls.port = cls.srv.server_address

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def _post_json(self, obj: dict) -> tuple[int, dict]:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        code, _, resp = _raw_http_post(
            self.host,
            self.port,
            "/v1/qidian/batches",
            raw,
            [
                ("Authorization", "Bearer contract-token-99"),
                ("Content-Type", "application/json"),
                ("Content-Length", str(len(raw))),
            ],
        )
        return code, json.loads(resp)

    def _base_batch(self, **overrides) -> dict:
        batch = {
            "protocol": "huaxia.qidian.v1",
            "source_id": "seat-c",
            "batch_id": uuid4().hex,
            "status": _valid_status(),
            "messages": [],
        }
        batch.update(overrides)
        return batch

    def test_01_envelope_protocol_batch_id_status_and_batch_size_matrix(self):
        # 1. protocol 不合法
        for bad_proto in ("huaxia.qidian.v2", "", None, 123):
            code, err = self._post_json(self._base_batch(protocol=bad_proto))
            self.assertEqual((code, err["error"]), (422, "QIDIAN_SOURCE_MISMATCH"))

        # 2. batch_id 非 32 位小写 hex
        for bad_bid in ("A" * 32, "a" * 31, "a" * 33, "g" * 32, "", 12345):
            code, err = self._post_json(self._base_batch(batch_id=bad_bid))
            self.assertEqual((code, err["error"]), (422, "BATCH_ID_INVALID"))

        # 3. status.observed_at 必须为 UTC (+00:00 / Z)
        for bad_obs in ("2026-12-08T09:00:00+08:00", "2026-12-08T01:00:00", "not-iso", "", None):
            st = _valid_status()
            st["observed_at"] = bad_obs
            code, err = self._post_json(self._base_batch(status=st))
            self.assertEqual((code, err["error"]), (422, "OBSERVED_AT_INVALID"))

        # 4. status.capture_status 格式与 64 字符上限
        for bad_cs in ("READY", "1ready", "bad-hyphen", "", "a" * 65, None):
            st = _valid_status()
            st["capture_status"] = bad_cs
            code, err = self._post_json(self._base_batch(status=st))
            self.assertEqual((code, err["error"]), (422, "CAPTURE_STATUS_INVALID"))

        # 核验 discovery.py 异常降级 capture_status 对超长错误码同样收敛为 probe_unavailable（绝不超过 64 字符）
        with patch.object(sys, "platform", "win32"), patch.dict(os.environ, {"QIDIAN_SOURCE_MODE": "snapshot"}):
            with patch.object(reader_discovery, "_candidates", side_effect=ValueError("A" + "_X" * 35)):
                st_out, _ = reader_discovery.inspect_client(configured_db="/tmp/x.db", configured_account="10001")
                self.assertEqual(st_out["capture_status"], "probe_unavailable")

        # 5. client_running / logged_in / online 严格 bool | None（拒绝整数 1 / 0 / 字符串）
        for field in ("client_running", "logged_in", "online"):
            for bad_val in (1, 0, "true", []):
                st = _valid_status()
                st[field] = bad_val
                code, err = self._post_json(self._base_batch(status=st))
                self.assertEqual((code, err["error"]), (422, "CLIENT_STATUS_INVALID"))
            st_missing = _valid_status()
            del st_missing[field]
            code, err = self._post_json(self._base_batch(status=st_missing))
            self.assertEqual((code, err["error"]), (422, "CLIENT_STATUS_INVALID"))

        # 6. account_id 校验
        for bad_acc in ("", "   ", 10001):
            st = _valid_status()
            st["account_id"] = bad_acc
            code, err = self._post_json(self._base_batch(status=st))
            self.assertEqual((code, err["error"]), (422, "CLIENT_ACCOUNT_INVALID"))

        # 7. messages 超过 100 条硬上限（101 条拒绝）+ 采集端 Spool.queue 同步拦截 >100 条
        too_many = [_valid_wire_message(seq=i, message_id=f"lim-{i}") for i in range(1, 102)]
        code, err = self._post_json(self._base_batch(messages=too_many))
        self.assertEqual((code, err["error"]), (422, "QIDIAN_BATCH_SIZE_INVALID"))

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(
                os.environ,
                {
                    "QIDIAN_SOURCE_ID": "seat-c",
                    "QIDIAN_API_KEY": "contract-token-99",
                    "RECEIVER_URL": f"http://{self.host}:{self.port}/v1/qidian/batches",
                    "QIDIAN_STATE_DIR": tmp,
                },
                clear=False,
            ):
                spool = reader_sender.Spool(reader_sender.config())
                self.addCleanup(spool.db.close)
                with self.assertRaisesRegex(ValueError, "QIDIAN_BATCH_SIZE_INVALID"):
                    spool.queue(_valid_status(), [("buddy_1", i, m) for i, m in enumerate(too_many, 1)])

    def test_02_message_fields_direction_length_and_strict_boolean_quality(self):
        # 1. 必填字符串字段缺失或空白
        for req_field in ("message_id", "conversation_id", "source_account_id", "sender_id", "message_time"):
            for bad in ("", "   ", None, 123):
                m = _valid_wire_message(message_id=f"bad-{req_field}-{uuid4().hex[:8]}")
                m[req_field] = bad
                code, _ = self._post_json(self._base_batch(messages=[m]))
                self.assertEqual(code, 422)

        # 2. message_direction 非法
        for bad_dir in ("inbound", "outbound", "SENT", "", None):
            m = _valid_wire_message(message_id=f"dir-{uuid4().hex[:8]}", direction=bad_dir)
            code, _ = self._post_json(self._base_batch(messages=[m]))
            self.assertEqual(code, 422)

        # 3. raw_text > 16000 拒绝，== 16000 放行
        m_too_long = _valid_wire_message(message_id="txt-16001", text="发" * 16001)
        code, _ = self._post_json(self._base_batch(messages=[m_too_long]))
        self.assertEqual(code, 422)

        m_exact = _valid_wire_message(message_id="txt-16000", text="发" * 16000)
        code, ack = self._post_json(self._base_batch(messages=[m_exact]))
        self.assertEqual((code, ack["accepted"]), (200, True))

        # 4. source_text_complete 必须严格为 bool（整数 1 / 0 / 字符串 "true" / None 必须全部 422 拒绝！）
        for non_bool in (1, 0, "true", "false", None, []):
            m = _valid_wire_message(
                message_id=f"qual-{uuid4().hex[:8]}",
                source_text_complete=non_bool,
            )
            code, err = self._post_json(self._base_batch(messages=[m]))
            self.assertEqual((code, err["error"]), (422, "SOURCE_QUALITY_NOT_BOOLEAN"))

        # 5. source_sequence 非整数（如 bool True 或超 int64）-> 422 SOURCE_SEQUENCE_INVALID
        for bad_seq in (True, False, "1", 2**63):
            m = _valid_wire_message(message_id=f"seq-{uuid4().hex[:8]}")
            m["source_sequence"] = bad_seq
            code, err = self._post_json(self._base_batch(messages=[m]))
            self.assertEqual((code, err["error"]), (422, "SOURCE_SEQUENCE_INVALID"))

        # 6. content_type 非法 -> 422 MESSAGE_CONTENT_TYPE_INVALID
        m_ct = _valid_wire_message(message_id="ct-bad", content_type="file")
        code, err = self._post_json(self._base_batch(messages=[m_ct]))
        self.assertEqual((code, err["error"]), (422, "MESSAGE_CONTENT_TYPE_INVALID"))

    def test_03_original_images_integrity_promotion_and_no_partial_subset_inference(self):
        good_img = _make_png_attachment()

        # 1. 超过 16 张原图（17 张）或非列表 -> 422 IMAGE_LIST_INVALID
        for bad_imgs in ([good_img] * 17, "not-a-list", {}):
            m = _valid_wire_message(message_id=f"imglist-{uuid4().hex[:8]}", images=bad_imgs)
            code, err = self._post_json(self._base_batch(messages=[m]))
            self.assertEqual((code, err["error"]), (422, "IMAGE_LIST_INVALID"))

        # 2. status 缺失或非法 -> 422 IMAGE_STATUS_INVALID
        for bad_item in ({}, {"status": ""}, {"status": 123}, "raw"):
            m = _valid_wire_message(message_id=f"imgst-{uuid4().hex[:8]}", images=[bad_item])
            code, err = self._post_json(self._base_batch(messages=[m]))
            self.assertEqual((code, err["error"]), (422, "IMAGE_STATUS_INVALID"))

        # 3. Base64 损坏或缺失 -> 422 IMAGE_BYTES_INVALID
        for bad_b64 in ({**good_img, "data_base64": "!!!corrupt_base64!!!"}, {k: v for k, v in good_img.items() if k != "data_base64"}):
            m = _valid_wire_message(message_id=f"imgb64-{uuid4().hex[:8]}", images=[bad_b64])
            code, err = self._post_json(self._base_batch(messages=[m]))
            self.assertEqual((code, err["error"]), (422, "IMAGE_BYTES_INVALID"))

        # 4. size_bytes 不符 / 布尔值 / sha256 篡改 -> 422 IMAGE_IDENTITY_MISMATCH
        tampered_bytes = VALID_1X1_PNG[:-1] + bytes([VALID_1X1_PNG[-1] ^ 0xFF])
        mismatch_cases = [
            {**good_img, "size_bytes": good_img["size_bytes"] + 1},
            {**good_img, "size_bytes": True},
            {**good_img, "sha256": "0" * 64},
            {
                **good_img,
                "data_base64": base64.b64encode(tampered_bytes).decode("ascii"),
                # 保留原 sha256，模拟传输中途字节被篡改
            },
        ]
        for bad_img in mismatch_cases:
            m = _valid_wire_message(message_id=f"imgid-{uuid4().hex[:8]}", images=[bad_img])
            code, err = self._post_json(self._base_batch(messages=[m]))
            self.assertEqual((code, err["error"]), (422, "IMAGE_IDENTITY_MISMATCH"))

        # 5. 带图但 content_type == 'text' 时自动升级：无文本 -> 'image'，有文本 -> 'mixed'
        m_img_only = _valid_wire_message(
            message_id="promote-image-only",
            text="",
            content_type="text",
            images=[good_img],
        )
        m_mixed_partial = _valid_wire_message(
            message_id="promote-mixed-partial",
            text="两张图请查收，第二张未拉取",
            content_type="text",
            source_text_complete=False,
            images=[good_img, {"status": "missing_original", "reason": "original_unavailable"}],
        )
        code, ack = self._post_json(self._base_batch(messages=[m_img_only, m_mixed_partial]))
        self.assertEqual((code, ack["accepted"]), (200, True))

        stored_img_only = json.loads(
            self.mem_db.tables["hx_messages"][hashlib.sha256(b"promote-image-only").digest()]["raw_json"]
        )
        stored_mixed_partial = self.mem_db.tables["hx_messages"][hashlib.sha256(b"promote-mixed-partial").digest()]
        stored_mixed_raw = json.loads(stored_mixed_partial["raw_json"])
        self.assertEqual(stored_img_only["content_type"], "image")
        self.assertEqual(stored_mixed_raw["content_type"], "mixed")

        # 6. 部分图片缺失（含 status != 'available'）时，service.original_images 绝不擅自用残缺子集推断！
        full_reconstructed = {
            **stored_mixed_raw,
            "original_images": json.loads(stored_mixed_partial["original_images_json"]),
        }
        self.assertEqual(service.original_images(full_reconstructed), [])
        # 而完整可用图片消息则正常解码出全部原图字节
        full_avail = {**stored_img_only, "original_images": [good_img]}
        decoded_list = service.original_images(full_avail)
        self.assertEqual(len(decoded_list), 1)
        self.assertEqual(decoded_list[0]["bytes"], VALID_1X1_PNG)


# ===========================================================================
# 测试维度 4：幂等重放、防篡改冲突与断点续传（零丢消息 / 零重复副作用）
# ===========================================================================


class IdempotencyAndResumeTests(unittest.TestCase):
    def test_01_sender_cursor_never_advances_on_timeout_500_or_batch_header_mismatch_and_resumes_idempotently(self):
        """采集端遇到网络超时 / HTTP 500 / X-Huaxia-Batch-ID 缺失或不匹配时游标绝不前移，恢复后以同一 batch_id 幂等重发成功并断点续传。"""
        mem_db = TransactionalMemoryMySQLDB()
        real_srv = _start_receiver_server(mem_db, {"seat-resume": "resume-token-77"})
        self.addCleanup(real_srv.shutdown)
        self.addCleanup(real_srv.server_close)
        real_host, real_port = real_srv.server_address

        fault_ctl = {"mode": "timeout", "attempts": []}

        class FaultProxyHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                parsed = json.loads(raw.decode("utf-8"))
                mode = fault_ctl["mode"]
                fault_ctl["attempts"].append((mode, parsed["batch_id"]))

                if mode == "timeout":
                    time.sleep(0.25)
                    return
                if mode == "http_500":
                    err_b = b'{"error":"INTERNAL_ERROR"}'
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err_b)))
                    self.end_headers()
                    self.wfile.write(err_b)
                    return
                if mode in ("bad_batch_header", "missing_batch_header"):
                    # 甚至模拟下游网关已转发落库，但回执头 X-Huaxia-Batch-ID 被篡改或剥离
                    code, _hdrs, resp_raw = _raw_http_post(
                        real_host,
                        real_port,
                        self.path,
                        raw,
                        [
                            ("Authorization", self.headers.get("Authorization", "")),
                            ("Content-Type", "application/json"),
                            ("Content-Length", str(len(raw))),
                        ],
                    )
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp_raw)))
                    if mode == "bad_batch_header":
                        self.send_header("X-Huaxia-Batch-ID", "f" * 32)
                    self.end_headers()
                    self.wfile.write(resp_raw)
                    return

                # mode == "healthy"：正常透传全部响应与 X-Huaxia-Batch-ID 头
                code, hdrs, resp_raw = _raw_http_post(
                    real_host,
                    real_port,
                    self.path,
                    raw,
                    [
                        ("Authorization", self.headers.get("Authorization", "")),
                        ("Content-Type", "application/json"),
                        ("Content-Length", str(len(raw))),
                    ],
                )
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp_raw)))
                if hdrs.get("X-Huaxia-Batch-ID"):
                    self.send_header("X-Huaxia-Batch-ID", hdrs["X-Huaxia-Batch-ID"])
                self.end_headers()
                self.wfile.write(resp_raw)

        proxy_srv = _ThreadedHTTPServer(("127.0.0.1", 0), FaultProxyHandler)
        threading.Thread(target=proxy_srv.serve_forever, daemon=True).start()
        self.addCleanup(proxy_srv.shutdown)
        self.addCleanup(proxy_srv.server_close)
        p_host, p_port = proxy_srv.server_address

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            acc_dir = tmp_path / "10001"
            acc_dir.mkdir(parents=True)
            db_path = acc_dir / "Msg3.0.db"
            state_dir = tmp_path / "state"
            now_ts = int(time.time()) - 30

            with sqlite3.connect(db_path) as sdb:
                sdb.execute('CREATE TABLE "buddy_20002" (Time INTEGER,Rand INTEGER,SenderUin INTEGER,MsgContent BLOB,Info BLOB)')
                sdb.execute('INSERT INTO "buddy_20002" VALUES (?,?,20002,?,NULL)', (now_ts, 1, _msg_blob("第一条询价 7D 2亿")))
                sdb.execute('INSERT INTO "buddy_20002" VALUES (?,?,10001,?,NULL)', (now_ts + 1, 2, _msg_blob("第二条回复 1.82%")))

            env = {
                "QIDIAN_SOURCE_ID": "seat-resume",
                "QIDIAN_API_KEY": "resume-token-77",
                "RECEIVER_URL": f"http://{p_host}:{p_port}/v1/qidian/batches",
                "QIDIAN_ACCOUNT_ID": "10001",
                "QIDIAN_SOURCE_MODE": "snapshot",
                "QIDIAN_DB": str(db_path),
                "QIDIAN_STATE_DIR": str(state_dir),
            }
            with patch.dict(os.environ, env, clear=False):
                cfg = reader_sender.config()
                spool = reader_sender.Spool(cfg)
                self.addCleanup(spool.db.close)
                http_sender = reader_sender.Sender(cfg)
                fake_inspect = lambda **kw: (
                    {
                        "client_running": True,
                        "logged_in": True,
                        "online": True,
                        "account_id": "10001",
                        "capture_status": "configured_snapshot",
                        "data_path": str(db_path),
                    },
                    db_path,
                )

                pub, _loc, rows = reader_sender.collect(cfg, spool, fake_inspect, reader_source.load_batch)
                self.assertEqual(len(rows), 2)
                spool.queue(pub, rows)
                self.assertEqual(spool.marks("10001"), ({}, {}))

                # 故障 1：网络超时 -> 游标绝不前移
                fault_ctl["mode"] = "timeout"
                orig_open = http_sender.http.open
                http_sender.http.open = lambda req, timeout=45: orig_open(req, timeout=0.08)
                with self.assertRaises((TimeoutError, socket.timeout, urllib.error.URLError)):
                    spool.flush(http_sender)
                http_sender.http.open = orig_open
                self.assertEqual(spool.marks("10001"), ({}, {}))

                # 故障 2：HTTP 500 -> 游标绝不前移，且即使再次运行 collect 也不会重复入队覆盖原 batch_id
                fault_ctl["mode"] = "http_500"
                _pub_retry, _, rows_while_pending = reader_sender.collect(cfg, spool, fake_inspect, reader_source.load_batch)
                self.assertEqual(rows_while_pending, [])
                with self.assertRaises(urllib.error.HTTPError) as e500:
                    spool.flush(http_sender)
                self.assertEqual(e500.exception.code, 500)
                self.assertEqual(spool.marks("10001"), ({}, {}))

                # 故障 3a：X-Huaxia-Batch-ID 不匹配 -> 抛出 RECEIVER_ACK_MISMATCH，游标绝不前移
                fault_ctl["mode"] = "bad_batch_header"
                with self.assertRaisesRegex(ValueError, "RECEIVER_ACK_MISMATCH"):
                    spool.flush(http_sender)
                self.assertEqual(spool.marks("10001"), ({}, {}))

                # 故障 3b：X-Huaxia-Batch-ID 缺失 -> 抛出 RECEIVER_ACK_MISMATCH，游标绝不前移
                fault_ctl["mode"] = "missing_batch_header"
                with self.assertRaisesRegex(ValueError, "RECEIVER_ACK_MISMATCH"):
                    spool.flush(http_sender)
                self.assertEqual(spool.marks("10001"), ({}, {}))

                # 恢复正常：以完全相同的 batch_id 重发成功且幂等确认，游标正式前移到 rowid=2！
                fault_ctl["mode"] = "healthy"
                self.assertEqual(spool.flush(http_sender), 1)
                self.assertEqual(spool.marks("10001"), ({"buddy_20002": 2}, {"buddy_20002": rows[1][2]["message_id"]}))

                # 验证全部 5 次发送尝试使用的是完全相同的 batch_id，且接收端仅落库 1 个批次、2 条消息（零丢、零重）
                attempted_batch_ids = [bid for _, bid in fault_ctl["attempts"]]
                self.assertEqual(len(attempted_batch_ids), 5)
                self.assertEqual(len(set(attempted_batch_ids)), 1)
                self.assertEqual(len(mem_db.tables["hx_received_batches"]), 1)
                self.assertEqual(len(mem_db.tables["hx_messages"]), 2)

                # 断点续传：新增第 3 条消息，下一轮采集仅增量读取 rowid=3
                with sqlite3.connect(db_path) as sdb:
                    sdb.execute('INSERT INTO "buddy_20002" VALUES (?,?,20002,?,NULL)', (now_ts + 2, 3, _msg_blob("第三条成交确认")))
                pub3, _, rows3 = reader_sender.collect(cfg, spool, fake_inspect, reader_source.load_batch)
                self.assertEqual([r[2]["raw_text"] for r in rows3], ["第三条成交确认"])
                spool.queue(pub3, rows3)
                self.assertEqual(spool.flush(http_sender), 1)
                self.assertEqual(spool.marks("10001")[0], {"buddy_20002": 3})
                self.assertEqual(len(mem_db.tables["hx_messages"]), 3)

    def test_02_batch_and_message_replay_idempotency_vs_tamper_conflict_atomic_rollback(self):
        """同 batch_id / 同 message_id 相同内容重放幂等 200；内容篡改重放触发 409 且整批事务原子回滚。"""
        mem_db = TransactionalMemoryMySQLDB()
        srv = _start_receiver_server(mem_db, {"seat-idem": "idem-token-88"})
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        host, port = srv.server_address

        def _post(batch_obj: dict) -> tuple[int, http.client.HTTPMessage, dict]:
            raw = json.dumps(batch_obj, ensure_ascii=False).encode("utf-8")
            c, h, r = _raw_http_post(
                host,
                port,
                "/v1/qidian/batches",
                raw,
                [
                    ("Authorization", "Bearer idem-token-88"),
                    ("Content-Type", "application/json"),
                    ("Content-Length", str(len(raw))),
                ],
            )
            return c, h, json.loads(r)

        m1 = _valid_wire_message(message_id="idem-m1", seq=1, text="借隔夜 1亿 1.55%")
        batch1_id = uuid4().hex
        batch1 = {
            "protocol": "huaxia.qidian.v1",
            "source_id": "seat-idem",
            "batch_id": batch1_id,
            "status": _valid_status(),
            "messages": [m1],
        }

        # 1. 同一 batch_id 完全一致重放 3 次 -> 全部 200 + 相同 X-Huaxia-Batch-ID，无重复副作用
        for _ in range(3):
            code, hdrs, ack = _post(batch1)
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("X-Huaxia-Batch-ID"), batch1_id)
            self.assertEqual(ack["batch_id"], batch1_id)
        self.assertEqual(len(mem_db.tables["hx_received_batches"]), 1)
        self.assertEqual(len(mem_db.tables["hx_messages"]), 1)

        # 2. 同一 batch_id 篡改正文重放 -> 409 BATCH_ID_CONFLICT
        tampered_batch = copy.deepcopy(batch1)
        tampered_batch["messages"][0]["raw_text"] = "借隔夜 5亿 1.20%"
        code, _, err = _post(tampered_batch)
        self.assertEqual((code, err["error"]), (409, "BATCH_ID_CONFLICT"))

        # 3. 不同 batch_id 重放完全相同的 message_id -> 200 幂等通过，消息表仍为 1 条
        batch2 = {
            "protocol": "huaxia.qidian.v1",
            "source_id": "seat-idem",
            "batch_id": uuid4().hex,
            "status": _valid_status(),
            "messages": [copy.deepcopy(m1)],
        }
        code, _, ack2 = _post(batch2)
        self.assertEqual((code, ack2["accepted"]), (200, True))
        self.assertEqual(len(mem_db.tables["hx_messages"]), 1)

        # 4. 不同 batch_id 中夹带新消息 m2 + 被篡改内容的同 message_id(idem-m1) -> 409 MESSAGE_ID_CONTENT_CONFLICT 且整批回滚！
        m2_innocent = _valid_wire_message(message_id="idem-m2", seq=2, text="正常新消息不应被半截落库")
        m1_tampered = copy.deepcopy(m1)
        m1_tampered["raw_text"] = "篡改后的利率 1.10%"
        conflict_batch_id = uuid4().hex
        batch3_conflict = {
            "protocol": "huaxia.qidian.v1",
            "source_id": "seat-idem",
            "batch_id": conflict_batch_id,
            "status": _valid_status(),
            "messages": [m2_innocent, m1_tampered],
        }
        code, _, err3 = _post(batch3_conflict)
        self.assertEqual((code, err3["error"]), (409, "MESSAGE_ID_CONTENT_CONFLICT"))
        # 验证原子回滚：m2_innocent 绝未残留落库，conflict_batch_id 也未写入 hx_received_batches
        self.assertEqual(len(mem_db.tables["hx_messages"]), 1)
        self.assertEqual(len(mem_db.tables["hx_received_batches"]), 2)


# ===========================================================================
# 测试维度 5：跨会话高并发与同会话严格串行审计
# ===========================================================================


class HighConcurrencySessionSerialTests(unittest.TestCase):
    def test_01_six_sessions_36_messages_concurrent_http_posts_and_multi_worker_dify_serial_execution(self):
        """6 个会话共 36 条消息分 12 批多线程并发 POST + 6 parse workers / 4 deliver workers 并发消费：跨会话真实并行，同会话 0 乱序 0 重入。"""
        mem_db = TransactionalMemoryMySQLDB()
        coordinator = service.ScopeCoordinator()
        rec_srv = _start_receiver_server(
            mem_db,
            {"seat-conc": "conc-token-66"},
            on_batch_accepted=coordinator.parse_wakeup.notify_all,
        )
        first_wave_barrier = threading.Barrier(4, timeout=4.0)
        dify_srv, dify_state = _start_mock_dify_server(
            expected_api_key="dify-conc-key",
            workflow_name="huaxia-conc-wf",
            barrier=first_wave_barrier,
            barrier_sessions=4,
            per_call_delay=0.012,
        )
        down_srv, down_state = _start_mock_downstream_server(expected_api_key="down-conc-key")
        self.addCleanup(rec_srv.shutdown)
        self.addCleanup(rec_srv.server_close)
        self.addCleanup(dify_srv.shutdown)
        self.addCleanup(dify_srv.server_close)
        self.addCleanup(down_srv.shutdown)
        self.addCleanup(down_srv.server_close)

        r_host, r_port = rec_srv.server_address
        d_host, d_port = dify_srv.server_address
        dw_host, dw_port = down_srv.server_address

        sessions = [f"qidian:10001:buddy_20{idx}" for idx in range(1, 7)]
        # 每个会话拆分为 2 个批次（Wave 1: seq 1..3，Wave 2: seq 4..6），批次内部故意打乱为 (3,1,2) / (6,4,5)
        # 由 6 个并发 HTTP 线程同时对同一会话按因果批次顺序并发 POST（共 12 批 36 条），同时检验入库事务与 ORDER BY (occurred_at, source_sequence) 保序！
        per_poster_batches: list[list[dict]] = []
        for s_idx, conv in enumerate(sessions):
            conv_batches = []
            for wave_idx, seq_order in enumerate(((3, 1, 2), (6, 4, 5))):
                batch_msgs = [
                    _valid_wire_message(
                        account_id="10001",
                        conversation_id=conv,
                        seq=seq,
                        message_id=f"{conv}#m{seq}",
                        text=f"会话{conv} 第{seq}轮报价 7D {1.70 + seq * 0.01:.2f}%",
                    )
                    for seq in seq_order
                ]
                conv_batches.append({
                    "protocol": "huaxia.qidian.v1",
                    "source_id": "seat-conc",
                    "batch_id": uuid4().hex,
                    "status": _valid_status("10001", f"2026-12-08T03:00:{(wave_idx * 6 + s_idx):02d}Z"),
                    "messages": batch_msgs,
                })
            per_poster_batches.append(conv_batches)

        env = {
            "DIFY_BASE_URL": f"http://{d_host}:{d_port}/v1",
            "DIFY_API_KEY": "dify-conc-key",
            "DIFY_WORKFLOW_NAME": "huaxia-conc-wf",
            "DOWNSTREAM_URL": f"http://{dw_host}:{dw_port}/sink",
            "DOWNSTREAM_API_KEY": "down-conc-key",
            "HTTP_TIMEOUT_SECONDS": "15",
        }
        with patch.dict(os.environ, env, clear=False):
            stopping = threading.Event()
            store_factory = lambda: MySQLStore(mem_db.connect())

            def _worker_loop(lane: str):
                client = service.BankClient(feed.make_opener()) if lane == "parse" else None
                dest = service.Downstream(feed.make_opener()) if lane == "deliver" else None
                wakeup = coordinator.parse_wakeup if lane == "parse" else coordinator.deliver_wakeup
                while not stopping.is_set():
                    seen = wakeup.snapshot()
                    service.work_once(
                        lane,
                        store_factory,
                        client,
                        None,
                        dest,
                        10,
                        stopping,
                        coordinator=coordinator,
                    )
                    wakeup.wait(seen, 0.03, stopping)

            workers = [
                threading.Thread(target=_worker_loop, args=("parse",), name=f"test-parse-{i}", daemon=True)
                for i in range(6)
            ] + [
                threading.Thread(target=_worker_loop, args=("deliver",), name=f"test-deliver-{i}", daemon=True)
                for i in range(4)
            ]
            for w in workers:
                w.start()

            try:
                # 启动 6 个并发客户端线程同时向 BatchServer POST 12 个批次（边收边解析边投递！）
                post_errors = []
                post_lock = threading.Lock()

                def _poster(batch_subset):
                    for b in batch_subset:
                        raw = json.dumps(b, ensure_ascii=False).encode("utf-8")
                        code, hdrs, resp = _raw_http_post(
                            r_host,
                            r_port,
                            "/v1/qidian/batches",
                            raw,
                            [
                                ("Authorization", "Bearer conc-token-66"),
                                ("Content-Type", "application/json"),
                                ("Content-Length", str(len(raw))),
                            ],
                        )
                        ack = json.loads(resp)
                        if code != 200 or not ack.get("accepted") or hdrs.get("X-Huaxia-Batch-ID") != b["batch_id"]:
                            with post_lock:
                                post_errors.append((code, ack, hdrs.get("X-Huaxia-Batch-ID")))

                poster_threads = [
                    threading.Thread(target=_poster, args=(per_poster_batches[i],))
                    for i in range(6)
                ]
                for pt in poster_threads:
                    pt.start()
                for pt in poster_threads:
                    pt.join(timeout=10.0)
                self.assertEqual(post_errors, [])

                # 等待全部 36 条消息完成 Dify 解析并全部投递至下游
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    with down_state["lock"]:
                        done_count = len(down_state["received"])
                    if done_count >= 36:
                        break
                    coordinator.wake_all()
                    time.sleep(0.03)
            finally:
                stopping.set()
                coordinator.wake_all()
                for w in workers:
                    w.join(timeout=5.0)

        # --- 核心并发与顺序严格审计 ---
        self.assertEqual(len(mem_db.tables["hx_received_batches"]), 12)
        self.assertEqual(len(mem_db.tables["hx_messages"]), 36)
        self.assertEqual(len(dify_state["runs"]), 36)
        self.assertEqual(len(down_state["received"]), 36)

        # 1. 跨会话真实并行：至少 4 个不同会话同时处于 Dify HTTP 调用执行中
        self.assertGreaterEqual(dify_state["peak_global"], 4)

        # 2. 同会话 0 并发重入 & 0 乱序：每个会话严格按 m1 -> m2 -> m3 -> m4 -> m5 -> m6 串行推进状态版本 0..5
        self.assertEqual(dify_state["intra_session_violations"], 0)
        for conv in sessions:
            expected_order = [f"{conv}#m{seq}" for seq in range(1, 7)]
            self.assertEqual(dify_state["max_by_conv"][conv], 1, f"{conv} 发生同会话并发重入！")
            self.assertEqual(dify_state["order_by_conv"][conv], expected_order, f"{conv} Dify 调用顺序乱序！")
            self.assertEqual(dify_state["versions_by_conv"][conv], [0, 1, 2, 3, 4, 5])
            self.assertEqual(dify_state["history_lens_by_conv"][conv], [0, 1, 2, 3, 4, 5])
            # 下游投递同样严格保序且单会话串行
            self.assertEqual(down_state["max_by_conv"][conv], 1)
            self.assertEqual(down_state["by_conv"][conv], expected_order, f"{conv} 下游投递顺序乱序！")

    def test_02_redis_deliver_lock_contention_releases_outbox_lease_without_inflating_attempts(self):
        """多节点 Redis 投递锁争用时：claim_deliver 自动调用 outbox.release_delivery 归还租约且不虚增 attempts。"""
        mem_db = TransactionalMemoryMySQLDB()
        store = MySQLStore(mem_db.connect())
        msg = _valid_wire_message(message_id="redis-lock-m1", seq=1)
        outbox.accept_batch(
            store,
            {
                "protocol": "huaxia.qidian.v1",
                "source_id": "seat-r",
                "batch_id": uuid4().hex,
                "status": _valid_status(),
                "messages": [msg],
            },
        )
        claim = store.claim(lease_seconds=60)
        next_st = copy.deepcopy(claim["state"])
        next_st["version"] = 1
        next_st["last_message_id"] = msg["message_id"]
        next_st["seen_message_ids"] = [msg["message_id"]]
        store.commit_result(
            claim,
            {
                "message_id": msg["message_id"],
                "conversation_id": msg["conversation_id"],
                "processing_status": "ok",
                "privacy_filtered": False,
                "changes": [],
                "state": next_st,
            },
            0.01,
            run_id="run-redis-1",
        )

        class BusyRedis:
            def __init__(self):
                self.busy = True

            def acquire_session_lock(self, lane, scope_key, token, ttl_seconds):
                return not self.busy

            def release_session_lock(self, lane, scope_key, token):
                return None

        fake_redis = BusyRedis()
        coordinator = service.ScopeCoordinator(redis_client=fake_redis)

        # Redis 锁被其他节点占用 -> claim_deliver 返回 None，且 outbox 记录的 lease_id 已归还、attempts 恢复为 0
        self.assertIsNone(coordinator.claim_deliver(outbox, store, 120))
        ob_row = next(iter(mem_db.tables["hx_result_outbox"].values()))
        self.assertIsNone(ob_row["lease_id"])
        self.assertEqual(ob_row["attempts"], 0)

        # 推进 2 秒后远端释放 Redis 锁 -> 立即可认领，attempts 从 1 正常起步（无需空等 120 秒）
        mem_db.advance_seconds(2)
        fake_redis.busy = False
        claimed = coordinator.claim_deliver(outbox, store, 120)
        self.assertIsNotNone(claimed)
        self.assertEqual(mem_db.tables["hx_result_outbox"][claimed["delivery_id"]]["attempts"], 1)
        coordinator.finish_deliver(claimed["scope_key"])

    def test_03_dify_transient_http_retry_vs_permanent_contract_failure_isolation(self):
        """真实 HTTP 验证 drain 异常分类：Dify 503 瞬态故障自动重试恢复；契约越界（STATE_VERSION_INVALID / HTTP 422）隔离标为 needs_review 不阻塞其他会话。"""
        mem_db = TransactionalMemoryMySQLDB()
        store = MySQLStore(mem_db.connect())
        m_transient = _valid_wire_message(
            conversation_id="qidian:10001:buddy_501",
            message_id="err-transient-503",
            seq=1,
            text="首轮503随后恢复成功",
        )
        m_bad_ver = _valid_wire_message(
            conversation_id="qidian:10001:buddy_502",
            message_id="err-bad-state-ver",
            seq=1,
            text="返回错误版本号触发永久隔离",
        )
        m_http_422 = _valid_wire_message(
            conversation_id="qidian:10001:buddy_503",
            message_id="err-perm-422",
            seq=1,
            text="返回422永久失败",
        )
        outbox.accept_batch(
            store,
            {
                "protocol": "huaxia.qidian.v1",
                "source_id": "seat-err",
                "batch_id": uuid4().hex,
                "status": _valid_status(),
                "messages": [m_transient, m_bad_ver, m_http_422],
            },
        )

        call_counts = {}
        count_lock = threading.Lock()

        class FaultDifyHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _send(self, code: int, body: dict):
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/v1/info":
                    return self._send(200, {"name": "huaxia-err-wf"})
                return self._send(404, {})

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                payload = json.loads(raw.decode("utf-8"))
                msg = json.loads(payload["inputs"]["message_json"])
                st = json.loads(payload["inputs"]["state_json"])
                mid = msg["message_id"]
                with count_lock:
                    call_counts[mid] = call_counts.get(mid, 0) + 1
                    attempt_no = call_counts[mid]

                if mid == "err-transient-503" and attempt_no == 1:
                    return self._send(503, {"error": "service_unavailable"})
                if mid == "err-perm-422":
                    return self._send(422, {"error": "unprocessable"})

                next_st = copy.deepcopy(st)
                # 对 err-bad-state-ver 故意返回篡改的跳跃版本号 99，触发 STATE_VERSION_INVALID
                next_st["version"] = 99 if mid == "err-bad-state-ver" else (st["version"] + 1)
                next_st["last_message_id"] = mid
                next_st["seen_message_ids"] = [mid]
                res_obj = {
                    "message_id": mid,
                    "conversation_id": msg["conversation_id"],
                    "processing_status": "ok",
                    "privacy_filtered": False,
                    "changes": [],
                }
                return self._send(200, {
                    "workflow_run_id": f"run-{mid}-{attempt_no}",
                    "data": {
                        "id": f"run-{mid}-{attempt_no}",
                        "status": "succeeded",
                        "outputs": {
                            "result_json": json.dumps(res_obj, ensure_ascii=False),
                            "state_json": json.dumps(next_st, ensure_ascii=False),
                        },
                    },
                })

        dify_srv = _ThreadedHTTPServer(("127.0.0.1", 0), FaultDifyHandler)
        threading.Thread(target=dify_srv.serve_forever, daemon=True).start()
        self.addCleanup(dify_srv.shutdown)
        self.addCleanup(dify_srv.server_close)
        dh, dp = dify_srv.server_address

        env = {
            "DIFY_BASE_URL": f"http://{dh}:{dp}/v1",
            "DIFY_API_KEY": "err-dify-key",
            "DIFY_WORKFLOW_NAME": "huaxia-err-wf",
            "HTTP_TIMEOUT_SECONDS": "10",
        }
        with patch.dict(os.environ, env, clear=False):
            coordinator = service.ScopeCoordinator()
            stopping = threading.Event()
            client = service.BankClient(feed.make_opener())
            handled, failed = service.drain(
                MySQLStore(mem_db.connect()),
                client,
                None,
                10,
                stopping,
                coordinator=coordinator,
            )

        self.assertEqual((handled, failed), (3, 2))
        # 503 瞬态故障在 DifyContextClient 内部第 2 次重试即成功落库为 processed
        self.assertEqual(call_counts["err-transient-503"], 2)
        m_ok_row = mem_db.tables["hx_messages"][hashlib.sha256(b"err-transient-503").digest()]
        self.assertEqual(m_ok_row["status"], "processed")

        # 版本越界与 HTTP 422 均精准隔离为 needs_review 并记录错误原因，不再无限死循环重试
        m_ver_row = mem_db.tables["hx_messages"][hashlib.sha256(b"err-bad-state-ver").digest()]
        self.assertEqual((m_ver_row["status"], m_ver_row["error"]), ("needs_review", "STATE_VERSION_INVALID"))

        m_422_row = mem_db.tables["hx_messages"][hashlib.sha256(b"err-perm-422").digest()]
        self.assertEqual((m_422_row["status"], m_422_row["error"]), ("needs_review", "HTTP_422"))


class EncryptedSnapshotCodecSecurityTests(unittest.TestCase):
    @staticmethod
    def _xxtea_encrypt_block(block: bytes, key_words: tuple[int, ...]) -> bytes:
        import struct

        words = list(struct.unpack("<2048I", block))
        rounds = 6 + 52 // len(words)
        total = 0
        z = words[-1]
        for _ in range(rounds):
            total = (total + 0x9E3779B9) & 0xFFFFFFFF
            e = (total >> 2) & 3
            for p in range(len(words)):
                y = words[(p + 1) % len(words)]
                mix = (((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4))) ^ (
                    (total ^ y) + (key_words[(p & 3) ^ e] ^ z)
                )
                z = words[p] = (words[p] + mix) & 0xFFFFFFFF
        return struct.pack("<2048I", *words)

    def test_01_encrypted_pcqq_snapshot_decrypt_and_live_mode_refusal(self):
        """核验加密库边界：live 模式严禁锁交易员在用加密库；snapshot 模式校验 16 字节密钥、拒绝 sidecar 并只读解码采集。"""
        import struct

        key = b"0123456789abcdef"
        key_words = struct.unpack("<4I", key)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            plain_path = base / "plain.sqlite"
            now_ts = int(time.time()) - 20
            with sqlite3.connect(plain_path) as db:
                db.execute("PRAGMA page_size = 8192")
                db.execute("PRAGMA journal_mode = DELETE")
                db.execute('CREATE TABLE "buddy_20002" (Time INTEGER,Rand INTEGER,SenderUin INTEGER,MsgContent BLOB,Info BLOB)')
                db.execute('INSERT INTO "buddy_20002" VALUES (?,?,20002,?,NULL)', (now_ts, 7, _msg_blob("离线加密快照出7D 1亿")))
            plain_bytes = plain_path.read_bytes()
            self.assertEqual(len(plain_bytes) % 8192, 0)

            acc_dir = base / "10001"
            acc_dir.mkdir()
            enc_db_path = acc_dir / "Msg3.0.db"
            header = b"SQLite header 3\0" + struct.pack(">HH", 1024, 8192) + bytes(1024 - 20)
            cipher_chunks = [header]
            for off in range(0, len(plain_bytes), 8192):
                cipher_chunks.append(self._xxtea_encrypt_block(plain_bytes[off : off + 8192], key_words))
            enc_db_path.write_bytes(b"".join(cipher_chunks))

            key_file = base / "db.key"
            key_file.write_bytes(key)
            wrong_key_file = base / "wrong.key"
            wrong_key_file.write_bytes(b"fedcba9876543210")

            opts = SimpleNamespace(account_dir=acc_dir, db=enc_db_path, key_file=key_file)

            # 1. live 模式下严禁对在用加密库加锁解码 -> LIVE_ENCRYPTED_DB_REQUIRES_COMMITTED_EXPORT
            with patch.dict(os.environ, {"QIDIAN_SOURCE_MODE": "live"}, clear=False):
                with self.assertRaisesRegex(ValueError, "LIVE_ENCRYPTED_DB_REQUIRES_COMMITTED_EXPORT"):
                    reader_source.load_batch(opts, {}, 10)

            # 2. snapshot 模式下正确密钥 -> 成功在 0700 私有临时目录解码并读出消息
            with patch.dict(os.environ, {"QIDIAN_SOURCE_MODE": "snapshot"}, clear=False):
                rows = reader_source.load_batch(opts, {}, 10)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0][2]["raw_text"], "离线加密快照出7D 1亿")

                # 3. 错误密钥 -> ENCRYPTED_SNAPSHOT_REFUSED_KEY_OR_CODEC_MISMATCH
                bad_opts = SimpleNamespace(account_dir=acc_dir, db=enc_db_path, key_file=wrong_key_file)
                with self.assertRaisesRegex(ValueError, "ENCRYPTED_SNAPSHOT_REFUSED_KEY_OR_CODEC_MISMATCH"):
                    reader_source.load_batch(bad_opts, {}, 10)

                # 4. 存在未决 -wal sidecar 文件 -> ENCRYPTED_SNAPSHOT_REFUSED_SIDECAR_PRESENT
                wal_sidecar = acc_dir / "Msg3.0.db-wal"
                wal_sidecar.write_bytes(b"uncheckpointed")
                try:
                    with self.assertRaisesRegex(ValueError, "ENCRYPTED_SNAPSHOT_REFUSED_SIDECAR_PRESENT"):
                        reader_source.load_batch(opts, {}, 10)
                finally:
                    wal_sidecar.unlink()


if __name__ == "__main__":
    unittest.main()
