import argparse
import json
import re
import sqlite3
import time

from . import box, council, fixture_workers, lit_backup, lit_cli, lit_store, m3_cli, m3_store, m4_cli, m5_cli, m5_store, review
from .common import AUTHORITY, ArcError, digest, encode
from .council_state import PROFILE, VERSION
from .store import open_study


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ArcError("INVALID_ARGUMENT", message)


def parser():
    commands = Parser(prog="arc", description="Offline ARC fixture runtime.")
    commands.add_argument("--contract-version", action="version", version=str(VERSION))
    modes = commands.add_subparsers(dest="operation", required=True)
    run = modes.add_parser("run", help="Run the authorized box2 fixture")
    run.add_argument("--fixture", choices=(box.FIXTURE,), required=True)
    run.add_argument("--case", choices=box.CASE_NAMES, required=True)
    run.add_argument("--request-key")
    run.add_argument("--expected-revision", type=int, default=0)
    status = modes.add_parser("status", help="Inspect a persisted study")
    resume = modes.add_parser("resume", help="Resume an unchanged frozen intent")
    verify = modes.add_parser("verify", help="Validate integrity and optionally replay the checks")
    verify.add_argument("--check", choices=("integrity", "full"), default="full")
    verify.add_argument("--expected-snapshot")
    backup = modes.add_parser("backup", help="Create and verify a local study snapshot")
    backup.add_argument("--output", required=True)
    restore = modes.add_parser("restore", help="Restore a verified local backup to a new study directory")
    restore.add_argument("--input", required=True)
    init = modes.add_parser("init", help="Freeze a new offline council fixture")
    init.add_argument("--mode", choices=("fixture",), required=True)
    init.add_argument("--profile", choices=(PROFILE,), required=True)
    init.add_argument("--case", choices=fixture_workers.CASES, required=True)
    init.add_argument("--concurrency", type=int, default=2)
    init.add_argument("--budget", type=int, default=24)
    init.add_argument("--timeout-ms", type=int, default=2500)
    init.add_argument("--attempt-limit", type=int, default=2)
    init.add_argument("--revision-limit", type=int, default=1)
    start = modes.add_parser("start", help="Start a frozen council run")
    cancel = modes.add_parser("cancel", help="Request cancellation of the current council run")
    export = modes.add_parser("export", help="Export a verified terminal fixture dossier")
    export.add_argument("--kind", choices=("dossier", "manuscript", "live"), required=True)
    export.add_argument("--output", required=True)
    lit_cli.commands(modes.add_parser("literature", help="Work with literature records and the bounded metadata pilot"))
    m3_cli.commands(modes.add_parser("m3", help="Run the bounded offline comprehension prototype"))
    m4_cli.commands(modes.add_parser("m4", help="Run the bounded offline scientific reproduction prototype"))
    m5_cli.commands(modes.add_parser("m5", help="Run the bounded offline paired evaluation prototype"))
    for command in (run, status, resume, verify, backup, restore, init, start, cancel, export):
        command.add_argument("--study", required=True)
    return commands


def terminal(bundle):
    intent, outcome, checks = bundle.intent, bundle.outcome, bundle.checks
    return {
        "status": checks["execution"], "reason": checks["reason"],
        "run_id": intent["run_id"], "mode": "fixture", "origin": "fixture",
        "approval_authority": AUTHORITY, "model_calls": 0, "revision": intent["revision"],
        "scientific": box.dispositions(checks), "artifacts": bundle.references,
        "receipt": {"id": outcome["receipt_id"], "run_id": intent["run_id"], "attempt_id": outcome["attempt_id"],
                    "request_key": intent["request_key"], "payload_sha256": intent["payload_sha256"],
                    "snapshot_sha256": bundle.snapshot_sha256},
    }


def status(path):
    with open_study(path) as study:
        bundle = review.inspect(study)
        attempts = [{key: value for key, value in dict(row).items() if key != "token"} for row in study.attempts()]
        if bundle.outcome is not None:
            scientific = review.replay(bundle)
            return dict(terminal(bundle), scientific=scientific, attempts=attempts, integrity="OK", replay="OK")
        response = {
            "status": "PENDING", "reason": "DISPATCH_PENDING", "run_id": bundle.intent["run_id"],
            "revision": bundle.intent["revision"], "origin": "fixture", "mode": "fixture",
            "approval_authority": AUTHORITY, "model_calls": 0, "attempts": attempts,
            "artifacts": bundle.references, "integrity": "OK", "replay": "NOT_RUN",
        }
        if any(attempt["usage_state"] == "UNKNOWN" for attempt in attempts):
            response.update(status="BLOCKED", reason="UNRESOLVED_USAGE", model_calls=None)
        elif attempts and attempts[-1]["status"] == "FAILED":
            response.update(status="FAILED", reason=attempts[-1]["reason"])
        elif attempts and attempts[-1]["status"] == "RUNNING":
            active = attempts[-1]["lease_until_ns"] > time.time_ns()
            response.update(status="RUNNING" if active else "PENDING", reason="ACTIVE_LEASE" if active else "LEASE_EXPIRED")
        return response


def process_fixture(args, checkpoint, lease_seconds):
    fresh = args.operation == "run"
    request = {}
    if fresh:
        if args.request_key is not None and not re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", args.request_key):
            raise ArcError("INVALID_ARGUMENT", "Invalid request key")
        if args.expected_revision < 0:
            raise ArcError("INVALID_ARGUMENT", "Expected revision cannot be negative")
        case, source = box.read_fixture(args.case)
        request.update(name=args.case, case=case, source=source,
                       request_key=args.request_key, expected_revision=args.expected_revision)

    with open_study(args.study, write=True, create=fresh) as study:
        attempt = study.begin(**request, lease_seconds=lease_seconds, checkpoint=checkpoint)
        if isinstance(attempt, ArcError):
            raise attempt
        if attempt is not None:
            try:
                checkpoint("after_dispatch")
                intent = study.intent()
                case = study.read_artifact(intent["case_sha256"])
                source = study.read_artifact(intent["source_sha256"])
                checks = box.evaluate(case, source)
                check_bytes = encode(checks)
                dossier_bytes = box.dossier(checks, digest(check_bytes), intent["case_sha256"])
                contents = {"checks": check_bytes, "dossier": dossier_bytes}
                references = {"case": intent["case_sha256"], "source": intent["source_sha256"]}
                references.update({key: digest(data) for key, data in contents.items()})
                contents["scientific_manifest"] = encode(box.science_manifest(intent["checker"], checks, references))
                documents = study.publish_documents(attempt, contents)
                checkpoint("after_blobs")
            except ArcError as error:
                raise study.failed(attempt, error)
            except OSError as error:
                raise study.failed(attempt, ArcError("IO_ERROR", str(error))) from error
            declined = study.complete(attempt, checks, documents)
            if declined is not None:
                raise declined
            checkpoint("after_commit")

    with open_study(args.study) as study:
        bundle = review.inspect(study)
        review.replay(bundle)
        return terminal(bundle)


def no_checkpoint(_phase):
    pass


def emit(data):
    print(json.dumps(data, sort_keys=True, ensure_ascii=True, allow_nan=False))


def main(argv=None, *, checkpoint=no_checkpoint, lease_seconds=30):
    origin = "fixture"
    try:
        args = parser().parse_args(argv)
        if args.operation == "m5":
            origin = "DEVELOPMENT_FIXTURE"
            result = m5_cli.execute(args, checkpoint)
            emit(result)
            return 2 if result["status"] in {"BLOCKED", "DENIED", "HELD"} else 0
        if args.operation == "m4":
            origin = "DEVELOPMENT_FIXTURE"
            result = m4_cli.execute(args, checkpoint)
            emit(result)
            return 2 if result["status"] in {"BLOCKED", "UNRESOLVED"} else 0
        if args.operation == "m3":
            origin = "DEVELOPMENT_FIXTURE"
            result = m3_cli.execute(args, checkpoint)
            emit(result)
            return 2 if result.get("status") in {"BLOCKED", "UNRESOLVED"} else 0
        if args.operation == "literature":
            origin = "literature_request"
            result = lit_cli.execute(args)
            emit(result)
            return 2 if result["status"] == "BLOCKED" else 0
        if args.operation == "init":
            emit(council.initialize(args))
            return 0
        if args.operation in {"status", "verify", "resume"} and m5_store.owns(args.study):
            origin = "DEVELOPMENT_FIXTURE"
            result = (m5_store.recover(args.study) if args.operation == "resume" else
                      m5_store.status(args.study, getattr(args, "expected_snapshot", None), semantic=args.operation == "verify"))
            emit(result)
            return 2 if result["status"] in {"BLOCKED", "DENIED", "HELD"} else 0
        if args.operation in {"status", "verify", "resume"} and m3_store.owns(args.study):
            origin = "DEVELOPMENT_FIXTURE"
            result = (m3_store.resume(args.study) if args.operation == "resume" else
                      m3_store.status(args.study, expected_snapshot=getattr(args, "expected_snapshot", None)))
            emit(result)
            return 0
        is_council = args.operation in {"status", "resume", "verify"} and council.owns(
            args.study, write=args.operation == "resume")
        if args.operation == "start" or (args.operation == "resume" and is_council):
            result = council.execute(args.study, checkpoint, lease_seconds)
            emit(result)
            return 2 if result["status"] == "BLOCKED" else 0
        if args.operation == "cancel":
            emit(council.cancel(args.study))
            return 0
        if args.operation == "export":
            emit(council.export(args.study, args.kind, args.output))
            return 0
        if is_council:
            emit(council.status(args.study, expected=getattr(args, "expected_snapshot", None)))
            return 0
        if args.operation in {"status", "verify", "resume", "backup"} and lit_store.owns(args.study):
            origin = "literature_request"
            if args.operation == "backup":
                emit(lit_backup.backup(args.study, args.output))
            else:
                if getattr(args, "expected_snapshot", None) is not None:
                    raise ArcError("UNSUPPORTED_OPERATION", "Literature verification uses exact version and document bindings")
                with lit_store.open_literature(args.study) as study:
                    emit(study.verify() if args.operation == "verify" else study.status())
            return 0
        if args.operation in {"run", "resume"}:
            result = process_fixture(args, checkpoint, lease_seconds)
            emit(result)
            return 2 if result["status"] == "BLOCKED" else 0
        if args.operation == "status":
            result = status(args.study)
        elif args.operation == "verify":
            result = review.verification(args.study, args.check, args.expected_snapshot)
        elif args.operation == "backup":
            result = review.backup(args.study, args.output)
        elif lit_backup.is_literature_backup(args.input):
            origin = "literature_request"
            result = lit_backup.restore(args.input, args.study)
        else:
            result = review.restore(args.input, args.study)
        emit(result)
        return 2 if result.get("study_kind") == "m5" and result["status"] == "BLOCKED" else 0
    except ArcError as error:
        emit({"status": "BLOCKED" if error.exit_code == 2 else "ERROR",
              "reason": error.reason, "message": str(error), "origin": origin, **error.details})
        return error.exit_code
    except sqlite3.Error as error:
        emit({"status": "ERROR", "reason": "DATABASE_ERROR", "message": str(error), "origin": origin})
        return 1
    except OSError as error:
        emit({"status": "ERROR", "reason": "IO_ERROR", "message": str(error), "origin": origin})
        return 1

