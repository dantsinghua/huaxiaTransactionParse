"""Load only the declared, frozen test materials. Never log row contents."""

import base64
import hashlib
import json
import re
from pathlib import Path

from score import validate_gold

MANIFEST_SHA256 = "b650a83ebe3ac9d78e8feb35cebcc983488f25a3a595ad9dbe00b1271e950f58"


class SuiteError(ValueError):
    pass


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def unique_lines(path):
    result = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        row = json.loads(line)
        key = row["case_id"]
        if not re.fullmatch(r"C[0-9]{4}", key) or key in result:
            raise SuiteError("CASE_ID_INVALID")
        result[key] = row
    return result


def load_suite(data):
    if (
        hashlib.sha256((data / "manifest.json").read_bytes()).hexdigest()
        != MANIFEST_SHA256
    ):
        raise SuiteError("MANIFEST_HASH_MISMATCH")
    manifest = read_json(data / "manifest.json")
    if manifest.get("schema_version") != "hx-preflight-data/1":
        raise SuiteError("MANIFEST_VERSION_INVALID")
    files = manifest["files"]
    required = {"cases.jsonl", "gold.jsonl", "es-fixture.json"}
    if not required <= files.keys():
        raise SuiteError("MANIFEST_INCOMPLETE")
    for name, expected in files.items():
        if name not in required and not re.fullmatch(
            r"images/[A-Za-z0-9_-]+\.png", name
        ):
            raise SuiteError("MANIFEST_PATH_INVALID")
        path = data / name
        if path.resolve() != data.resolve() / name or not path.is_file():
            raise SuiteError("MANIFEST_PATH_INVALID")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise SuiteError("MANIFEST_HASH_MISMATCH")
    cases = unique_lines(data / "cases.jsonl")
    gold = unique_lines(data / "gold.jsonl")
    if cases.keys() != gold.keys() or not cases:
        raise SuiteError("GOLD_ID_SET_MISMATCH")
    validate_gold(list(gold.values()))
    seen = {}
    used_images = set()
    totals = {"business": 0, "es": 0}
    for cid, row in cases.items():
        kind = row.get("kind")
        scope = {"message": "business", "es": "es"}.get(kind)
        if scope != gold[cid]["scope"] or scope is None:
            raise SuiteError("CASE_SCOPE_MISMATCH")
        totals[scope] += 1
        group = row["group_id"]
        if not re.fullmatch(r"G[0-9]{3,4}", group):
            raise SuiteError("GROUP_ID_INVALID")
        previous = seen.setdefault(group, [])
        if type(row["sequence"]) is not int or row["sequence"] != len(previous) + 1:
            raise SuiteError("GROUP_ORDER_INVALID")
        if kind == "message":
            msg = row["message"]
            if msg.get("message_id") != cid or msg.get("conversation_id") != group:
                raise SuiteError("CASE_WIRE_ID_MISMATCH")
            if (
                msg.get("reply_to_message_id")
                and msg["reply_to_message_id"] not in previous
            ):
                raise SuiteError("CASE_REFERENCE_INVALID")
            markers = msg.get("original_images", [])
            declared_missing = (
                row.get("category") == "missing_image"
                and not row.get("image_file")
                and markers
                == [{"status": "missing_original", "reason": "uat_declared_missing"}]
            )
            if markers and not declared_missing:
                raise SuiteError("UNDECLARED_ATTACHMENT")
            image = row.get("image_file")
            if image:
                if (
                    not image.startswith("images/")
                    or not files.get(image)
                    or row.get("image_sha256") != files[image]
                ):
                    raise SuiteError("IMAGE_HASH_MISMATCH")
                used_images.add(image)
        elif not isinstance(row.get("query"), dict):
            raise SuiteError("ES_QUERY_INVALID")
        previous.append(cid)
    if used_images != files.keys() - required:
        raise SuiteError("UNUSED_IMAGE")
    counts = manifest["counts"]
    if counts["total"] != len(cases) or any(counts[k] != v for k, v in totals.items()):
        raise SuiteError("MANIFEST_COUNT_MISMATCH")
    fixture = read_json(data / "es-fixture.json")
    if (
        not isinstance(fixture, list)
        or not fixture
        or len({x["entity_id"] for x in fixture}) != len(fixture)
    ):
        raise SuiteError("ES_FIXTURE_INVALID")
    return list(cases.values()), list(gold.values()), fixture, manifest


def message_for(row, namespace, data):
    message = row["message"].copy()
    for k in ("message_id", "conversation_id", "reply_to_message_id"):
        if message.get(k):
            message[k] = namespace + "-" + message[k]
    if row.get("image_file"):
        raw = (data / row["image_file"]).read_bytes()
        if hashlib.sha256(raw).hexdigest() != row["image_sha256"]:
            raise SuiteError("IMAGE_HASH_MISMATCH")
        message["original_images"] = [
            {
                "status": "available",
                "size_bytes": len(raw),
                "sha256": row["image_sha256"],
                "data_base64": base64.b64encode(raw).decode("ascii"),
            }
        ]
    return message
