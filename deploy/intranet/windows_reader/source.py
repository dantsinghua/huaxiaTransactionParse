"""Read a named account's SQLite source or an explicitly supplied offline snapshot."""

import base64
import csv
import hashlib
import heapq
import os
from contextlib import closing, contextmanager
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
from tempfile import TemporaryDirectory
import time

from .native import elements, messages

MAX_ROWS = 200
MAX_IMAGE_BYTES = 32 * 1024 * 1024
MAX_PAGE_IMAGES = MAX_IMAGE_BYTES
MAX_SQLITE_ROW = 20 * 1024 * 1024
TABLE = re.compile(r"(?:buddy|group)_[1-9][0-9]*\Z")


def _regular_path(path, *, directory=False):
    path = Path(path)
    if (not path.is_absolute() or ".." in path.parts or path.anchor.startswith(("\\\\", "//")) or
            (os.name == "nt" and any(":" in name or Path(name).is_reserved() for name in path.parts[1:]))):
        raise ValueError("SOURCE_PATH_INVALID")
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("SOURCE_LINK_REFUSED")
        if part != path and not stat.S_ISDIR(info.st_mode):
            raise ValueError("SOURCE_PATH_INVALID")
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("SOURCE_DIRECTORY_REQUIRED")
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("SOURCE_REGULAR_FILE_REQUIRED")
    return path


@contextmanager
def _private_directory():
    base = None
    if os.name == "nt":
        base = _regular_path(Path(os.environ["LOCALAPPDATA"]) / "Temp", directory=True)
    with TemporaryDirectory(prefix="huaxia-qidian-", dir=base) as name:
        if os.name == "nt":
            system32 = Path(os.environ["SystemRoot"]) / "System32"
            identity = subprocess.run([str(system32 / "whoami.exe"), "/user", "/fo", "csv", "/nh"],
                                      capture_output=True, check=True, timeout=10)
            sid = next(csv.reader([identity.stdout.decode("ascii", errors="replace").strip()]))[-1]
            if not re.fullmatch(r"S-1-(?:[0-9]+-)+[0-9]+", sid):
                raise ValueError("PRIVATE_DIRECTORY_IDENTITY_INVALID")
            subprocess.run([str(system32 / "icacls.exe"), name, "/inheritance:r", "/grant:r",
                            f"*{sid}:(OI)(CI)F"], capture_output=True, check=True, timeout=10)
        else:
            os.chmod(name, 0o700)
        yield Path(name)


@contextmanager
def _snapshot_read_lock(path):
    """Hold a deny-write handle while decoding an operator-provided offline snapshot."""
    if os.name != "nt":
        yield
        return
    import ctypes
    from ctypes import wintypes as w
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
    kernel.CreateFileW.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    handle = kernel.CreateFileW(str(path), 0x80000000, 1, None, 3, 0x80, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise ValueError("ENCRYPTED_SOURCE_REQUIRES_QUIESCENT_SNAPSHOT")
    try:
        yield
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def _source_connection(settings, path):
    with path.open("rb") as stream:
        header = stream.read(100)
    if header[:16] == b"SQLite format 3\0":
        present = set()
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = path.with_name(path.name + suffix)
            try:
                _regular_path(sidecar)
                present.add(suffix)
            except FileNotFoundError:
                pass
        if header[18:20] == b"\x02\x02" and not {"-wal", "-shm"}.issubset(present):
            if os.environ.get("QIDIAN_SOURCE_MODE", "live").strip().lower() != "snapshot" or present:
                raise ValueError("WAL_READONLY_SIDECARS_REQUIRED")
            # A closed, fully checkpointed WAL snapshot has no sidecars. Avoid creating them.
            with _snapshot_read_lock(path), closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                yield db
            return
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            yield db
        return
    if header[:16] != b"SQLite header 3\0":
        raise ValueError("SOURCE_FORMAT_UNSUPPORTED")
    if not getattr(settings, "key_file", None):
        raise ValueError("ENCRYPTED_SNAPSHOT_REQUIRES_PROVIDED_KEY_OR_PLAINTEXT_EXPORT")
    if os.environ.get("QIDIAN_SOURCE_MODE", "live").strip().lower() != "snapshot":
        # The legacy format exposes no documented committed read transaction to this reader.
        # Never acquire a deny-write handle on the trader's live encrypted database.
        raise ValueError("LIVE_ENCRYPTED_DB_REQUIRES_COMMITTED_EXPORT")
    key_path = _regular_path(settings.key_file)
    with key_path.open("rb") as stream:
        key = stream.read(17)
    if len(key) != 16:
        raise ValueError("SNAPSHOT_KEY_LENGTH_INVALID")
    from .native.pcqq_codec import decrypt_database
    with _private_directory() as directory:
        decoded = directory / "snapshot.sqlite"
        with _snapshot_read_lock(path):
            result = decrypt_database(path, decoded, key)
        del key
        if result["status"] != "decoded":
            raise ValueError("ENCRYPTED_SNAPSHOT_REFUSED_" + result.get("reason", "UNKNOWN").upper())
        with closing(sqlite3.connect(decoded.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            yield db


def _images(account, descriptors):
    if len(descriptors) > 16:
        raise ValueError("SOURCE_IMAGE_COUNT_LIMIT")
    result = []
    total = 0
    for descriptor in descriptors:
        try:
            if not descriptor.get("path"):
                raise elements.NativeError("original_locator_missing")
            relative = elements._relative_reference(descriptor["path"])
            if any(part.is_reserved() for part in (Path(name) for name in relative.parts)) and os.name == "nt":
                raise elements.NativeError("original_locator_invalid")
            source = _regular_path(account / "Image" / relative)
            expected = source.lstat()
            with source.open("rb") as stream:
                before = os.fstat(stream.fileno())
                if (before.st_dev, before.st_ino) != (expected.st_dev, expected.st_ino):
                    raise elements.NativeError("original_file_changed")
                if before.st_nlink != 1 or not 0 < before.st_size <= MAX_IMAGE_BYTES:
                    raise elements.NativeError("original_size_or_link_invalid")
                if total + before.st_size > MAX_PAGE_IMAGES:
                    raise OverflowError("SOURCE_MESSAGE_IMAGE_BYTES_LIMIT")
                data = stream.read(before.st_size + 1)
                after = os.fstat(stream.fileno())
            if (len(data) != before.st_size or before.st_size != after.st_size or
                    before.st_mtime_ns != after.st_mtime_ns):
                raise elements.NativeError("original_file_changed")
            elements._validate_image_content(data, message_hash=descriptor.get("message_hash"),
                                            expected_size=descriptor.get("file_size"),
                                            width=descriptor.get("width"), height=descriptor.get("height"))
            result.append(dict(status="available", size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(),
                               data_base64=base64.b64encode(data).decode("ascii")))
            total += len(data)
        except (elements.NativeError, ValueError, OSError, SyntaxError) as error:
            reason = str(error) if isinstance(error, elements.NativeError) else "original_unavailable"
            result.append(dict(status="missing_original", reason=reason))
    return result


def _wire(row):
    source = row["source_evidence"]
    message = dict(message_id=row["message_id"], source_account_id=row["source_account_id"],
                   conversation_id=row["conversation_id"], sender_id=row["sender_id"],
                   message_direction=row["direction"], message_time=row["sent_at"], raw_text=row["text"],
                   source_sequence=source["rowid"], content_type=row["message_type"],
                   source_text_complete=row["decode_status"] == "decoded", conversation_type=row["conversation_type"],
                   source="qidian_native", source_evidence=source, original_images=row["images"])
    for field in ("reply_reference", "reply_to_message_id"):
        if field in row:
            message[field] = row[field]
    return message


def _read_row(db, table, rowid):
    row = db.execute(f'SELECT rowid,Time,Rand,SenderUin,MsgContent,Info FROM "{table}" WHERE rowid=?',
                     (rowid,)).fetchone()
    if not row:
        raise ValueError("SOURCE_CHECKPOINT_ROW_MISSING")
    return row


def load_batch(settings, watermarks, limit, *, anchors=None):
    """Merge per-table rowid prefixes. Never checkpoint a row that was skipped.

    'anchors' may carry the message_id saved alongside each previous rowid.
    A source reset requires operator reconciliation, even when the rowid is reused.
    """
    if type(limit) is not int or not 1 <= limit <= MAX_ROWS:
        raise ValueError("SOURCE_PAGE_LIMIT_INVALID")
    anchors = {} if anchors is None else anchors
    if (not isinstance(watermarks, dict) or not isinstance(anchors, dict) or not anchors.keys() <= watermarks.keys()
            or any(not isinstance(t, str) or not TABLE.fullmatch(t) or type(r) is not int
                   or not 0 <= r < 2**63 for t, r in watermarks.items())
            or any(not isinstance(value, str) or not value for value in anchors.values())):
        raise ValueError("SOURCE_WATERMARK_INVALID")
    account = _regular_path(settings.account_dir, directory=True)
    account_id = messages._account_id(account)
    path = _regular_path(settings.db)
    if not path.is_relative_to(account):
        raise ValueError("SOURCE_ACCOUNT_PATH_MISMATCH")
    with _source_connection(settings, path) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_SQLITE_ROW)
        db.execute("BEGIN")
        # Reject views/virtual tables and shadowed SQLite rowid aliases.
        tables = [t for t in elements.message_tables(db) if TABLE.fullmatch(t)]
        if not tables or not set(watermarks).issubset(tables):
            raise ValueError("SOURCE_CHECKPOINT_TABLE_MISSING")
        heap = []
        for table in tables:
            checkpoint = watermarks.get(table, 0)
            if checkpoint:
                if table in anchors:
                    previous = _read_row(db, table, checkpoint)
                    if messages._row_message_id(account_id, table, previous) != anchors[table]:
                        raise ValueError("SOURCE_CHECKPOINT_IDENTITY_CHANGED")
                elif not db.execute(f'SELECT 1 FROM "{table}" WHERE rowid=?', (checkpoint,)).fetchone():
                    raise ValueError("SOURCE_CHECKPOINT_ROW_MISSING")
            head = db.execute(f'SELECT Time,rowid FROM "{table}" WHERE rowid>? ORDER BY rowid LIMIT 1',
                              (checkpoint,)).fetchone()
            if head:
                if type(head[0]) is not int:
                    raise ValueError("SOURCE_TIMESTAMP_INVALID")
                heapq.heappush(heap, (head[0], table, head[1]))
        page, total = [], 0
        now = int(time.time())
        while heap and len(page) < limit:
            _, table, rowid = heapq.heappop(heap)
            row = _read_row(db, table, rowid)
            normalized = messages.normalize_row(account, table, row, _images, captured_at=now, historical=False)
            if len(normalized["text"]) > 16000:
                raise ValueError("SOURCE_MESSAGE_TEXT_LIMIT")
            # The reference resolver only needs addressing, source evidence and reference metadata.
            for field in ("segments", "element_classifications", "partial_reasons"):
                normalized.pop(field, None)
            size = sum(item.get("size_bytes", 0) for item in normalized["images"])
            if page and (total + size > MAX_PAGE_IMAGES):
                break
            page.append(normalized)
            total += size
            head = db.execute(f'SELECT Time,rowid FROM "{table}" WHERE rowid>? ORDER BY rowid LIMIT 1',
                              (rowid,)).fetchone()
            if head:
                if type(head[0]) is not int:
                    raise ValueError("SOURCE_TIMESTAMP_INVALID")
                heapq.heappush(heap, (head[0], table, head[1]))
        messages._resolve_references(db, page)
        return [(m["source_evidence"]["table"], m["source_evidence"]["rowid"], _wire(m)) for m in page]
