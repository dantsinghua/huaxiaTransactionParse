# SPDX-License-Identifier: GPL-3.0-only
# MSG/TLV layout based on ilyfairy/QQDatabaseReader f174b4baac5d6ba0220c34faa5041afff6ef8247,
# PCQQMessageContentParser.cs / PCQQMessageReader.cs. Strict parser and queue added.
# Image TLV tag 1 hash / tag 2 path additionally cross-checked with GPLv3
# Akegarasu/qmsg-unpacker a78a1a0c269f240a4cb7c77e2aff6d86970213f6 qqmsg/msg.go.
# GPLv3 text: docs/native-codec.md. WITHOUT ANY WARRANTY.
# SPDX-License-Identifier: GPL-3.0-only
# TXData layout adapted from ilyfairy/QQDatabaseReader f174b4baac5d6ba0220c34faa5041afff6ef8247,
# PCQQInfoDbReader.cs. Modified: strict bounds, no text repair or nickname inference.
# GPLv3 license text: docs/native-codec.md. WITHOUT ANY WARRANTY.
# Extracted 2026-12-02. Complete license in GPL-3.0.txt.
from __future__ import annotations

import hashlib
import io
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import struct


class NativeError(ValueError):
    pass


def _decode(raw: bytes) -> bytes:
    mask = (len(raw) & 255) ^ ((len(raw) >> 8) & 255)
    return bytes((~x & 255) ^ mask for x in raw)


def _field_name(raw: bytes) -> str:
    decoded = _decode(raw)
    # Real MSG TD names are UTF-16LE; existing contact fixtures also use ASCII.
    # Detect the observed wide ASCII form before trimming its trailing NULs.
    wide = len(decoded) % 2 == 0 and len(decoded) >= 2 and not any(decoded[1::2])
    name = decoded.decode('utf-16le' if wide else 'ascii').rstrip('\0')
    if not name or any(ord(c) < 32 or ord(c) > 126 for c in name):
        raise UnicodeError('invalid_td_field_name')
    return name


def td_objects(data: bytes, *, include_buffers=False):
    """Yield complete TD objects; reject damage after a recognized TD header.

    Unknown field types remain opaque. A zero-field TD object is valid, unlike
    a missing payload or an object whose declared fields are truncated.
    """
    pos, objects = 0, 0
    while (start := data.find(b"TD\x01\x01", pos)) >= 0:
        pos = start + 4
        if start + 6 > len(data):
            raise NativeError('contact_td_header_truncated')
        count = struct.unpack_from("<H", data, pos)[0]
        if count > 4096:
            raise NativeError('contact_td_field_count_invalid')
        at, fields = pos + 2, {}
        for _ in range(count):
            if at + 7 > len(data):
                raise NativeError('contact_td_field_truncated')
            kind, length = struct.unpack_from("<BH", data, at)
            at += 3
            if not 0 < length <= 4096 or at + length + 4 > len(data):
                raise NativeError('contact_td_name_length_invalid')
            try:
                name = _field_name(data[at:at + length])
            except UnicodeError:
                raise NativeError('contact_td_name_invalid') from None
            at += length
            size = struct.unpack_from("<I", data, at)[0]
            at += 4
            if size > len(data) - at or name in fields:
                raise NativeError('contact_td_value_or_duplicate_invalid')
            raw = data[at:at + size]
            at += size
            value = None
            if kind in {1, 5, 6, 7} and size == 4:
                value = struct.unpack("<I", raw)[0]
            elif kind == 8:
                if size % 2:
                    raise NativeError('contact_td_string_length_invalid')
                try:
                    value = _decode(raw).decode("utf-16le").rstrip("\0")
                    if any(ord(c) < 32 for c in value):
                        value = None
                except UnicodeError:
                    raise NativeError('contact_td_string_encoding_invalid') from None
            elif kind == 9 and include_buffers:
                value = _decode(raw)
            fields[name] = value
        objects += 1
        if objects > 100000:
            raise NativeError("contact_object_limit")
        yield fields
        pos = at


TABLE = re.compile(r"(?:buddy|group)_[0-9]+\Z")


IMAGE_MD5 = re.compile(r"[a-fA-F0-9]{32}\Z")


def _tlvs(blob: bytes):
    offset, count = 0, 0
    while offset < len(blob):
        count += 1
        if count > 4096:
            raise NativeError("message_element_limit")
        if offset + 3 > len(blob):
            raise NativeError("message_tlv_truncated")
        kind, size = struct.unpack_from("<BH", blob, offset)
        offset += 3
        if offset + size > len(blob):
            raise NativeError("message_tlv_truncated")
        yield kind, blob[offset:offset + size]
        offset += size


def image_descriptors(blob: bytes) -> list[dict]:
    if not isinstance(blob, bytes) or not blob.startswith(b"MSG\0"):
        raise NativeError("unsupported_message_payload")
    if len(blob) < 28 or len(blob) > 16 * 1024 * 1024:
        raise NativeError("message_header_invalid")
    font_size = struct.unpack_from("<H", blob, 24)[0]
    start = 28 + font_size
    if start > len(blob):
        raise NativeError("message_header_invalid")
    references = []
    for kind, value in _tlvs(blob[start:]):
        if kind not in (3, 6):
            continue
        paths, hashes, field_names, image_metadata = [], [], set(), []
        for nested, raw in _tlvs(value):
            if nested == 1:
                hashes.append(raw.hex() if len(raw) == 16 else None)
            if nested == 2:
                try:
                    paths.append(raw.decode("utf-16le").rstrip("\0"))
                except UnicodeError:
                    raise NativeError("image_reference_encoding") from None
            if nested in (0, 10):
                for obj in td_objects(raw, include_buffers=nested == 0):
                    # Record only field presence, NEVER URL/resId/rkey values.
                    field_names.update(name.lower() for name in obj)
                    if nested == 0:
                        image_metadata.append(obj)
        # On the verified Windows type6 payload, tag1 is an image GUID.
        # The content digest is the encoded kind9 buffer in the same TD object
        # as the original size/dimensions. Never infer a digest from a filename.
        explicit = [obj for obj in image_metadata if 'bufPicMd5' in obj]
        integrity_fields = {'bufPicMd5', 'dwPicInfoFileSize', 'dwPicWidth', 'dwPicHeight'}
        integrity_objects = [obj for obj in image_metadata if integrity_fields.intersection(obj)]
        if len(integrity_objects) > 1:
            raise NativeError('image_td_metadata_ambiguous')
        message_hash = hashes[0] if len(hashes) == 1 else None
        hash_source = 'message_image_tlv1_hash_matches_file_md5'
        metadata = integrity_objects[0] if integrity_objects else {}
        if explicit:
            if len(explicit) != 1:
                raise NativeError('image_td_digest_ambiguous')
            metadata = explicit[0]
            digest = metadata['bufPicMd5']
            if not isinstance(digest, bytes) or len(digest) != 16:
                raise NativeError('image_td_digest_invalid')
            message_hash = digest.hex()
            hash_source = 'message_td_bufPicMd5_matches_file_md5'
        dimensions = {}
        for source_name, output_name in (('dwPicInfoFileSize', 'file_size'),
                                         ('dwPicWidth', 'width'), ('dwPicHeight', 'height')):
            number = metadata.get(source_name)
            if source_name in metadata and (type(number) is not int or number <= 0):
                raise NativeError('image_td_dimensions_invalid')
            dimensions[output_name] = number
        # Missing/ambiguous references are retained as pending, not fake images.
        path = paths[0] if len(paths) == 1 else None
        url_in_path = path is not None and 'https://' in path.lower()
        if path is not None and not path.startswith(('UserDataImage:', 'DataImage:')):
            path = None  # Do not persist an arbitrary URL/query credential as a path.
        if path is not None:
            try:
                _relative_reference(path)
            except NativeError:
                path = None
        has_url = url_in_path or any('url' in name for name in field_names)
        has_resid = any('resid' in name for name in field_names)
        references.append({'path': path, 'message_hash': message_hash,
                           'hash_source': hash_source, **dimensions,
                           'has_url_field': has_url, 'has_resid_field': has_resid,
                           'has_size_field': any('size' in name for name in field_names),
                           'remote_status': ('remote_original_role_unverified' if has_url else
                                             'remote_resid_resolution_unverified' if has_resid else
                                             'remote_original_locator_missing')})
    return references


def message_tables(db: sqlite3.Connection) -> list[str]:
    tables = db.execute("SELECT name,sql FROM sqlite_schema WHERE type='table' LIMIT 10001").fetchall()
    if len(tables) > 10000:
        raise NativeError("schema_table_limit")
    result = []
    for table, ddl in tables:
        if not TABLE.fullmatch(table):
            continue
        if not ddl or not re.match(r"^CREATE\s+TABLE\s", ddl, re.I):
            raise NativeError("source_table_type_unsupported")
        columns = {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
        if {name.lower() for name in columns}.intersection({"rowid", "_rowid_", "oid"}):
            raise NativeError("source_rowid_shadowed")
        if not {"Time", "Rand", "SenderUin", "MsgContent", "Info"} <= columns:
            raise NativeError("unsupported_message_schema")
        db.execute(f'SELECT rowid FROM "{table}" LIMIT 0')
        result.append(table)
    if not result:
        raise NativeError("unsupported_message_schema")
    return sorted(result)


def _relative_reference(reference: str) -> Path:
    if not isinstance(reference, str) or len(reference) > 1024 or any(c in reference for c in '\0?*<>|"#'):
        raise NativeError("image_reference_invalid")
    for prefix in ("UserDataImage:", "DataImage:"):
        if reference.startswith(prefix):
            reference = reference[len(prefix):]
            break
    else:
        raise NativeError("image_namespace_unverified")
    p = PureWindowsPath(reference)
    if (p.drive or p.root or not p.parts or any(part in {".", ".."} or ":" in part
            or part.endswith((" ", ".")) for part in p.parts)):
        raise NativeError("image_reference_unsafe")
    if p.stem.lower().endswith(('_tmb', '_thumb', '_thumbnail')):
        raise NativeError('thumbnail_reference_refused')
    # A GUID/hex filename is a locator, NEVER a content digest.
    return Path(*p.parts)


def _validate_image_content(data, *, message_hash, expected_size=None, width=None, height=None):
    from PIL import Image, UnidentifiedImageError
    if not isinstance(message_hash, str) or not IMAGE_MD5.fullmatch(message_hash):
        raise NativeError('original_message_digest_unverified')
    if hashlib.md5(data, usedforsecurity=False).hexdigest() != message_hash.lower():
        raise NativeError("original_digest_mismatch")
    for number in (expected_size, width, height):
        if number is not None and (type(number) is not int or number <= 0):
            raise NativeError('original_metadata_invalid')
    if expected_size is not None and len(data) != expected_size:
        raise NativeError('original_size_mismatch')
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format not in {"PNG", "JPEG", "GIF", "WEBP", "BMP", "TIFF"}:
                raise NativeError("unsupported_image_type")
            if (width is not None and image.width != width) or (height is not None and image.height != height):
                raise NativeError('original_dimensions_mismatch')
            image.verify()
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise NativeError("image_decode_failed") from None
