#!/usr/bin/env python3
"""Build independent context fixtures, using only source cells and manual labels.

No production imports, parser/model calls, old gold, network, or answer lookup.
--check rebuilds in memory and fails if committed fixture bytes have drifted.
"""
from __future__ import annotations

import argparse
from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "datasets/context"
SHEETS = {"询价结果-正回购": "positive", "询价结果-逆回购": "reverse"}
FIELDS = ("our_account_raw", "funding_direction", "huaxia_repo_direction", "tenor",
          "amount_wan", "rate_pct", "counterparty_account_raw")
STATUSES = {"draft", "needs_clarification", "confirmed", "cancelled"}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(obj):
    return (json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode()


def jsonl(rows):
    return ("".join(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n"
                    for row in rows)).encode()


def excel_time(serial):
    # Excel 1900 date system; source has no timezone. Explicit fixture assumption.
    seconds = int((Decimal(serial) * 86400).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return (datetime(1899, 12, 30, tzinfo=timezone(timedelta(hours=8)))
            + timedelta(seconds=seconds)).isoformat()


def collect_originals(extract, metadata):
    display = {(m["source_sheet"], m["source_cell"]): m
               for m in metadata["display_metadata"]}
    result = []
    for sheet in extract:
        name = sheet["sheet"]["name"]
        if name not in SHEETS:
            continue
        current = None
        for row in sheet["rows"]:
            cells = {re.sub(r"\d+$", "", c["cell"]): c for c in row["cells"]}
            values = {key: cell["value"] for key, cell in cells.items()}
            label = str(values.get("A", ""))
            if re.fullmatch(r"case\d+", label):
                cid = f"original_{SHEETS[name]}_{label}"
                conversation = "fixture-" + digest(cid.encode())[:16]
                current = {
                    "case_id": cid, "conversation_id": conversation,
                    "source": {"kind": "original_excel", "extract": "datasets/source-extract.json",
                               "sheet": name, "case_label": label, "case_header_cell": cells["A"]["cell"],
                               "conversation_id_basis": "fixture_route_only_not_semantic_answer_key",
                               "time_basis": "Excel_1900_serial_rounded_to_second_assumed_Asia/Shanghai",
                               "source_examples": []},
                    "messages": [], "expected_final": [], "checkpoints": [],
                    "annotation_status": "pending_business_review", "expectation_available": False,
                    "review_notes": ["已保留完整原始序列；尚未独立逐字段标注，不进入评分分母。"],
                }
                result.append(current)
            if values.get("L") and values["L"] != "识别效果示例" and current:
                current["source"]["source_examples"].append(
                    {"cell": cells["L"]["cell"], "raw_text": values["L"],
                     "usage": "reference_only_never_message_or_early_checkpoint_evidence"})
            if values.get("B") not in ("发送", "接收") or values.get("K") is None:
                continue
            if current is None:
                raise ValueError(f"Message outside case: {name}!{cells['K']['cell']}")
            cell = cells["K"]["cell"]
            raw = str(values["K"])
            fmt = display[(name, cell)]
            text = raw
            if fmt["type"] == "n" and "%" in fmt["format"]:
                match = re.fullmatch(r"0(?:\.(0+))?%", fmt["format"])
                if not match:
                    raise ValueError(f"Unsupported display format: {name}!{cell}")
                text = format(Decimal(raw) * 100, f".{len(match.group(1) or '')}f") + "%"
            direction = "sent" if values["B"] == "发送" else "received"
            current["messages"].append({
                "message_id": f"src-{SHEETS[name]}-{cell}",
                "conversation_id": current["conversation_id"],
                "source_account_id": str(values["C"]),
                "sender_id": str(values["C"] if direction == "sent" else values["G"]),
                "message_direction": direction, "message_time": excel_time(str(values["J"])),
                "raw_text": text,
                "source": {"sheet": name, "cell": cell, "row": int(row["row"]),
                           "role_cell": cells["B"]["cell"], "role_raw": values["B"],
                           "time_cell": cells["J"]["cell"], "time_raw": str(values["J"]),
                           "stored_value": raw, "number_format": fmt["format"],
                           "display_format_applied": text != raw,
                           "original_cells": {c["cell"]: c["value"] for k, c in cells.items()
                                              if k in "ABCDEFGHIJK"}},
                "image_available": False,
                "contains_image_placeholder": "[/pic/" in text,
            })
    counts = Counter(c["source"]["sheet"] for c in result)
    if counts != {"询价结果-正回购": 13, "询价结果-逆回购": 33}:
        raise ValueError(f"Unexpected case coverage: {counts}")
    if sum(len(c["messages"]) for c in result) != 848:
        raise ValueError("Expected 848 original messages")
    return result


def new_record(inquiry_id):
    return {"inquiry_id": inquiry_id, **{f: None for f in FIELDS}, "status": "draft",
            "field_sources": {f: [] for f in (*FIELDS, "status")},
            "field_uncertainty": {f: "当前前缀未提供足够依据。" for f in (*FIELDS, "status")}}


def apply_annotation(case, spec):
    """Expand manually authored transitions; never derive labels from message text."""
    case = deepcopy(case)
    refs = {m["source"]["cell"] if case["source"]["kind"] == "original_excel"
            else m["fixture_ref"]: m["message_id"] for m in case["messages"]}
    state = {}
    checkpoints = []
    for message in case["messages"]:
        ref = message["source"]["cell"] if case["source"]["kind"] == "original_excel" else message["fixture_ref"]
        event = spec["transitions"].get(ref, {})
        for inquiry_id in event.get("remove", []):
            del state[inquiry_id]
        for inquiry_id, patch in event.get("records", {}).items():
            record = state.setdefault(inquiry_id, new_record(inquiry_id))
            for field, (value, evidence, uncertainty) in patch.items():
                record[field] = value
                record["field_sources"][field] = [refs[x] for x in evidence]
                record["field_uncertainty"][field] = uncertainty
        checkpoints.append({"after_message_id": message["message_id"],
                            "expected": deepcopy(list(state.values())),
                            "note": event.get("note", "未标注有效字段变化；保留此前各笔要素。")})
    unknown = set(spec["transitions"]) - set(refs)
    if unknown:
        raise ValueError(f"Unknown transition references: {unknown}")
    case.update(expected_final=deepcopy(list(state.values())), checkpoints=checkpoints,
                annotation_status="independently_authored", expectation_available=True,
                tags=spec["tags"], review_notes=spec.get("review_notes", []),
                confirmation_scope="parsed_terms_not_executed_trade")
    if "replay" in spec:
        seen = set()
        latest = []
        deliveries = []
        for i, r in enumerate(spec["replay"]):
            if r not in seen:
                latest = checkpoints[list(refs).index(r)]["expected"]
                seen.add(r)
            deliveries.append({"delivery_index": i + 1, "message_id": refs[r], "expected": deepcopy(latest)})
        case["delivery_replay"] = deliveries
    return case


def validate_case(case):
    ids = [m["message_id"] for m in case["messages"]]
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate canonical message ID; use delivery_replay for repeated deliveries")
    positions = {mid: i for i, mid in enumerate(ids)}
    for message in case["messages"]:
        for field in ("message_id", "conversation_id", "source_account_id", "sender_id", "message_time", "raw_text"):
            if not isinstance(message[field], str) or not message[field]:
                raise ValueError(f"Missing message field {field}")
        if message["message_direction"] not in ("sent", "received"):
            raise ValueError("Invalid message direction")
        if message["conversation_id"] != case["conversation_id"]:
            raise ValueError("Mismatched fixture conversation")
        if datetime.fromisoformat(message["message_time"]).utcoffset() is None:
            raise ValueError("Timestamp must have explicit timezone")
    if not case["expectation_available"]:
        if case["expected_final"] or case["checkpoints"]:
            raise ValueError("Pending source inventory must not masquerade as scored labels")
        return
    if [c["after_message_id"] for c in case["checkpoints"]] != ids:
        raise ValueError("Every message prefix needs one checkpoint")
    for checkpoint in case["checkpoints"]:
        prefix = positions[checkpoint["after_message_id"]]
        inquiry_ids = [r["inquiry_id"] for r in checkpoint["expected"]]
        if len(inquiry_ids) != len(set(inquiry_ids)):
            raise ValueError("Duplicate inquiry ID")
        for record in checkpoint["expected"]:
            if record["status"] not in STATUSES:
                raise ValueError("Invalid status")
            for field in (*FIELDS, "status"):
                if field not in record or field not in record["field_uncertainty"]:
                    raise ValueError(f"Missing field or uncertainty: {field}")
                refs = record["field_sources"][field]
                if record[field] is not None and not refs:
                    raise ValueError(f"Value without evidence: {field}")
                if record[field] is None and not record["field_uncertainty"][field]:
                    raise ValueError(f"Unknown value without explanation: {field}")
                if any(r not in positions or positions[r] > prefix for r in refs):
                    raise ValueError(f"Future or missing evidence: {field}")
            direction = record["funding_direction"]
            if direction not in (None, "借", "出"):
                raise ValueError("Direction must be local-side 借/出")
            expected_repo = {None: None, "借": "正回购", "出": "逆回购"}[direction]
            if record["huaxia_repo_direction"] != expected_repo:
                raise ValueError("Local-side repo direction mismatch")
            for field in ("amount_wan", "rate_pct"):
                if record[field] is not None and (isinstance(record[field], bool)
                                                 or not isinstance(record[field], (int, float))
                                                 or record[field] <= 0):
                    raise ValueError(f"Invalid numeric field: {field}")
            if record["status"] == "confirmed":
                required = ["our_account_raw", "funding_direction", "tenor", "amount_wan", "rate_pct"]
                if direction == "借":
                    required.append("counterparty_account_raw")
                if any(record[f] is None or record["field_uncertainty"][f] is not None for f in required):
                    raise ValueError("Confirmed requires complete, unambiguous required fields")
    if case["expected_final"] != case["checkpoints"][-1]["expected"]:
        raise ValueError("Final result differs from last checkpoint")
    # Re-delivery must not roll back to the historical snapshot of an old message.
    seen = set()
    last = []
    next_index = 0
    by_id = {c["after_message_id"]: c["expected"] for c in case["checkpoints"]}
    for delivery in case.get("delivery_replay", []):
        mid = delivery["message_id"]
        if mid not in seen:
            if mid != ids[next_index]:
                raise ValueError("Replay introduces unseen messages out of canonical order")
            next_index += 1
            seen.add(mid)
            last = by_id[mid]
        if delivery["expected"] != last:
            raise ValueError("Re-delivery mutated or rolled back state")


def build():
    extract_path = ROOT / "datasets/source-extract.json"
    metadata_path = ROOT / "datasets/source-workbook-metadata.json"
    extract_bytes = extract_path.read_bytes()
    metadata = json.loads(metadata_path.read_bytes())
    if digest(extract_bytes) != metadata["source_extract_sha256"]:
        raise ValueError("Source extract differs from display metadata fingerprint")
    contract_path = ROOT / "schemas/context-contract.json"
    contract = json.loads(contract_path.read_bytes())
    if contract["confirmation_policy"] != "complete_evidence_backed_terms" or set(contract["statuses"]) != STATUSES:
        raise ValueError("Contract changed; manual review required")
    originals = collect_originals(json.loads(extract_bytes), metadata)
    namespace = {"__file__": str(OUT / "annotations.py")}
    exec(compile((OUT / "annotations.py").read_text(encoding="utf-8"), namespace["__file__"], "exec"), namespace)
    specs, synthetic, pending_notes = namespace["annotations"]()
    cases = []
    for source_case in originals:
        key = source_case["case_id"]
        if key in specs:
            case = apply_annotation(source_case, specs[key])
            cases.append(case)
            source_case.update(annotation_status="annotated_in_cases_jsonl",
                               review_notes=["完整消息和预期见cases.jsonl同case_id；本清单不参与评分。"])
        elif key in pending_notes:
            source_case["review_notes"] = pending_notes[key]
    if set(specs) - {c["case_id"] for c in originals}:
        raise ValueError("Manual annotation references unknown original case")
    for case, spec in synthetic:
        cases.append(apply_annotation(case, spec))
    for case in originals + cases:
        validate_case(case)
    if len({c["case_id"] for c in cases}) != len(cases):
        raise ValueError("Repeated scored case ID")
    pending = [c for c in originals if c["annotation_status"] == "pending_business_review"]
    report = {
        "schema_version": "context-dataset-1.0", "original_cases_total": len(originals),
        "original_messages_total": sum(len(c["messages"]) for c in originals),
        "original_cases_annotated": len(specs), "original_cases_pending_business_review": len(pending),
        "synthetic_cases": len(synthetic), "scored_cases": len(cases),
        "scored_messages": sum(len(c["messages"]) for c in cases),
        "checkpoints": sum(len(c["checkpoints"]) for c in cases),
        "scenario_tags": dict(sorted(Counter(t for c in cases for t in c["tags"]).items())),
        "builder_validation": "passed", "product_model_run": "not_executed",
        "accuracy": None, "old_single_message_491_result_reused": False,
        "independent_business_acceptance": "not_executed",
        "confirmation_scope": "parsed_terms_not_executed_trade",
        "pending_cases": [{"case_id": c["case_id"], "reason": c["review_notes"]} for c in pending],
    }
    payloads = {"source-inventory.jsonl": jsonl(originals), "cases.jsonl": jsonl(cases),
                "validation-report.json": encode(report)}
    manifest = {
        "schema_version": "context-dataset-1.0", "source_extract_sha256": digest(extract_bytes),
        "source_workbook_sha256": metadata["source_workbook_sha256"],
        "display_metadata_sha256": digest(metadata_path.read_bytes()),
        "contract_sha256": digest(contract_path.read_bytes()),
        "builder_sha256": digest(Path(__file__).read_bytes()),
        "manual_annotations_sha256": digest((OUT / "annotations.py").read_bytes()),
        "artifacts": {name: digest(data) for name, data in payloads.items()},
        "answer_authoring": "independent_manual_transitions_no_system_under_test",
        "routing": "conversation_id_is_test_only_never_an_answer_key_or_prompt_hint",
    }
    payloads["manifest.json"] = encode(manifest)
    return payloads, report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Compare rebuilt bytes without writing")
    args = parser.parse_args()
    payloads, report = build()
    for name, data in payloads.items():
        target = OUT / name
        if args.check:
            if not target.exists() or target.read_bytes() != data:
                raise SystemExit(f"STALE: {target}")
        else:
            target.write_bytes(data)
    print(json.dumps({k: report[k] for k in ("original_cases_total", "original_cases_annotated",
                                           "original_cases_pending_business_review", "synthetic_cases",
                                           "scored_cases", "checkpoints", "product_model_run")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
