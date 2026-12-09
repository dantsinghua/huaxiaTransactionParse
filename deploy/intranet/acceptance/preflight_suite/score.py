"""Score frozen, independently specified JSON assertions. Never export source or result text."""
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile

SCOPES = ("business", "es")
CASE_ID = re.compile(r"C[0-9]{4,8}\Z")
PART = re.compile(r"(?:^|\.)([a-z_][a-z_0-9]*)|\[(0|[1-9][0-9]{0,3})\]")
# Only static public-contract field names can reach a failure report. In particular,
# arbitrary map keys (which might be a sender, message ID or quoted text) cannot.
FIELDS = frozenset("""
    processing_status status issues state_version version direction message_direction
    current_results final_results quote_results changes collateral_results business_records
    amendment_results message_analysis fields candidate_fields quote_id inquiry_id intent
    message_intents intents event_type kind type review_status verification_status
    extraction_status evidence_complete source_text_complete changed_fields field old new
    missing_fields question_field funding_direction huaxia_repo_direction tenor rate_pct amount_wan min_ticket_wan
    institution institution_name product product_name account account_name bond bond_code
    trader trader_name target_quote_id target_resolution candidate_only applied_to_candidate
    operations operation value unit old_value new_value delta condition_evaluation_required
    quote_details collateral_review security verdict reason rule_ids match_stage matched_on
    matches entity_type entity_id standard_name entity_version start end score truncated
    protocol score_semantics source current_message received sent
""".split())
OPS = frozenset(("eq", "length", "contains", "absent"))
ERRORS = frozenset("""
    DEPENDENCY_FAILED RECEIVER_REJECTED ACK_MISMATCH RESULT_TIMEOUT PROCESSING_FAILED
    ES_LOOKUP_FAILED ENV_NOT_READY TRANSPORT_ERROR RESULT_INVALID EXECUTION_ERROR
    NOT_EXECUTED DIFY_RUNTIME_FAILED PARSE_TIMEOUT MYSQL_RESULT_INCONSISTENT
    RECEIVER_ACK_MISMATCH RECEIVER_HTTP_ERROR ES_LOOKUP_INVALID
""".split())
MISSING = object()
WRONG_CONTAINER = object()
CSV_FIELDS = ("case_id", "scope", "status", "path", "operation", "error_type",
              "expected_sha256", "actual_sha256")


class ScoreError(ValueError):
    """A fixed error code without untrusted field names or values."""


def _parts(path):
    if path == "$":
        return ()
    if not isinstance(path, str) or len(path) > 220 or not path or path.startswith("."):
        raise ScoreError("GOLD_PATH_INVALID")
    end = 0
    parts = []
    for match in PART.finditer(path):
        if match.start() != end or end == 0 and match[1] is None:
            raise ScoreError("GOLD_PATH_INVALID")
        if match[1] is not None and match[1] not in FIELDS:
            raise ScoreError("GOLD_PATH_NOT_ALLOWED")
        parts.append(match[1] if match[1] is not None else int(match[2]))
        end = match.end()
    if end != len(path) or not parts:
        raise ScoreError("GOLD_PATH_INVALID")
    return tuple(parts)


def _wire(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False,
                      separators=(",", ":")).encode("ascii")


def validate_gold(gold):
    """Validate prior to any service call. Returns the set of opaque case IDs."""
    if not isinstance(gold, (list, tuple)) or not gold:
        raise ScoreError("GOLD_EMPTY")
    ids = set()
    for row in gold:
        if not isinstance(row, dict):
            raise ScoreError("GOLD_INVALID")
        cid, scope, assertions = row.get("case_id"), row.get("scope"), row.get("assertions")
        if not isinstance(cid, str) or not CASE_ID.fullmatch(cid) or cid in ids:
            raise ScoreError("GOLD_CASE_ID_INVALID")
        ids.add(cid)
        if scope not in SCOPES or not isinstance(assertions, list) or not assertions:
            raise ScoreError("GOLD_ASSERTIONS_REQUIRED")
        seen = set()
        for a in assertions:
            if not isinstance(a, dict) or not isinstance(a.get("op"), str) or a["op"] not in OPS:
                raise ScoreError("GOLD_OPERATION_INVALID")
            path = a.get("path")
            tokens = _parts(path)
            op = a["op"]
            if op == "absent":
                if not tokens or "value" in a:
                    raise ScoreError("GOLD_ABSENCE_INVALID")
            elif "value" not in a:
                raise ScoreError("GOLD_EXPECTATION_REQUIRED")
            if op == "length" and (type(a["value"]) is not int or a["value"] < 0):
                raise ScoreError("GOLD_LENGTH_INVALID")
            if op == "contains" and isinstance(a["value"], dict) and not a["value"]:
                raise ScoreError("GOLD_EMPTY_SUBSET")
            try:
                key = (path, op, _wire(a.get("value")))
            except (TypeError, ValueError, RecursionError):
                raise ScoreError("GOLD_VALUE_INVALID") from None
            if key in seen:
                raise ScoreError("GOLD_DUPLICATE_ASSERTION")
            seen.add(key)
    return ids


def _lookup(value, parts):
    for key in parts:
        if isinstance(key, int):
            if type(value) is not list:
                return WRONG_CONTAINER
            if key >= len(value):
                return MISSING
        else:
            if type(value) is not dict:
                return WRONG_CONTAINER
            if key not in value:
                return MISSING
        value = value[key]
    return value


def _equal(observed, expected, *, subset=False):
    if type(expected) in (float, int) and type(observed) in (float, int):
        return observed == expected
    if type(observed) is not type(expected):
        return False
    if isinstance(expected, dict):
        if not subset and observed.keys() != expected.keys():
            return False
        return all(k in observed and _equal(observed[k], v, subset=subset) for k, v in expected.items())
    if isinstance(expected, list):
        return len(observed) == len(expected) and all(_equal(x, y, subset=subset) for x, y in zip(observed, expected))
    return observed == expected


def _hash(value):
    if value is MISSING or value is WRONG_CONTAINER:
        return ""
    return hashlib.sha256(_wire(value)).hexdigest()


def _assertion(actual, check):
    parts, op = _parts(check["path"]), check["op"]
    expected = check.get("value", MISSING)
    observed = _lookup(actual, parts)
    if op == "absent" and observed is MISSING:
        # A missing parent cannot prove the intended leaf is absent.
        parent = _lookup(actual, parts[:-1])
        if isinstance(parent, list if isinstance(parts[-1], int) else dict):
            return None
    if observed is MISSING:
        why = "MISSING_FIELD"
    elif observed is WRONG_CONTAINER:
        why = "TYPE_MISMATCH"
    elif op == "absent":
        why = "UNEXPECTED_FIELD"
    elif op == "length":
        if not isinstance(observed, (list, dict, str)):
            why = "TYPE_MISMATCH"
        else:
            observed = len(observed)
            if observed == expected:
                return None
            why = "LENGTH_MISMATCH"
    elif op == "contains":
        if not isinstance(observed, list):
            why = "TYPE_MISMATCH"
        elif any(_equal(item, expected, subset=True) for item in observed):
            return None
        else:
            why = "MEMBER_MISSING"
    else:
        if _equal(observed, expected):
            return None
        both_numbers = type(expected) in (int, float) and type(observed) in (int, float)
        why = "VALUE_MISMATCH" if both_numbers or type(observed) is type(expected) else "TYPE_MISMATCH"
    return why, _hash(expected), _hash(observed)


def _counts():
    return dict(planned=0, executed=0, passed=0, mismatched=0, errors=0, not_run=0,
                assertions_planned=0, assertions_executed_cases=0, assertions_matched=0)


def _metrics(counts, gates_passed):
    def pct(n, d):
        return round(100 * n / d, 4) if gates_passed and counts["executed"] > 0 and d else None

    if not counts["planned"]:
        status = "NOT_APPLICABLE"
    elif not gates_passed:
        status = "BLOCKED"
    else:
        status = "PASS" if counts["passed"] == counts["planned"] else "NONPASS"
    return dict(counts, status=status, failed=counts["mismatched"] + counts["errors"],
                execution_coverage_pct=round(100 * counts["executed"] / counts["planned"], 4) if counts["planned"] else None,
                case_accuracy_pct=pct(counts["passed"], counts["planned"]),
                executed_case_accuracy_pct=pct(counts["passed"], counts["executed"]),
                field_accuracy_pct=pct(counts["assertions_matched"], counts["assertions_planned"]),
                executed_field_accuracy_pct=pct(counts["assertions_matched"], counts["assertions_executed_cases"]))


def _reason(value, fallback):
    return value if isinstance(value, str) and value in ERRORS else fallback


def evaluate(gold, observations, *, gates_passed, include_scopes=None):
    """Score an attempted response or a fixed error for each selected case."""
    ids = validate_gold(gold)
    if type(gates_passed) is not bool or not isinstance(observations, dict):
        raise ScoreError("SCORING_INPUT_INVALID")
    selected = set(SCOPES if include_scopes is None else include_scopes)
    if not selected or not selected.issubset(SCOPES) or not set(observations).issubset(ids):
        raise ScoreError("SCORING_SCOPE_INVALID")
    counters = {scope: _counts() for scope in SCOPES if scope in selected}
    failures, not_run = [], []
    for row in gold:
        cid, scope, assertions = row["case_id"], row["scope"], row["assertions"]
        if scope not in selected:
            if cid in observations:
                raise ScoreError("OBSERVATION_OUTSIDE_SCOPE")
            continue
        counts = counters[scope]
        counts["planned"] += 1
        counts["assertions_planned"] += len(assertions)
        obs = observations.get(cid, {"status": "not_run"})
        state = obs.get("status") if isinstance(obs, dict) else "invalid"
        if not gates_passed and state != "not_run":
            raise ScoreError("OBSERVATION_BEFORE_PREFLIGHT")
        if state == "not_run":
            counts["not_run"] += 1
            fallback = "NOT_EXECUTED" if gates_passed else "ENV_NOT_READY"
            not_run.append({"case_id": cid, "scope": scope, "error_type": _reason(obs.get("reason"), fallback)})
            continue
        counts["executed"] += 1
        counts["assertions_executed_cases"] += len(assertions)
        actual = obs.get("actual") if isinstance(obs, dict) else None
        if state == "ok" and isinstance(actual, dict):
            try:
                _wire(actual)
            except (ValueError, TypeError, RecursionError):
                state = "invalid"
        elif state != "error":
            state = "invalid"
        if state != "ok":
            counts["errors"] += 1
            reason = _reason(obs.get("reason"), "EXECUTION_ERROR") if state == "error" else "RESULT_INVALID"
            failures.append(dict(zip(CSV_FIELDS, (cid, scope, "error", "", "", reason, "", ""))))
            continue
        wrong = False
        for a in assertions:
            diff = _assertion(actual, a)
            if diff is None:
                counts["assertions_matched"] += 1
            else:
                wrong = True
                failures.append(dict(zip(CSV_FIELDS, (cid, scope, "mismatch", a["path"], a["op"], *diff))))
        counts["mismatched" if wrong else "passed"] += 1

    summed = {key: sum(c[key] for c in counters.values()) for key in _counts()}
    if not summed["planned"]:
        raise ScoreError("NO_CASES_SELECTED")
    overall = _metrics(summed, gates_passed)
    return {
        "schema_version": 1, "gates_passed": gates_passed,
        "status": overall["status"],
        "dataset_cases": len(gold), "excluded_cases": len(gold) - overall["planned"],
        "total": overall, "by_scope": {s: _metrics(c, gates_passed) for s, c in counters.items()},
        "failures": failures, "not_run_cases": not_run,
    }


def write_report(report, output_dir):
    """Publish a new CSV/JSON pair, preserving all completed or interrupted runs."""
    dst = Path(output_dir)
    dst.mkdir(parents=True, exist_ok=True)
    summary, csv_file = dst / "summary.json", dst / "failures.csv"
    lock_path = dst / ".score-writing"
    try:
        lock = lock_path.open("x")
    except FileExistsError:
        raise ScoreError("OUTPUT_IN_USE") from None
    try:
        if summary.exists() or csv_file.exists():
            raise ScoreError("OUTPUT_EXISTS")
        with tempfile.TemporaryDirectory(dir=dst) as tmp:
            folder = Path(tmp)
            with (folder / csv_file.name).open("w", encoding="utf-8-sig", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
                writer.writeheader()
                writer.writerows(report["failures"])
            (folder / summary.name).write_text(json.dumps(report, ensure_ascii=True, indent=2,
                                                         allow_nan=False) + "\n", encoding="utf-8")
            os.replace(folder / csv_file.name, csv_file)
            os.replace(folder / summary.name, summary)
    finally:
        lock.close()
        lock_path.unlink()


def print_report(report, stream=None):
    stream = sys.stdout if stream is None else stream
    for scope, counts in [("all", report["total"]), *report["by_scope"].items()]:
        print(json.dumps({"scope": scope, **counts}, ensure_ascii=True), file=stream)
    for detail in report["failures"]:
        print(json.dumps(detail, ensure_ascii=True), file=stream)
    for case in report["not_run_cases"]:
        print(json.dumps({"status": "not_run", **case}, ensure_ascii=True), file=stream)
