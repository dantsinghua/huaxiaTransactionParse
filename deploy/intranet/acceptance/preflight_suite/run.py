"""Check the dedicated acceptance environment, then score one complete independent run."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time
from uuid import uuid4

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
sys.path.insert(0, str(HERE))
from score import ScoreError, evaluate, print_report, write_report
from suite_data import MANIFEST_SHA256, SuiteError, load_suite, message_for


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def emit(**fields):
    print(json.dumps(fields, ensure_ascii=True, allow_nan=False), flush=True)


def save(path, obj):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(obj, ensure_ascii=True, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def arguments():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("validate-data", "prepare-es", "check", "run"))
    p.add_argument(
        "--env-file",
        type=Path,
        help="dedicated receiver.env; defaults to HUAXIA_ENV_FILE or package root",
    )
    p.add_argument("--expect-database", help="exact dedicated MySQL database")
    p.add_argument("--expect-index", help="exact dedicated ES index")
    p.add_argument(
        "--expect-downstream",
        help="exact authorized test sink URL configured in receiver.env",
    )
    p.add_argument(
        "--receiver-url",
        help="full test /v1/qidian/batches address, optionally through the DMZ",
    )
    p.add_argument(
        "--lookup-url", help="full intranet /v1/entities/fuzzy-match address"
    )
    p.add_argument(
        "--source-id",
        help="one registered test source when multiple sources are configured",
    )
    p.add_argument(
        "--targets-file",
        type=Path,
        default=HERE / "targets.env",
        help="non-secret acceptance targets",
    )
    p.add_argument(
        "--timeout",
        type=int,
        default=120,
        help="maximum seconds to wait for each persisted result",
    )
    p.add_argument("--output", type=Path, default=Path.cwd() / "accuracy-results")
    return p.parse_args()


def fixed_reason(exc, default):
    # Only locally raised errors from the trusted adapters may be used as public codes.
    from transport import TransportError

    if isinstance(exc, (TransportError, SuiteError, ScoreError)):
        raw = getattr(exc, "code", str(exc))
        if (
            isinstance(raw, str)
            and raw.isascii()
            and len(raw) <= 80
            and raw.replace("_", "").isalnum()
            and raw.isupper()
        ):
            return raw
    return default


def active_entities(fixture):
    from runtime.entity_sync import to_action

    return [
        action["document"]
        for row in fixture
        if (action := to_action(row))["op"] == "index"
    ]


def gates_for(api, active, checksum):
    sentinel = next((r for r in active if r.get("codes")), active[0])
    probe = {
        "entity_types": [sentinel["entity_type"]],
        "text": sentinel["codes"][0] if sentinel.get("codes") else sentinel["name"],
    }
    # The parsing canary is last. A failed dependency never starts the scored corpus.
    return [
        ("configuration", api.gate_config),
        ("mysql_schema", api.gate_schema),
        ("dify_app", api.gate_dify),
        (
            "es_index",
            lambda: api.gate_es(
                [r["entity_id"] for r in active], documents=active, checksum=checksum
            ),
        ),
        ("intranet_lookup", lambda: api.gate_lookup(probe, sentinel["entity_id"])),
        ("receiver_ack", api.gate_heartbeat),
        ("dify_parse_commit", api.gate_parse),
    ]


def run_suite(args):
    from transport import Transport, TransportError
    from envfile import load_env

    receiver_root = Path(os.environ["HUAXIA_RECEIVER_DIR"]).resolve()
    cases, gold, fixture, manifest = load_suite(DATA)
    if args.action == "validate-data":
        emit(status="VALID", schema=manifest["schema_version"], **manifest["counts"])
        return 0
    load_env(args.targets_file)
    env_file = (
        args.env_file
        or Path(os.environ.get("HUAXIA_ENV_FILE", receiver_root / "receiver.env"))
    ).resolve()
    for attr, variable in (
        ("expect_index", "TEST_INDEX"),
        ("expect_database", "TEST_DATABASE"),
        ("expect_downstream", "TEST_DOWNSTREAM_URL"),
        ("receiver_url", "TEST_RECEIVER_URL"),
        ("lookup_url", "TEST_LOOKUP_URL"),
        ("source_id", "TEST_SOURCE_ID"),
    ):
        if not getattr(args, attr):
            setattr(args, attr, os.environ.get(variable) or None)
    if args.action == "prepare-es":
        if not args.expect_index:
            raise SuiteError("EXPLICIT_TEST_INDEX_REQUIRED")
        from seed import prepare

        try:
            n = prepare(
                env_file,
                args.expect_index,
                fixture,
                manifest["files"]["es-fixture.json"],
            )
        except SuiteError:
            raise
        except Exception as error:
            from runtime.es_search import EsLookupError
            from runtime.entity_sync import SyncError
            from runtime.feed import ContractError

            if isinstance(error, (EsLookupError, SyncError, ContractError)):
                raise SuiteError(str(error)) from None
            raise SuiteError("ES_FIXTURE_PREPARE_FAILED") from None
        emit(stage="es_fixture", status="READY", searchable_entities=n)
        return 0
    run_id = "hxat-" + uuid4().hex
    folder = args.output.resolve() / run_id
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    trace = {"run_id": run_id, "action": args.action, "started_at": now(), "stages": []}
    observations = {}
    passed = False
    stage = "environment"

    def step(name, status, **detail):
        row = {"gate": name, "status": status, **detail}
        trace["stages"].append(row)
        save(folder / "preflight.json", trace)
        emit(**row)

    try:
        if not env_file.is_file():
            raise SuiteError("ENV_FILE_REQUIRED")
        if not all(
            (
                args.expect_database,
                args.expect_index,
                args.receiver_url,
                args.lookup_url,
                args.expect_downstream,
            )
        ):
            raise SuiteError("EXPLICIT_TEST_TARGETS_REQUIRED")
        if not 1 <= args.timeout <= 1800:
            raise SuiteError("TIMEOUT_INVALID")
        load_env(env_file)
        if args.expect_downstream != os.environ.get("DOWNSTREAM_URL"):
            raise SuiteError("TEST_DOWNSTREAM_MISMATCH")
        api = Transport(
            receiver_root,
            env_file,
            database=args.expect_database,
            index=args.expect_index,
            receiver_url=args.receiver_url,
            lookup_url=args.lookup_url,
            namespace=run_id,
            timeout=args.timeout,
            source_id=args.source_id,
        )
        for stage, function in gates_for(
            api, active_entities(fixture), manifest["files"]["es-fixture.json"]
        ):
            start = time.monotonic()
            detail = function()
            safe = {
                k: v
                for k, v in (detail or {}).items()
                if type(v) in (bool, int)
                and k
                in {
                    "configured",
                    "test_database_selected",
                    "test_index_selected",
                    "innodb_schema",
                    "inbox_and_outbox",
                    "app_name_matches",
                    "required_inputs_present",
                    "es_7_17",
                    "mapping_matches",
                    "visible_fixture_ids",
                    "verified_match",
                    "matching_receiver_result",
                    "outbox_result_committed",
                    "vision_canary",
                    "dify_run_confirmed",
                    "received_http_ack",
                    "confirmed_mysql_batch",
                    "heartbeat_committed",
                }
            }
            step(
                stage,
                "PASS",
                elapsed_ms=round((time.monotonic() - start) * 1000),
                evidence=safe,
            )
        passed = True
    except (Exception, KeyboardInterrupt) as exc:
        step(stage, "BLOCKED", reason=fixed_reason(exc, "PREFLIGHT_FAILED"))
    trace.update(gates_passed=passed, finished_at=now())
    save(folder / "preflight.json", trace)
    if args.action == "check":
        emit(status="READY" if passed else "BLOCKED", run_id=run_id, scored_cases=0)
        return 0 if passed else 2
    blocked_groups = set()
    fast_abort = False
    if passed:
        try:
            for row in cases:
                cid, group = row["case_id"], row["group_id"]
                if group in blocked_groups:
                    observations[cid] = {
                        "status": "not_run",
                        "reason": "DEPENDENCY_FAILED",
                    }
                    continue
                started = time.monotonic()
                try:
                    pred = (
                        api.lookup(row["query"])
                        if row["kind"] == "es"
                        else api.run_message(message_for(row, run_id, DATA))
                    )
                    observations[cid] = {"status": "ok", "actual": pred}
                except (Exception, KeyboardInterrupt) as exc:
                    reason = (
                        fixed_reason(exc, "TRANSPORT_ERROR")
                        if isinstance(exc, TransportError)
                        else "EXECUTION_ERROR"
                    )
                    observations[cid] = {"status": "error", "reason": reason}
                    if row["kind"] == "message":
                        blocked_groups.add(group)
                    if isinstance(exc, KeyboardInterrupt):
                        fast_abort = True
                with (folder / "progress.jsonl").open("a", encoding="ascii") as journal:
                    journal.write(
                        json.dumps(
                            {
                                "case_id": cid,
                                "state": observations[cid]["status"],
                                "elapsed_ms": round(
                                    (time.monotonic() - started) * 1000
                                ),
                            }
                        )
                        + "\n"
                    )
                if fast_abort:
                    break
        except KeyboardInterrupt:
            fast_abort = True
    report = evaluate(gold, observations, gates_passed=passed)
    report.update(
        run_id=run_id,
        suite_id=manifest["suite_id"],
        manifest_sha256=MANIFEST_SHA256,
        started_at=trace["started_at"],
        finished_at=now(),
        interrupted=fast_abort,
    )
    write_report(report, folder)
    print_report(report)
    emit(
        status=report["status"],
        run_id=run_id,
        outputs=["failures.csv", "summary.json", "preflight.json"],
    )
    return {"PASS": 0, "NONPASS": 1, "BLOCKED": 2}[report["status"]]


if __name__ == "__main__":
    os.umask(0o077)
    args = arguments()
    runtime = Path(
        os.environ.get("HUAXIA_RECEIVER_DIR", "/opt/Huaxia-Receiver-Linux-x86_64")
    ).resolve()
    sys.path.insert(1, str(runtime))
    try:
        result = run_suite(args)
    except (Exception, KeyboardInterrupt) as error:
        try:
            public_code = fixed_reason(error, "SUITE_START_FAILED")
        except ImportError:
            public_code = "RECEIVER_OR_SUITE_MISSING"
        emit(status="BLOCKED", action=args.action, reason=public_code)
        result = 2
    sys.exit(result)
