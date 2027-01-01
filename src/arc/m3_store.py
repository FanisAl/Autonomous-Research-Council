"""M3 fixture operations over the same ARC study, artifacts and audit journal."""

from datetime import datetime, timezone
from pathlib import Path
import os
import time
from uuid import uuid4

from . import artifacts, comprehension as comp, inventory, knowledge, m3_fixtures, m3_knowledge_evidence, m3_trial
from . import m3_knowledge_fixture as graph_fixture
from .common import ACTOR, MAX_BYTES, ArcError, decode, digest, encode, is_digest
from .store import DB_NAME, has_table, open_study, transaction


RUN = "m3_run"
SCHEMA_VERSION = 2
SCHEMA = """CREATE TABLE m3_run (
    id INTEGER PRIMARY KEY CHECK(id=1), run_id TEXT NOT NULL UNIQUE,
    schema_version INTEGER NOT NULL CHECK(schema_version=2),
    plan_sha256 TEXT NOT NULL REFERENCES artifacts(sha256), created_ns INTEGER NOT NULL
)"""


def owns(path):
    if not os.path.lexists(Path(path) / DB_NAME):
        return False
    with open_study(path) as study:
        return has_table(study, RUN)


def case_by_id(plan, case_id):
    for case in plan["cases"] + plan["controls"]:
        if case["id"] == case_id:
            return case
    raise ArcError("UNKNOWN_ASSESSMENT", "The case is outside this frozen fixture plan")


def initial(plan):
    return {"commitments": {}, "assessments": {}, "comparison_sha256": None,
            "knowledge": knowledge.empty(plan["catalogue_authority"]), "knowledge_steps": [], "knowledge_bindings": {}}


def read_record(study, checksum):
    return decode(study.read_artifact(checksum), "INVALID_M3_ARTIFACT")


def save_bytes(study, raw, *, replay=False):
    if len(raw) > MAX_BYTES:
        raise ArcError("RESOURCE_LIMIT", "An M3 artifact exceeds the shared study byte limit")
    checksum = digest(raw)
    if replay:
        if study.read_artifact(checksum) != raw:
            raise ArcError("SEMANTIC_MISMATCH", "Frozen M3 bytes differ from the replayed artifact")
    else:
        study.register(artifacts.publish(study.root, raw))
    return checksum


def assessment_record(study, run, plan, state, case_id):
    case = case_by_id(plan, case_id)
    commitments = state["commitments"].get(case_id, {})
    if set(commitments) != {"solver", "verifier"}:
        raise ArcError("PREREQUISITE_COMMITMENTS", "Both first judgments must be sealed before adjudication", exit_code=2)
    packets = {role: comp.packet(plan, case, run["run_id"], role) for role in commitments}
    judgments = {role: read_record(study, checksum) for role, checksum in commitments.items()}
    for role, packet in packets.items():
        save_bytes(study, encode(packet), replay=True)
        comp.inspect_answer(packet, judgments[role])
    solver = packets["solver"]
    if solver["source_sha256"] is not None:
        save_bytes(study, encode(case["source"]), replay=True)
    return {"record_type": "COMPREHENSION_ASSESSMENT", "origin": "DEVELOPMENT_FIXTURE",
            "run_id": run["run_id"], "plan_sha256": run["plan_sha256"], "case": case_id,
            "source_sha256": solver["source_sha256"], "source_revision": solver["source_revision"],
            "claim_sha256": digest(encode(case["claim"])), "checker": case["checker"],
            "roles": {role: {"assignment": packet["assignment"], "packet_sha256": packet["packet_sha256"]}
                      for role, packet in packets.items()},
            "first_judgments": dict(commitments), "checked_observables": comp.reference(case)["observables"],
            **comp.gate(case, judgments["solver"], judgments["verifier"])}


def require_assessment(study, run, plan, state, supplied):
    case_id = plan["knowledge_design"]["case"]
    expected = state["assessments"].get(case_id)
    if supplied is not None and (not is_digest(supplied) or supplied != expected):
        raise ArcError("ASSESSMENT_BINDING_MISMATCH", "This receipt does not bind the required study, claim, and revision", exit_code=2)
    if expected is None:
        raise ArcError("MISSING_ASSESSMENT", "Assess the two first judgments for the designated knowledge claim", exit_code=2)
    if supplied is None:
        raise ArcError("ASSESSMENT_REFERENCE_REQUIRED", "Supply the exact assessment receipt SHA-256", exit_code=2)
    record = read_record(study, expected)
    if record != assessment_record(study, run, plan, state, case_id):
        raise ArcError("SEMANTIC_MISMATCH", "The recorded assessment does not match the sealed judgments")
    if not record["eligible"] or (record["status"], record["reason"]) != ("CHECKED", "SUPPORT"):
        raise ArcError("ASSESSMENT_BLOCKED", f"The exact assessment is ineligible: {record['reason']}", exit_code=2)
    return record


def apply(study, run, plan, state, operation, request, *, replay, recorded_output_sha256=None):
    def save(record):
        return save_bytes(study, encode(record), replay=replay)

    if operation.startswith("m4:"):
        from . import m4_store

        return m4_store.apply(study, run, plan, state, operation, request, save, recorded_output_sha256)
    if operation == "compare" and not request:
        result = m3_trial.comparison(plan, run["run_id"], save)
        state["comparison_sha256"] = save(result)
        return result
    if operation == "knowledge" and set(request) in ({"step"}, {"step", "assessment_sha256"}):
        step = request["step"]
        if step == "freeze-graph":
            assessment_sha = request.get("assessment_sha256")
        else:
            if "assessment_sha256" in request:
                raise ArcError("INVALID_ARGUMENT", "The graph's assessment reference is frozen on its first step")
            assessment_sha = state["knowledge_bindings"].get("assessment_sha256")
        assessment = require_assessment(study, run, plan, state, assessment_sha)
        return graph_fixture.transition(state, plan, step, save, lambda sha: read_record(study, sha),
                                        assessment_sha, assessment)
    if operation == "commit" and set(request) == {"case", "role", "raw_sha256"}:
        name, role = request["case"], request["role"]
        case = case_by_id(plan, name)
        if not isinstance(role, str) or role not in plan["roles"] or not is_digest(request["raw_sha256"]):
            raise ArcError("INVALID_COMMITMENT", "Unknown role or invalid artifact binding")
        frozen = comp.packet(plan, case, run["run_id"], role)
        raw_sha = request["raw_sha256"]
        comp.inspect_answer(frozen, read_record(study, raw_sha))
        existing = state["commitments"].setdefault(name, {})
        if role in existing:
            raise ArcError("FIRST_JUDGMENT_FROZEN", "The original role commitment is already sealed", exit_code=2)
        existing[role] = raw_sha
        return {"status": "FIRST_JUDGMENT_COMMITTED", "case": name, "role": role, "assignment": frozen["assignment"],
                "packet_sha256": frozen["packet_sha256"], "raw_sha256": raw_sha, "origin": "DEVELOPMENT_FIXTURE"}
    if operation == "assess" and set(request) == {"case"}:
        name = request["case"]
        result = assessment_record(study, run, plan, state, name)
        receipt = save(result)
        state["assessments"][name] = receipt
        return dict(result, assessment_sha256=receipt)
    raise ArcError("UNSUPPORTED_OPERATION", "Invalid bounded M3 transition")


def verify_plan(study, run):
    plan = read_record(study, run["plan_sha256"])
    if plan != m3_fixtures.plan(plan.get("fixture")):
        raise ArcError("SEMANTIC_MISMATCH", "The study differs from its registered fixture revision")
    for case in plan["cases"] + plan["controls"]:
        source = case["source"]
        if source is not None:
            save_bytes(study, encode(source), replay=True)
        for role in plan["roles"]:
            save_bytes(study, encode(comp.packet(plan, case, run["run_id"], role)), replay=True)
    for record in m3_knowledge_evidence.frozen_records(plan).values():
        save_bytes(study, encode(record), replay=True)
    return plan


def inspect(study, *, at=None):
    if not has_table(study, RUN):
        raise ArcError("UNSUPPORTED_OPERATION", "An initialized M3 prototype study is required")
    run = study.db.execute("SELECT * FROM m3_run WHERE id=1").fetchone()
    if run is not None and run["schema_version"] == 1:
        raise ArcError("M3_HISTORICAL_REVISION", "Replay this original M3 study using the preserved original review package", exit_code=2)
    if (run is None or run["schema_version"] != SCHEMA_VERSION or study.intent(required=False)
            or has_table(study, "council_run") or has_table(study, "literature_run")):
        raise ArcError("SCHEMA_MISMATCH", "The study does not have one valid M3 fixture intent")
    plan = verify_plan(study, run)
    state = initial(plan)
    current_sha = save_bytes(study, encode(state), replay=True)
    journal = []
    receipts = {}
    histories = []
    for event in study.db.execute("SELECT * FROM events ORDER BY seq"):
        record = dict(event)
        if (event["actor"] != ACTOR or event["payload_sha256"] != run["plan_sha256"]
                or event["attempt_id"] is not None or not isinstance(event["at_ns"], int)):
            raise ArcError("SEMANTIC_MISMATCH", "Audit event does not bind this fixture intent")
        journal.append(record)
        detail = decode(event["detail"].encode(), "INVALID_M3_AUDIT")
        action = event["action"]
        if len(journal) == 1:
            expected = {"run_id": run["run_id"], "initial_sha256": current_sha}
            if action != "M3_FREEZE" or detail != expected or event["at_ns"] < run["created_ns"]:
                raise ArcError("SEMANTIC_MISMATCH", "The M3 freeze does not match the recorded intent")
        elif action == "M3_TRANSITION":
            if (set(detail) != {"operation", "request_sha256", "previous_sha256", "state_sha256", "output_sha256"}
                    or detail["previous_sha256"] != current_sha):
                raise ArcError("SEMANTIC_MISMATCH", "An M3 transition does not extend the prior state")
            op, request_id = detail["operation"], detail["request_sha256"]
            if not isinstance(op, str) or not is_digest(request_id) or (op, request_id) in receipts:
                raise ArcError("SEMANTIC_MISMATCH", "An M3 operation has an invalid or repeated intent")
            request = read_record(study, request_id)
            output = apply(study, run, plan, state, op, request, replay=True, recorded_output_sha256=detail["output_sha256"])
            current_sha = save_bytes(study, encode(state), replay=True)
            output_sha = save_bytes(study, encode(output), replay=True)
            if detail["state_sha256"] != current_sha or detail["output_sha256"] != output_sha:
                raise ArcError("SEMANTIC_MISMATCH", "The stored M3 state or outcome conflicts with replay")
            receipts[op, request_id] = output_sha
        elif action == "M3_DENIED":
            if (set(detail) != {"operation", "reason", "state_sha256"} or detail["state_sha256"] != current_sha
                    or not all(isinstance(value, str) for value in detail.values())):
                raise ArcError("SEMANTIC_MISMATCH", "A denial lost its study-state binding")
        elif action not in {"ORPHAN_RETAINED", "ORPHAN_SCAN_INCOMPLETE"}:
            raise ArcError("SEMANTIC_MISMATCH", f"Unexpected M3 audit action {action}")
        if action in {"M3_FREEZE", "M3_TRANSITION"}:
            histories.append({"state_sha256": current_sha, "at_ns": event["at_ns"], "audit_seq": event["seq"]})
    if not histories:
        raise ArcError("SEMANTIC_MISMATCH", "The M3 freeze event is missing")
    identity = {"study_kind": "m3-prototype", "run_id": run["run_id"], "snapshot_sha256": digest(encode({
        "run_id": run["run_id"], "plan_sha256": run["plan_sha256"], "state_sha256": current_sha, "journal": journal}))}
    if at is not None:
        if type(at) is not int or not 0 <= at < len(histories):
            raise ArcError("HISTORY_NOT_FOUND", "Select a recorded M3 revision")
        chosen = histories[at]
        return {"status": "HISTORICAL_SNAPSHOT", "origin": "DEVELOPMENT_FIXTURE", "run_id": run["run_id"],
                "revision": at, **chosen, "snapshot_utc": datetime.fromtimestamp(chosen["at_ns"] / 10**9, timezone.utc).isoformat(),
                "historical_state": read_record(study, chosen["state_sha256"]), "current_promotion_authorized": False}
    return run, plan, state, identity, histories, receipts


def summarize(session):
    run, plan, state, identity, histories, _ = session
    return {"status": "M3_FIXTURE_STATE", "origin": "DEVELOPMENT_FIXTURE", **identity,
            "plan_sha256": run["plan_sha256"], "state_sha256": histories[-1]["state_sha256"],
            "revision": len(histories) - 1, "fixture": plan["fixture"], "model_calls": 0,
            "additional_provider_spend": 0, "cases": [case["id"] for case in plan["cases"]],
            "assessment_controls": [case["id"] for case in plan["controls"]],
            "comparison_sha256": state["comparison_sha256"], "knowledge_steps": state["knowledge_steps"],
            "assessments": state["assessments"], "formal_validation": "NOT_RUN",
            "cross_study_reuse": "NOT_RUN"}


def initialize(path, fixture):
    plan = m3_fixtures.plan(fixture)
    with open_study(path, write=True, create=True) as study, transaction(study.db):
        if study.intent(required=False) or any(has_table(study, name) for name in ("literature_run", "council_run", "m5_run")):
            raise ArcError("REQUEST_CONFLICT", "The study already belongs to a different ARC mode")
        if not has_table(study, RUN):
            study.db.execute(SCHEMA)
            config = save_bytes(study, encode(plan))
            run_id, at_ns = uuid4().hex, time.time_ns()
            study.db.execute("INSERT INTO m3_run VALUES(1,?,?,?,?)", (run_id, SCHEMA_VERSION, config, at_ns))
            for case in plan["cases"] + plan["controls"]:
                if case["source"] is not None:
                    save_bytes(study, encode(case["source"]))
                for role in plan["roles"]:
                    save_bytes(study, encode(comp.packet(plan, case, run_id, role)))
            for record in m3_knowledge_evidence.frozen_records(plan).values():
                save_bytes(study, encode(record))
            first = save_bytes(study, encode(initial(plan)))
            study.event({"payload_sha256": config}, "M3_FREEZE", None, run_id=run_id, initial_sha256=first)
        session = inspect(study)
        if session[1] != plan:
            raise ArcError("REQUEST_CONFLICT", "The M3 fixture plan is already frozen")
        return summarize(session)


def mutate(path, operation, request, *, raw=None, script=None, checkpoint=None):
    with open_study(path, write=True) as study:
        session = None
        try:
            with transaction(study.db):
                session = inspect(study)
                run, plan, state, _, histories, receipts = session
                request = dict(request)
                if operation == "commit":
                    case = case_by_id(plan, request["case"])
                    role = request["role"]
                    if role not in plan["roles"]:
                        raise ArcError("INVALID_COMMITMENT", "Unknown assignment role")
                    if script is not None:
                        frozen = comp.packet(plan, case, run["run_id"], role)
                        raw = encode(m3_fixtures.answer(case, frozen, script, endpoints=role == "verifier"))
                    comp.inspect_answer(comp.packet(plan, case, run["run_id"], role), decode(raw, "INVALID_COMMITMENT"))
                    request["raw_sha256"] = digest(raw)
                request_bytes = encode(request)
                recorded = receipts.get((operation, digest(request_bytes)))
                if recorded is not None:
                    # Idempotency returns the historical receipt without advancing the study.
                    return read_record(study, recorded)
                if operation == "commit":
                    save_bytes(study, raw)
                request_sha = save_bytes(study, request_bytes)
                output = apply(study, run, plan, state, operation, request, replay=False)
                output_sha = save_bytes(study, encode(output))
                state_sha = save_bytes(study, encode(state))
                if checkpoint is not None:
                    checkpoint("m3_after_blobs")
                study.event({"payload_sha256": run["plan_sha256"]}, "M3_TRANSITION", None, operation=operation,
                            request_sha256=request_sha, previous_sha256=histories[-1]["state_sha256"],
                            state_sha256=state_sha, output_sha256=output_sha)
                return output
        except ArcError as error:
            if session is not None:
                with transaction(study.db):
                    current, _, _, _, histories, _ = inspect(study)
                    study.event({"payload_sha256": current["plan_sha256"]}, "M3_DENIED", None, operation=operation,
                                reason=error.reason, state_sha256=histories[-1]["state_sha256"])
            raise


def require_current_approval(study, *, revision, promotion_sha256):
    """Check a committed fixture promotion within the consumer's study transaction."""
    if not study.db.in_transaction:
        raise ArcError("TRANSACTION_REQUIRED", "Check the approval in the transaction that consumes it", exit_code=2)
    run, plan, state, identity, _, _ = inspect(study)
    return dict(require_approval_at_state(study, run, plan, state, revision=revision, promotion_sha256=promotion_sha256),
                snapshot_sha256=identity["snapshot_sha256"])


def require_approval_at_state(study, run, plan, state, *, revision, promotion_sha256):
    """Apply OBS-01 to the transaction's current state or the audit prefix under replay."""
    if not study.db.in_transaction:
        raise ArcError("TRANSACTION_REQUIRED", "Check the approval in the transaction that consumes it", exit_code=2)
    if not is_digest(revision) or not is_digest(promotion_sha256):
        raise ArcError("INVALID_PROMOTION_REFERENCE", "Specify the exact knowledge revision and promotion SHA-256", exit_code=2)
    graph_state = state["knowledge"]
    receipt = graph_state["promotions"].get(promotion_sha256)
    if receipt is None:
        raise ArcError("PROMOTION_NOT_COMMITTED", "This study has no such committed promotion", exit_code=2)
    if receipt["revision"] != revision:
        raise ArcError("PROMOTION_BINDING_MISMATCH", "The promotion did not commit the requested revision", exit_code=2)
    if read_record(study, promotion_sha256) != receipt:
        raise ArcError("SEMANTIC_MISMATCH", "The registered promotion differs from the event replay")
    assessment_sha = receipt["assessment_sha256"]
    assessment = require_assessment(study, run, plan, state, assessment_sha)
    science = m3_knowledge_evidence.FixtureScience(plan, assessment_sha, assessment, lambda ref: read_record(study, ref))
    graph = knowledge.Graph(graph_state, science)
    current = graph.promotion(revision, receipt["catalogue_sequence"], receipt["catalogue_head"])
    if dict(current, status="FIXTURE_PROMOTION_COMMITTED") != receipt:
        raise ArcError("PROMOTION_BINDING_MISMATCH", "The committed approval or proof is no longer current", exit_code=2)
    return dict(current, status="CURRENT_FIXTURE_APPROVAL", promotion_sha256=promotion_sha256,
                run_id=run["run_id"])


def status(path, *, expected_snapshot=None, at=None):
    with open_study(path) as study:
        if at is not None:
            return inspect(study, at=at)
        # An integrity check includes every registered artifact, even denial
        # evidence and artifacts not referenced by the latest projection.
        for row in study.db.execute("SELECT sha256 FROM artifacts ORDER BY sha256"):
            study.read_artifact(row["sha256"])
        report = summarize(inspect(study))
        if expected_snapshot is not None and report["snapshot_sha256"] != expected_snapshot:
            raise ArcError("SNAPSHOT_MISMATCH", "This study differs from the trusted M3 snapshot")
        return dict(report, integrity="OK", replay="OK")


def resume(path):
    with open_study(path, write=True) as study, transaction(study.db):
        run = inspect(study)[0]
        identity = {"payload_sha256": run["plan_sha256"]}
        inventory.scan(study, lambda action, **detail: study.recovery_event_once(identity, action, **detail))
    return status(path)


def role_packet(path, case_id, role):
    with open_study(path) as study:
        run, plan, _, _, _, _ = inspect(study)
        return comp.packet(plan, case_by_id(plan, case_id), run["run_id"], role)


def comparison_case(path, case_id):
    with open_study(path) as study:
        state = inspect(study)[2]
        if state["comparison_sha256"] is None:
            raise ArcError("COMPARISON_PENDING", "No paired fixture observations have been recorded", exit_code=2)
        result = read_record(study, state["comparison_sha256"])
        if case_id not in result["cases"]:
            raise ArcError("UNKNOWN_ASSESSMENT", "No paired observation binds this case")
        return read_record(study, result["cases"][case_id])
