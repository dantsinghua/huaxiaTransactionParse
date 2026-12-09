"""Capture from a verified trader session and forward acknowledged, durable batches."""
import ctypes
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import subprocess
import time
from types import SimpleNamespace
from urllib import error, parse, request
from uuid import uuid4

from reader_common import (
    INTRANET_SUBNETS,
    IntranetConnection,
    IntranetHTTP,
    NoRedirect,
    PROTOCOL,
    ReceiverTlsError,
    Sender as _BaseSender,
    encode,
    intranet_address,
    stamp,
    valid_ascii_token,
    validate_receiver_url,
)


MAX_WIRE_MESSAGES = 100
UNRECOVERABLE_HTTP_CODES = frozenset({400, 409, 413, 422})


def _max_bad_batch_attempts():
    raw = (os.environ.get("QIDIAN_MAX_BAD_BATCH_ATTEMPTS") or "").strip()
    if not raw:
        return 3
    try:
        return max(1, int(raw))
    except ValueError:
        return 3


class Sender(_BaseSender):
    def send(self, payload):
        body = json.loads(payload)
        req = request.Request(
            self.cfg.url,
            data=payload.encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.cfg.token},
        )
        with self.http.open(req, timeout=45) as response:
            status_code = getattr(response, "status", None) or response.getcode()
            batch_headers = response.headers.get_all("X-Huaxia-Batch-ID") if hasattr(response, "headers") else None
            data = response.read(8193)
        if len(data) > 8192:
            raise ValueError("RECEIVER_ACK_TOO_LARGE")
        ack = json.loads(data)
        if (
            status_code != 200
            or not isinstance(ack, dict)
            or ack.get("accepted") is not True
            or any(ack.get(k) != body[k] for k in ("protocol", "source_id", "batch_id"))
            or batch_headers != [body["batch_id"]]
        ):
            raise ValueError("RECEIVER_ACK_MISMATCH")


def describe(exc):
    if isinstance(exc, error.HTTPError):
        return "HTTP_" + str(exc.code)
    if isinstance(exc, ValueError) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,100}", str(exc)):
        return str(exc).upper()
    return type(exc).__name__


def config():
    source = os.environ.get("QIDIAN_SOURCE_ID", "").strip()
    token = os.environ.get("QIDIAN_API_KEY", "")
    url = os.environ.get("RECEIVER_URL", "")
    if not source or len(source) > 255 or not valid_ascii_token(token):
        raise ValueError("SOURCE_ID_OR_API_KEY_INVALID")
    try:
        validate_receiver_url(url, ValueError)
    except ValueError as exc:
        if str(exc) == "RECEIVER_URL_INVALID":
            raise
        raise ValueError("TIMING_OR_PORT_INVALID") from None
    try:
        interval = int(os.environ.get("POLL_INTERVAL_SECONDS") or 5)
        heartbeat = int(os.environ.get("HEARTBEAT_SECONDS") or 30)
        if not (1 <= interval <= 3600 and 1 <= heartbeat <= 86400):
            raise ValueError
    except ValueError:
        raise ValueError("TIMING_OR_PORT_INVALID") from None
    account = os.environ.get("QIDIAN_ACCOUNT_ID") or None
    if account and not re.fullmatch(r"[1-9][0-9]{0,9}", account):
        raise ValueError("QIDIAN_ACCOUNT_ID_INVALID")
    mode = os.environ.get("QIDIAN_SOURCE_MODE", "live").strip().lower()
    if mode not in {"live", "snapshot"}:
        raise ValueError("QIDIAN_SOURCE_MODE_INVALID")
    if mode == "snapshot" and not (account and os.environ.get("QIDIAN_DB")):
        raise ValueError("SNAPSHOT_DB_AND_ACCOUNT_REQUIRED")
    if account and int(account) >= 2**32:
        raise ValueError("QIDIAN_ACCOUNT_ID_INVALID")
    presence_url = os.environ.get("QIDIAN_PRESENCE_URL", "")
    presence_key = os.environ.get("QIDIAN_PRESENCE_API_KEY", "")
    if bool(presence_url) != bool(presence_key):
        raise ValueError("PRESENCE_URL_AND_KEY_REQUIRED")
    if presence_url:
        endpoint = parse.urlsplit(presence_url)
        if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None
                or endpoint.password is not None or endpoint.query or endpoint.fragment or
                re.search(r"[\x00-\x20\x7f]", presence_url) or not valid_ascii_token(presence_key)):
            raise ValueError("PRESENCE_CONFIG_INVALID")
        endpoint.port
    ui_path = os.environ.get("QIDIAN_UI_STATUS_PATH", "")
    if ui_path and (len(ui_path) > 512 or len(ui_path.split("/")) > 8 or
                    any(not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", part) for part in ui_path.split("/"))):
        raise ValueError("QIDIAN_UI_STATUS_PATH_INVALID")
    location = os.environ.get("QIDIAN_STATE_DIR")
    base = Path(location) if location else Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "HuaxiaQidian"
    if not base.is_absolute():
        raise ValueError("STATE_DIRECTORY_MUST_BE_ABSOLUTE")
    def path(name):
        value = os.environ.get(name)
        if value and not Path(value).is_absolute():
            raise ValueError(name + "_MUST_BE_ABSOLUTE")
        return Path(value) if value else None
    presence_ca = path("QIDIAN_PRESENCE_CA_FILE")
    if presence_ca and not presence_ca.is_file():
        raise ValueError("PRESENCE_CA_FILE_UNAVAILABLE")
    return SimpleNamespace(source=source, token=token, url=url, account=account, mode=mode, db=path("QIDIAN_DB"),
                           root=path("QIDIAN_DATA_ROOT"), key_file=path("QIDIAN_DB_KEY_FILE"),
                           ca=path("HTTP_CA_FILE"), interval=interval, heartbeat=heartbeat, state=base)


class Spool:
    def __init__(self, cfg):
        cfg.state.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(cfg.state / "collector.sqlite3", timeout=10)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS binding (singleton INTEGER PRIMARY KEY CHECK(singleton=1), source_id TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS marks (account TEXT, tbl TEXT, pos INTEGER, anchor TEXT, PRIMARY KEY(account,tbl));
            CREATE TABLE IF NOT EXISTS outbound (
                seq INTEGER PRIMARY KEY,
                payload TEXT NOT NULL,
                is_heartbeat INTEGER NOT NULL,
                marks_json TEXT NOT NULL DEFAULT '[]',
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT
            );
            CREATE TABLE IF NOT EXISTS quarantine (
                seq INTEGER PRIMARY KEY,
                payload TEXT NOT NULL,
                marks_json TEXT NOT NULL DEFAULT '[]',
                attempts INTEGER NOT NULL,
                error_code TEXT NOT NULL,
                quarantined_at TEXT NOT NULL
            );
        """)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(outbound)").fetchall()}
        if "marks_json" not in cols:
            self.db.execute("ALTER TABLE outbound ADD COLUMN marks_json TEXT NOT NULL DEFAULT '[]'")
        if "attempts" not in cols:
            self.db.execute("ALTER TABLE outbound ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
        if "last_error" not in cols:
            self.db.execute("ALTER TABLE outbound ADD COLUMN last_error TEXT")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO binding VALUES(1,?)", (cfg.source,))
            if self.db.execute("SELECT source_id FROM binding").fetchone()[0] != cfg.source:
                raise ValueError("STATE_BOUND_TO_DIFFERENT_SOURCE")
        self.source = cfg.source

    def marks(self, account):
        rows = self.db.execute("SELECT tbl,pos,anchor FROM marks WHERE account=?", (account,)).fetchall()
        return ({t: n for t, n, a in rows}, {t: a for t, n, a in rows})

    def has_pending_data(self):
        return self.db.execute("SELECT 1 FROM outbound WHERE is_heartbeat=0 LIMIT 1").fetchone() is not None

    def quarantined_count(self):
        return int(self.db.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0])

    def last_quarantine_error(self):
        row = self.db.execute("SELECT error_code FROM quarantine ORDER BY seq DESC LIMIT 1").fetchone()
        return row[0] if row else None

    @staticmethod
    def _extract_marks(payload, marks_encoded):
        marks_list = json.loads(marks_encoded) if marks_encoded else []
        if not marks_list:
            try:
                parsed = json.loads(payload)
            except ValueError:
                parsed = {}
            if isinstance(parsed, dict):
                marks_list = [
                    [m["source_account_id"], m["source_evidence"]["table"], m["source_evidence"]["rowid"], m["message_id"]]
                    for m in parsed.get("messages", [])
                    if isinstance(m, dict) and isinstance(m.get("source_evidence"), dict)
                    and "table" in m["source_evidence"] and "rowid" in m["source_evidence"]
                ]
        return marks_list

    def queue(self, status, rows):
        if len(rows) > MAX_WIRE_MESSAGES:
            raise ValueError("QIDIAN_BATCH_SIZE_INVALID")
        marks_list = [[m["source_account_id"], t, n, m["message_id"]] for t, n, m in rows]
        marks_encoded = encode(marks_list)
        if rows and self.db.execute(
            "SELECT 1 FROM outbound WHERE is_heartbeat=0 AND marks_json=? LIMIT 1",
            (marks_encoded,),
        ).fetchone():
            return
        payload = encode(dict(protocol=PROTOCOL, source_id=self.source, batch_id=uuid4().hex,
                              status=status, messages=[r[2] for r in rows]))
        if len(payload.encode()) > 64 * 1024 * 1024:
            raise ValueError("WIRE_BATCH_TOO_LARGE")
        with self.db:
            if not rows:
                # Only the newest unacknowledged empty heartbeat is needed. Data batches are immutable.
                self.db.execute("DELETE FROM outbound WHERE is_heartbeat=1")
            self.db.execute(
                "INSERT INTO outbound(payload,is_heartbeat,marks_json) VALUES(?,?,?)",
                (payload, int(not rows), marks_encoded),
            )

    def flush(self, transport, limit=8):
        sent = 0
        max_bad_attempts = _max_bad_batch_attempts()
        for _ in range(limit):
            # Give the latest heartbeat precedence even when the preceding data backlog is long.
            row = self.db.execute(
                "SELECT seq,payload,is_heartbeat,marks_json,attempts "
                "FROM outbound ORDER BY is_heartbeat DESC,seq LIMIT 1"
            ).fetchone()
            if row is None:
                break
            seq, payload, is_heartbeat, marks_encoded, attempts = row
            try:
                transport.send(payload)
            except Exception as exc:
                err_code = describe(exc)
                next_attempts = int(attempts or 0) + 1
                if (
                    not is_heartbeat
                    and isinstance(exc, error.HTTPError)
                    and exc.code in UNRECOVERABLE_HTTP_CODES
                    and next_attempts >= max_bad_attempts
                ):
                    marks_list = self._extract_marks(payload, marks_encoded)
                    with self.db:
                        self.db.execute(
                            "INSERT INTO quarantine(payload,marks_json,attempts,error_code,quarantined_at) "
                            "VALUES(?,?,?,?,?)",
                            (payload, marks_encoded or "[]", next_attempts, err_code, stamp()),
                        )
                        if marks_list:
                            self.db.executemany(
                                "INSERT INTO marks VALUES (?,?,?,?) ON CONFLICT(account,tbl) DO UPDATE SET "
                                "pos=excluded.pos,anchor=excluded.anchor",
                                marks_list,
                            )
                        self.db.execute("DELETE FROM outbound WHERE seq=?", (seq,))
                    continue
                with self.db:
                    self.db.execute(
                        "UPDATE outbound SET attempts=?,last_error=? WHERE seq=?",
                        (next_attempts, err_code, seq),
                    )
                raise
            marks_list = self._extract_marks(payload, marks_encoded)
            with self.db:
                if marks_list:
                    self.db.executemany(
                        "INSERT INTO marks VALUES (?,?,?,?) ON CONFLICT(account,tbl) DO UPDATE SET "
                        "pos=excluded.pos,anchor=excluded.anchor",
                        marks_list,
                    )
                self.db.execute("DELETE FROM outbound WHERE seq=?", (seq,))
            sent += 1
        return sent


def account_directory(db, account_id):
    for parent in db.parents:
        if parent.name == account_id:
            return parent
    raise ValueError("SOURCE_ACCOUNT_PATH_MISMATCH")


def collect(cfg, spool, inspect_client, load_batch):
    status, path = inspect_client(configured_db=cfg.db, configured_root=cfg.root, configured_account=cfg.account)
    local = {name: str(status[name]) for name in ("install_path", "data_path") if status.get(name)}
    public = {name: status.get(name) for name in ("client_running", "logged_in", "online", "account_id")}
    public.update(observed_at=stamp(), capture_status=status.get("capture_status", "unknown"))
    capture_account = public["account_id"]
    public["source_mode"] = os.environ.get("QIDIAN_SOURCE_MODE", "live").strip().lower()
    if public["source_mode"] == "snapshot":
        public["source_account_id"] = capture_account
        public["account_id"] = None
    if "presence_evidence" in status:
        public["presence_evidence"] = status["presence_evidence"]
    rows = []
    # Discovery returns a path only for a verified binding or an explicit operator-selected source.
    if path is not None and capture_account and (public["logged_in"] is True or
            public["capture_status"] in {"account_database_attached", "configured_snapshot"}):
        try:
            path = Path(path)
            opts = SimpleNamespace(db=path, account_dir=account_directory(path, capture_account), key_file=cfg.key_file)
            if spool.has_pending_data():
                rows = []
            else:
                marks, anchors = spool.marks(capture_account)
                rows = load_batch(opts, marks, 20, anchors=anchors)
            public["capture_status"] = "ready"
        except Exception as exc:
            public.update(capture_status="read_blocked", error_code=describe(exc))
    return public, local, rows


def persisted_status(root, value):
    tmp = root / "status.new"
    tmp.write_text(encode(value), encoding="utf-8")
    tmp.replace(root / "status.json")


MUTEX_NAME = "Local\\HuaxiaQidianSender_v1"
STOP_NAME = "Local\\HuaxiaQidianSender_Stop_v1"


def instance_running():
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenMutexW.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p)
    api.OpenMutexW.restype = ctypes.c_void_p
    handle = api.OpenMutexW(0x00100000, False, MUTEX_NAME)
    if not handle:
        if ctypes.get_last_error() != 2:
            raise ValueError("COLLECTOR_INSTANCE_QUERY_FAILED")
        return False
    api.CloseHandle.argtypes = (ctypes.c_void_p,)
    api.CloseHandle(handle)
    return True


def signal_stop():
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenEventW.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p)
    api.OpenEventW.restype = ctypes.c_void_p
    handle = api.OpenEventW(2, False, STOP_NAME)
    if not handle:
        if ctypes.get_last_error() == 2:
            return
        raise ValueError("STOP_EVENT_UNAVAILABLE")
    api.SetEvent.argtypes = api.CloseHandle.argtypes = (ctypes.c_void_p,)
    try:
        if not api.SetEvent(handle):
            raise ValueError("STOP_EVENT_UNAVAILABLE")
    finally:
        api.CloseHandle(handle)


def start_background(cfg):
    if instance_running():
        print("ALREADY_RUNNING")
        return 0
    identity = uuid4().hex
    child = subprocess.Popen([str(Path(sys.executable).with_name("pythonw.exe")), "-IB",
                              str(Path(__file__).resolve().parents[1] / "collector_entry.py"), "run"],
                             env={**os.environ, "HUAXIA_START_ID": identity},
                             creationflags=subprocess.CREATE_NO_WINDOW,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        receipt = cfg.state / "started.json"
        try:
            if json.loads(receipt.read_bytes()) == {"start_id": identity, "pid": child.pid} and child.poll() is None:
                print("BACKGROUND_STARTED")
                return 0
        except (OSError, ValueError):
            pass
        if child.poll() is not None:
            break
        time.sleep(0.1)
    raise ValueError("BACKGROUND_START_UNCONFIRMED")


def instance_handle():
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
    api.CreateMutexW.restype = ctypes.c_void_p
    handle = api.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        raise ValueError("MUTEX_UNAVAILABLE")
    if ctypes.get_last_error() == 183:
        raise ValueError("COLLECTOR_ALREADY_RUNNING")
    return handle


def main(mode):
    if mode == "stop":
        if os.name != "nt":
            raise ValueError("WINDOWS_REQUIRED")
        signal_stop()
        print("STOP_REQUESTED")
        return 0
    cfg = config()
    sender = Sender(cfg)
    if mode == "check-config":
        print("CONFIG_OK")
        return 0
    if mode == "status":
        file = cfg.state / "status.json"
        if os.name == "nt":
            print("BACKGROUND_RUNNING" if instance_running() else "BACKGROUND_STOPPED")
        print(file.read_text(encoding="utf-8") if file.is_file() else "NO_STATUS_YET")
        return 0
    if os.name != "nt":
        raise ValueError("WINDOWS_REQUIRED")
    if mode == "start":
        return start_background(cfg)
    instance_handle()
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.CreateEventW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p)
    api.CreateEventW.restype = ctypes.c_void_p
    api.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    stop = api.CreateEventW(None, True, False, STOP_NAME)
    if not stop:
        raise ValueError("STOP_EVENT_UNAVAILABLE")
    from .discovery import inspect_client
    from .source import load_batch
    spool = Spool(cfg)
    startup = cfg.state / "started.new"
    startup.write_text(encode({"start_id": os.environ.get("HUAXIA_START_ID"), "pid": os.getpid()}), encoding="ascii")
    startup.replace(cfg.state / "started.json")
    last = ""
    last_emit = 0
    while True:
        backlog_error = None
        if spool.has_pending_data():
            try:
                spool.flush(sender)
            except Exception as exc:
                backlog_error = exc
        try:
            public, local, rows = collect(cfg, spool, inspect_client, load_batch)
        except Exception as exc:
            public = dict(client_running=None, logged_in=None, online=None, account_id=None,
                          observed_at=stamp(), capture_status="probe_failed", error_code=describe(exc))
            local, rows = {}, []
        signature = encode({k: v for k, v in public.items() if k != "observed_at"})
        try:
            if rows or signature != last or time.monotonic() - last_emit >= cfg.heartbeat:
                spool.queue(public, rows)
                last, last_emit = signature, time.monotonic()
            if backlog_error is not None:
                raise backlog_error
            spool.flush(sender)
            outstanding, = spool.db.execute("SELECT COUNT(*) FROM outbound").fetchone()
            local.update(transport="queued" if outstanding else "acknowledged", queued_batches=outstanding)
        except Exception as exc:
            local.update(transport="retry_pending", transport_error=describe(exc))
        quarantined = spool.quarantined_count()
        if quarantined > 0:
            local.update(quarantined_batches=quarantined, last_quarantine_error=spool.last_quarantine_error())
        try:
            persisted_status(cfg.state, {**public, **local, "checked_at": stamp()})
        except OSError:
            pass
        if api.WaitForSingleObject(stop, cfg.interval * 1000) == 0:
            spool.db.close()
            return 0


if __name__ == "__main__":
    sys.exit(main("run"))
