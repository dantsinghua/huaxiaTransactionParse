# SPDX-License-Identifier: GPL-3.0-only
# XXTEA port of ilyfairy/QQDatabaseReader, commit
# f174b4baac5d6ba0220c34faa5041afff6ef8247, PcqqDatabaseDecryptor.cs.
# Modified 2026-11-11: Python offline candidate and fail-closed publication.
# GPLv3 text, attribution and validation limits: docs/native-codec.md.
# Distributed WITHOUT ANY WARRANTY; see the GNU General Public License.
"""Bounded legacy PCQQ candidate, not a verified Qidian codec or collector."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import sqlite3
import stat
import struct
import tempfile
import time

HEADER_SIZE = 1024
BLOCK_SIZE = 8192
MAX_PAYLOAD_BYTES = 64 * 1024 * 1024
MAX_SECONDS = 120
MAX_SCHEMA_OBJECTS = 10000
_MASK = 0xFFFFFFFF
_DELTA = 0x9E3779B9
_SQLITE_MAGIC = b"SQLite format 3\0"


class _Refused(Exception):
    """Only constant, non-sensitive reason codes may be used here."""


def _decrypt_block(block: bytes, key_words: tuple[int, ...]) -> bytes:
    if len(block) != BLOCK_SIZE:
        raise _Refused("truncated_block")
    words = list(struct.unpack("<2048I", block))
    total = ((6 + 52 // len(words)) * _DELTA) & _MASK
    y = words[0]
    while total:
        e = (total >> 2) & 3
        for p in range(len(words) - 1, -1, -1):
            z = words[p - 1]
            mix = (((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4))) ^ (
                (total ^ y) + (key_words[(p & 3) ^ e] ^ z)
            )
            y = words[p] = (words[p] - mix) & _MASK
        total = (total - _DELTA) & _MASK
    return struct.pack("<2048I", *words)


def _plain_path(path: Path, *, new: bool = False) -> Path:
    if not isinstance(path, Path):
        raise _Refused("path_must_be_path")
    path = path.absolute()
    # Inspect every component before resolving: do not follow links/junctions.
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            if new and part == path:
                continue
            raise _Refused("path_missing") from None
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise _Refused("linked_path")
        if part != path and not stat.S_ISDIR(info.st_mode):
            raise _Refused("parent_not_directory")
        if new and part == path:
            raise _Refused("destination_exists")
    return path.resolve(strict=not new)


def _no_sidecars(path: Path) -> None:
    # Even empty/stale files are refused; this module cannot resolve journals.
    for suffix in ("-wal", "-journal", "-shm"):
        try:
            path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            continue
        raise _Refused("sidecar_present")


def _identity(info: os.stat_result) -> tuple:
    # Windows Python 3.12 stat/fstat disagree on deprecated ctime semantics.
    # Birth time has matching semantics; mtime and the second ciphertext digest
    # still detect source writes. POSIX keeps its metadata-change timestamp.
    identity_time = (getattr(info, "st_birthtime_ns", None)
                     if os.name == "nt" else info.st_ctime_ns)
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            identity_time, info.st_nlink)


def _deadline(deadline: float) -> None:
    if time.monotonic() > deadline:
        raise _Refused("time_limit")


def _validate_sqlite(path: Path, size: int, deadline: float) -> dict:
    connection = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        # No extension loading, schema SQL execution, or message queries.
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("PRAGMA temp_store=MEMORY")
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 16 * 1024 * 1024)
        steps = 0

        def progress() -> int:
            nonlocal steps
            steps += 1000
            return int(steps > 10000000 or time.monotonic() > deadline)

        connection.set_progress_handler(progress, 1000)
        if connection.execute("PRAGMA quick_check(1)").fetchall() != [("ok",)]:
            raise _Refused("sqlite_quick_check_failed")
        count = 0
        for _ in connection.execute("SELECT type,name,tbl_name,rootpage,sql FROM sqlite_schema"):
            count += 1
            if count > MAX_SCHEMA_OBJECTS:
                raise _Refused("schema_limit")
        page_size = connection.execute("PRAGMA page_size").fetchone()[0]
        page_count = connection.execute("PRAGMA page_count").fetchone()[0]
        if page_count * page_size != size:
            raise _Refused("sqlite_size_mismatch")
        return {"quick_check": "ok", "schema_status": "readable",
                "schema_objects": count, "sqlite_page_size": page_size}
    finally:
        connection.close()


def decrypt_database(source: Path, destination: Path, key: bytes) -> dict:
    """Decode one caller-owned offline snapshot to a new caller-selected file.

    Returns status=decoded only after structural SQLite validation and atomic,
    non-overwriting publication. Expected failures return status=refused and a
    fixed reason, never a key, decrypted preview, schema name or exception text.
    Offline consistency and a trusted destination directory are caller duties.
    See docs/native-codec.md; no Qidian version is declared supported.
    """
    result = {"status": "refused", "codec": "legacy_pcqq_xxtea_candidate",
              "supported": False, "collection_enabled": False,
              "version_status": "unverified"}
    temporary = None
    try:
        if not isinstance(key, bytes) or len(key) != 16:
            raise _Refused("key_must_be_16_bytes")
        source = _plain_path(source)
        destination = _plain_path(destination, new=True)
        if source == destination:
            raise _Refused("source_destination_alias")
        for suffix in ("-wal", "-journal", "-shm"):
            if (destination == source.with_name(source.name + suffix)
                    or source == destination.with_name(destination.name + suffix)):
                raise _Refused("source_destination_alias")
        initial = source.stat()
        if not stat.S_ISREG(initial.st_mode):
            raise _Refused("source_not_file")
        # A hardlinked source could have journals beside an unknown alias.
        if initial.st_nlink != 1:
            raise _Refused("source_hardlinked")
        size = initial.st_size - HEADER_SIZE
        if size <= 0 or size % BLOCK_SIZE:
            raise _Refused("unsupported_layout")
        if size > MAX_PAYLOAD_BYTES:
            raise _Refused("size_limit")
        _no_sidecars(source)
        _no_sidecars(destination)
        deadline = time.monotonic() + MAX_SECONDS
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(source, flags), "rb") as input_file:
            if _identity(os.fstat(input_file.fileno())) != _identity(initial):
                raise _Refused("source_changed")
            header = input_file.read(HEADER_SIZE)
            if (len(header) != HEADER_SIZE or header[:16] != b"SQLite header 3\0"
                    or struct.unpack(">HH", header[16:20]) != (HEADER_SIZE, BLOCK_SIZE)):
                raise _Refused("unsupported_header")
            digest = hashlib.sha256(header)
            key_words = struct.unpack("<4I", key)
            fd, name = tempfile.mkstemp(prefix=".pcqq-codec-", suffix=".tmp",
                                        dir=destination.parent)
            temporary = Path(name)
            with os.fdopen(fd, "wb") as output:
                for offset in range(0, size, BLOCK_SIZE):
                    _deadline(deadline)
                    _no_sidecars(source)
                    block = input_file.read(BLOCK_SIZE)
                    digest.update(block)
                    decoded = _decrypt_block(block, key_words)
                    if offset == 0 and decoded[:16] != _SQLITE_MAGIC:
                        raise _Refused("key_or_codec_mismatch")
                    output.write(decoded)
                output.flush()
                os.fsync(output.fileno())
            validation = _validate_sqlite(temporary, size, deadline)
            # Re-read ciphertext to detect changes even with coarse timestamps.
            input_file.seek(0)
            second_digest = hashlib.sha256()
            remaining = initial.st_size
            while remaining:
                _deadline(deadline)
                block = input_file.read(min(1024 * 1024, remaining))
                if not block:
                    raise _Refused("source_changed")
                second_digest.update(block)
                remaining -= len(block)
            if (input_file.read(1) or second_digest.digest() != digest.digest()
                    or _identity(os.fstat(input_file.fileno())) != _identity(initial)
                    or _identity(source.stat()) != _identity(initial)):
                raise _Refused("source_changed")
        # Finish all source I/O before publication; a close failure must not publish.
        _no_sidecars(source)
        _no_sidecars(destination)
        _deadline(deadline)
        # link() atomically creates a NEW name, unlike replace()/POSIX rename().
        # No overwrite/copy fallback on filesystems without hardlink support.
        os.link(temporary, destination)
        try:
            temporary.unlink()
        except OSError:
            if os.path.samestat(temporary.stat(), destination.stat()):
                destination.unlink()
            raise
        temporary = None
        result.update(status="decoded", reason="validated_candidate",
                      output_bytes=size, blocks=size // BLOCK_SIZE, **validation)
    except _Refused as exc:
        result["reason"] = str(exc)
    except sqlite3.Error:
        result["reason"] = "sqlite_validation_failed"
    except (OSError, ValueError, OverflowError):
        result["reason"] = "io_or_path_error"
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                result.update(status="refused", reason="temporary_cleanup_failed")
    return result
