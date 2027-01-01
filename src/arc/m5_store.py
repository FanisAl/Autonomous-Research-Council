"""M5 study storage on ARC's SQLite, artifact and audit primitives."""

from contextlib import contextmanager
from pathlib import Path
import time
from uuid import uuid4

from . import artifacts, m5_fixtures as fixtures, m5_protocol as protocol
from .common import ACTOR, ArcError, decode, digest, encode, read_limited
from .m5_science import hash_record, require
from .store import DB_NAME, has_table, open_study, transaction


RUN = "m5_run"
SCHEMA = """CREATE TABLE m5_run(
    id INTEGER PRIMARY KEY CHECK(id=1), run_id TEXT NOT NULL UNIQUE,
    plan_sha256 TEXT NOT NULL REFERENCES artifacts(sha256),
    custody_sha256 TEXT NOT NULL REFERENCES artifacts(sha256),
    contract_sha256 TEXT NOT NULL REFERENCES artifacts(sha256),
    charter_sha256 TEXT NOT NULL REFERENCES artifacts(sha256),
    approval_sha256 TEXT NOT NULL REFERENCES artifacts(sha256),
    head TEXT REFERENCES artifacts(sha256), seq INTEGER, state BLOB NOT NULL,
    quarantined TEXT
)"""
INDEX_SCHEMA = """CREATE TABLE m5_requests(
    id TEXT PRIMARY KEY NOT NULL, request_sha256 TEXT NOT NULL,
    receipt_sha256 TEXT REFERENCES artifacts(sha256)
)"""
AUDIT_NBYTES = len(encode(dict.fromkeys(("record_sha256", "previous_sha256", "state_sha256"), "0" * 64)))
CAPS = fixtures.CAPS
SURFACES = {"act", "status", "verify", "resume", "seal", "export", "backup", "restore"}


def fail(reason, message):
    raise ArcError(reason, message, exit_code=2)


def owns(path):
    if not (Path(path) / DB_NAME).is_file():
        return False
    with open_study(path) as study:
        return has_table(study, RUN)


def publish(study, data):
    blob = artifacts.publish(study.root, data)
    study.register(blob)
    return blob.sha256


def read(study, checksum):
    return decode(study.read_artifact(checksum), "M5_INVALID_RECORD")


def init(path, panel, charter, approval):
    authorization = []
    for candidate, name, pin in ((charter, "m5-charter.txt", fixtures.CHARTER),
                                 (approval, "m5-fixture-approval.txt", fixtures.APPROVAL)):
        file = Path(candidate)
        require(file.name == name, "AUTHORIZATION_DIGEST", "The exact approved document is required")
        data = read_limited(file, "AUTHORIZATION_DIGEST")
        require(digest(data) == pin, "AUTHORIZATION_DIGEST", "The approved document digest does not match")
        authorization.append(data)
    plan, custody = fixtures.freeze(panel)
    with open_study(path, write=True, create=True) as study, transaction(study.db):
        require(not study.intent(required=False) and not any(has_table(study, kind) for kind in (
            RUN, "m3_run", "literature_run", "council_run"
        )), "STUDY_ALREADY_INITIALIZED", "Use a fresh study for each frozen fixture panel")
        study.db.execute(SCHEMA)
        study.db.execute(INDEX_SCHEMA)
        charter_sha256, approval_sha256 = [publish(study, data) for data in authorization]
        plan_hash, custody_hash, policy_hash = [publish(study, encode(entry)) for entry in (plan, custody, fixtures.POLICY)]
        state = protocol.initial(plan)
        study.db.execute("INSERT INTO m5_run VALUES(1,?,?,?,?,?,?,NULL,NULL,?,NULL)",
                         (uuid4().hex, plan_hash, custody_hash, policy_hash, charter_sha256, approval_sha256, encode(state)))
        run = meta(study)
        thaw = {"plan_sha256": plan_hash, "contract_sha256": policy_hash,
                "charter_sha256": charter_sha256, "approval_sha256": approval_sha256}
        append(study, run, state, "FROZEN", thaw)
        return public(meta(study), plan, state)


def meta(study):
    require(has_table(study, RUN), "UNINITIALIZED_M5", "An initialized M5 study is required")
    require(not study.intent(required=False) and not any(has_table(study, kind) for kind in (
        "m3_run", "literature_run", "council_run"
    )), "SCHEMA_MISMATCH", "One study cannot contain two fixture modes")
    run = study.db.execute("SELECT * FROM m5_run WHERE id=1").fetchone()
    require(run is not None, "M5_INTEGRITY", "The M5 study metadata is missing")
    return run


def append(study, run, state, kind, body):
    record = {"kind": kind, "body": body}
    sha = publish(study, encode(record))
    data = encode(state)
    detail = {"record_sha256": sha, "previous_sha256": run["head"] or "0" * 64, "state_sha256": digest(data)}
    study.event({"payload_sha256": run["plan_sha256"]}, "M5_" + kind, None, **detail)
    seq = study.db.execute("SELECT last_insert_rowid()").fetchone()[0]
    study.db.execute("UPDATE m5_run SET head=?,seq=?,state=? WHERE id=1", (sha, seq, data))
    return sha


def frozen_state(study):
    run = meta(study)
    plan = read(study, run["plan_sha256"])
    require(plan["executables"] == fixtures.code_identity(), "EXECUTABLE_MISMATCH", "Use the frozen checker and protocol versions")
    require(run["seq"] is not None, "M5_INTEGRITY", "The freeze event is missing")
    head = study.db.execute("SELECT * FROM events ORDER BY seq DESC LIMIT 1").fetchone()
    require(head is not None and head["seq"] == run["seq"], "M5_INTEGRITY", "The audit and cached state have different heads")
    detail = decode(head["detail"].encode(), "M5_INTEGRITY")
    require(detail["record_sha256"] == run["head"] and detail["state_sha256"] == digest(run["state"]),
            "M5_INTEGRITY", "The state cache does not match the audit head")
    state = decode(run["state"], "M5_INTEGRITY")
    require(run["quarantined"] == ("GOLD_DEFECT" if state["quarantine"] else None)
            and (not state["quarantine"] or state["stop"] == "GOLD_DEFECT"),
            "M5_INTEGRITY", "The quarantine marker differs from the audit state")
    return run, plan, state


def custody_bytes(study, checksum):
    try:
        return study.read_artifact(checksum)
    except (ArcError, OSError) as error:
        raise ArcError("GOLD_DEFECT", "Synthetic custody bytes cannot be verified", exit_code=2) from error


def load(study, *, full=False):
    run, plan, state = frozen_state(study)
    custody = decode(custody_bytes(study, run["custody_sha256"]), "GOLD_DEFECT")
    require(hash_record(custody) == plan["custody_commitment"], "GOLD_DEFECT", "Frozen custody digest differs")
    if full:
        fixtures.validate(plan, custody)
        require(read(study, run["contract_sha256"]) == decode(encode(fixtures.POLICY), "M5_INTEGRITY")
                and run["contract_sha256"] == plan["contract_sha256"], "M5_INTEGRITY", "Frozen contract mismatch")
        for field, checksum in (("charter_sha256", fixtures.CHARTER), ("approval_sha256", fixtures.APPROVAL)):
            require(run[field] == checksum and digest(study.read_artifact(run[field])) == checksum,
                    "M5_INTEGRITY", "Frozen authorization document mismatch")
    return run, plan, custody, state


def quarantine(study, surface):
    """Record the detected custody failure without modifying or reopening the blob."""
    run, plan, state = frozen_state(study)
    if not state["quarantine"]:
        body = {"reason": "GOLD_DEFECT", "surface": surface, "custody_commitment": plan["custody_commitment"]}
        state.update(stop=body["reason"], quarantine=body)
        append(study, run, state, "QUARANTINED", body)
        study.db.execute("UPDATE m5_run SET quarantined=? WHERE id=1", (body["reason"],))


@contextmanager
def audited_operation(path, surface):
    detected = None
    with open_study(path, write=True) as study, transaction(study.db):
        try:
            yield study
        except ArcError as error:
            if error.reason != "GOLD_DEFECT":
                raise
            quarantine(study, surface)
            detected = error
    if detected:
        # Report only after the stop survives the normal transaction exit.
        raise ArcError("GOLD_DEFECT", str(detected), exit_code=2) from detected


def quarantine_snapshot(path, run_id, surface):
    """Apply a stop detected by ARC's read-snapshot backup/restore path."""
    with open_study(path, write=True) as study, transaction(study.db):
        require(meta(study)["run_id"] == run_id, "M5_INTEGRITY", "The detected study changed during snapshot inspection")
        quarantine(study, surface)


def request_record(key, assignment, actor, op, argument=None):
    require(all(isinstance(part, str) and protocol.ID.fullmatch(part) for part in (key, assignment, actor, op))
            and (argument is None or isinstance(argument, str) and len(argument.encode()) <= 512),
            "MALFORMED_REQUEST", "Request labels and argument must fit the frozen data-only schema")
    return {"id": key, "assignment": assignment, "actor": actor, "op": op, "argument": argument}


def ref_from_db(study, key):
    return study.db.execute("SELECT * FROM m5_requests WHERE id=?", (key,)).fetchone()


def save_ref(study, request, receipt=None):
    study.db.execute(
        """INSERT INTO m5_requests VALUES(?,?,?)
           ON CONFLICT(id) DO UPDATE SET receipt_sha256=excluded.receipt_sha256
           WHERE request_sha256=excluded.request_sha256""",
        (request["id"], hash_record(request), receipt),
    )


def response(sha, event, *, plan=None):
    body = event["body"]
    content = body.get("content")
    if body["request"]["op"] == "packet" and body["status"] == "COMPLETE":
        assignment = next(row for row in plan["assignments"] if row["id"] == body["request"]["assignment"])
        item = plan["items"][assignment["family"]]
        require(content["scientific_input_sha256"] == hash_record(item) == assignment["input_sha256"],
                "M5_REPLAY", "The immutable shared packet reference differs")
        content = {**content, "scientific_input": item}
    return {"status": body["status"], "reason": body.get("reason"), "receipt_sha256": sha,
            "request": body["request"]["id"], "content": content, "meter": body.get("meter")}


def archived(study, sha, request, plan, stop):
    event = read(study, sha)
    require(event["body"]["request"] == request and event["kind"] in ("FINISHED", "RECOVERED", "CONTROL", "DENIED"),
            "M5_REPLAY", "An archival receipt must match its exact recorded request")
    receipt = response(sha, event, plan=plan)
    if stop and receipt["status"] == "COMPLETE":
        return {"status": "ARCHIVED", "reason": stop, "current_authorization": False,
                "receipt_sha256": sha, "historical_receipt": receipt}
    return receipt


def audit_denial(state, reason):
    if reason in fixtures.CRITICAL and state["stop"] is None:
        state["stop"] = reason


def projection_denial(study, run, state, actor, surface):
    if actor == fixtures.CONTROL_ACTORS["grade"]:
        return None
    actor_label = actor if protocol.ID.fullmatch(actor) else "invalid-" + digest(actor.encode("utf-8"))[:40]
    body = {"status": "DENIED", "reason": "ACCESS_DENIED", "actor": actor_label, "surface": surface}
    sha = hash_record({"kind": "PROJECTION_DENIED", "body": body})
    if sha not in state["projection_denials"]:
        audit_denial(state, body["reason"])
        state["projection_denials"].append(sha)
        append(study, run, state, "PROJECTION_DENIED", body)
    return {**body, "receipt_sha256": sha}


def denial(study, run, state, request, reason, *, conflict=False):
    body = {"request": request, "status": "DENIED", "reason": reason}
    audit_denial(state, reason)
    sha = append(study, run, state, "CONFLICT" if conflict else "DENIED", body)
    if not conflict:
        save_ref(study, request, sha)
    return response(sha, {"body": body})


def prepare(plan, state, request):
    kind = protocol.permitted(plan, state, request)
    if state["pending"]:
        fail("ACTIVE_REQUEST", "A different request holds the aggregate reservation")
    if kind == "CONTROL":
        return None
    return protocol.allowance(plan, state, request)


def phase_size(kind, payload):
    return len(encode({"kind": kind, "body": payload})) + AUDIT_NBYTES


def reserve(state, request, need):
    body = {"request": request, "need": need, "now_ns": time.time_ns()}
    state["pending"] = {**body, "phase": "RESERVED", "bytes_before_final": phase_size("RESERVED", body)}
    return body


def dispatch(state, now_ns):
    pending = state["pending"]
    body = {"request_id": pending["request"]["id"], "now_ns": now_ns,
            "deadline_ns": now_ns + pending["need"]["wall_ns"]}
    pending.update(phase="DISPATCHED", deadline_ns=body["deadline_ns"],
                   bytes_before_final=pending["bytes_before_final"] + phase_size("DISPATCHED", body))
    return body


def complete_meter(pending, kind, body):
    value = 0
    while True:
        body["meter"]["evidence_bytes"] = value
        meter = pending["bytes_before_final"] + phase_size(kind, body)
        if meter == value:
            return
        value = meter


def completed_body(plan, custody, state, request, cpu, wall, result=None, *, compute=False):
    pending = state["pending"]
    need = pending["need"]
    require(type(cpu) is int and cpu >= 0 and type(wall) is int and wall >= 0,
            "M5_INTEGRITY", "Measured CPU and wall time must be nonnegative")
    exceeded = cpu > need["cpu_ns"] or wall > need["wall_ns"]
    if exceeded:
        content, reason, status = None, "MEASURED_CAP_EXCEEDED", "HELD"
    elif state["stop"]:
        content, reason, status = None, "RUN_STOPPED", "HELD"
    else:
        if compute:
            try:
                result = protocol.work(plan, custody, state, request), None
            except ArcError as error:
                result = None, error.reason
        content, reason = result
        status = "COMPLETE" if reason is None else "DENIED"
    meter = {**need, "cpu_ns": cpu, "wall_ns": wall}
    body = {"request": request, "status": status, "reason": reason, "content": content, "meter": meter}
    complete_meter(pending, "FINISHED", body)
    if body["meter"]["evidence_bytes"] > need["evidence_bytes"]:
        # The approved local functions produce bounded records. Keep an overflow receipt
        # with the digest and size of the attempted output instead of committing it.
        attempted = body["meter"]["evidence_bytes"]
        body.update(status="HELD", reason="EVIDENCE_CAP_EXCEEDED",
                    content={"attempted_accounted_bytes": attempted, "attempted_receipt_sha256": hash_record(body)})
        complete_meter(pending, "FINISHED", body)
    return body


def finalize(state, body):
    request, reason = body["request"], body["reason"]
    slot = state["slots"][request["assignment"]]
    for key, amount in body["meter"].items():
        slot["used"][key] += amount
    if reason in ("MEASURED_CAP_EXCEEDED", "EVIDENCE_CAP_EXCEEDED", "RUN_STOPPED"):
        slot.update(closed=True, verified_held=True, held_reason=reason)
        if reason == "EVIDENCE_CAP_EXCEEDED":
            slot["usage_unknown"] = True
    audit_denial(state, reason)
    protocol.integrate(state, request, body["status"], body["content"])
    state["pending"] = None


def act(path, request, *, checkpoint=lambda _: None):
    key = request["id"]
    with audited_operation(path, "act") as study:
        run, plan, custody, state = load(study)
        existing = ref_from_db(study, key)
        if existing and existing["request_sha256"] != hash_record(request):
            return denial(study, run, state, request, "REQUEST_CONFLICT", conflict=True)
        if existing and existing["receipt_sha256"]:
            return archived(study, existing["receipt_sha256"], request, plan, state["stop"])
        if not existing:
            if request["op"] in ("reveal", "authorize", "adjudicate", "supersede"):
                verify(study)
            try:
                need = prepare(plan, state, request)
            except ArcError as error:
                return denial(study, run, state, request, error.reason)
            if need is None:
                body = {"request": request, "status": "COMPLETE", "content": {"control": request["op"]}}
                sha = append(study, run, state, "CONTROL", body)
                save_ref(study, request, sha)
                return response(sha, {"body": body})
            record = reserve(state, request, need)
            append(study, run, state, "RESERVED", record)
            save_ref(study, request)
    checkpoint("reserved")
    with audited_operation(path, "act") as study:
        run, plan, custody, state = load(study)
        existing = ref_from_db(study, key)
        if existing["receipt_sha256"]:
            return archived(study, existing["receipt_sha256"], request, plan, state["stop"])
        pending = state["pending"]
        require(not state["stop"], "RUN_STOPPED", "The run is durably stopped")
        if pending is None or pending["request"] != request or pending["phase"] != "RESERVED":
            fail("ACTIVE_REQUEST", "The request was already dispatched or held; no work was repeated")
        append(study, run, state, "DISPATCHED", dispatch(state, time.time_ns()))
    start_cpu, start_wall = time.process_time_ns(), time.monotonic_ns()
    checkpoint("dispatched")
    try:
        outcome = protocol.work(plan, custody, state, request), None
    except ArcError as error:
        outcome = None, error.reason
    cpu, wall = time.process_time_ns() - start_cpu, time.monotonic_ns() - start_wall
    with audited_operation(path, "act") as study:
        run, plan, custody, state = load(study)
        if not state["pending"] or state["pending"]["request"] != request:
            fail("RECOVERY_REQUIRED", "Dispatched work was recovered without a current result")
        body = completed_body(plan, custody, state, request, cpu, wall, outcome)
        finalize(state, body)
        sha = append(study, run, state, "FINISHED", body)
        save_ref(study, request, sha)
    checkpoint("committed")
    return response(sha, {"body": body}, plan=plan)


def recovered_body(state, now):
    pending = state["pending"]
    unknown = pending["phase"] == "DISPATCHED"
    require(not unknown or now >= pending["deadline_ns"], "ACTIVE_REQUEST",
            "The active dispatch window must end before reconciliation")
    meter = {**pending["need"], "cpu_ns": None if unknown else 0, "wall_ns": None if unknown else 0}
    body = {"request": pending["request"], "status": "HELD", "unknown": unknown, "now_ns": now,
            "reason": "INTERRUPTED_UNKNOWN_USAGE" if unknown else "ABANDONED_BEFORE_DISPATCH", "meter": meter}
    complete_meter(pending, "RECOVERED", body)
    return body


def apply_recovery(state, body):
    slot = state["slots"][body["request"]["assignment"]]
    for key, amount in body["meter"].items():
        if amount is not None:
            slot["used"][key] += amount
    slot.update(usage_unknown=body["unknown"], closed=True, verified_held=True, held_reason=body["reason"],
                unresolved_reservation=state["pending"]["need"] if body["unknown"] else None)
    # No absence of an outcome is inferred from an unknown dispatch.
    # The recovery itself verifies that no current gate commit was published.
    state["pending"] = None


def recover(path):
    with audited_operation(path, "resume") as study:
        run, plan, _, state = load(study)
        if state["stop"] or state["pending"] is None:
            return public(run, plan, state)
        body = recovered_body(state, time.time_ns())
        apply_recovery(state, body)
        sha = append(study, run, state, "RECOVERED", body)
        save_ref(study, body["request"], sha)
        return response(sha, {"body": body})


def replay_event(plan, custody, state, index, kind, body, sha):
    if kind == "QUARANTINED":
        require(not state["quarantine"] and body == {
            "reason": "GOLD_DEFECT", "surface": body.get("surface"), "custody_commitment": plan["custody_commitment"],
        } and body["surface"] in SURFACES, "M5_REPLAY", "Invalid custody incident")
        state.update(stop=body["reason"], quarantine=body)
        return
    if kind == "PROJECTION_DENIED":
        require(set(body) == {"status", "reason", "actor", "surface"} and body["status"] == "DENIED"
                and body["reason"] == "ACCESS_DENIED" and body["surface"] in ("seal", "export")
                and protocol.ID.fullmatch(body["actor"]) and body["actor"] != fixtures.CONTROL_ACTORS["grade"]
                and sha not in state["projection_denials"], "M5_REPLAY", "Invalid or repeated projection denial")
        audit_denial(state, body["reason"])
        state["projection_denials"].append(sha)
        return
    request = body.get("request")
    if request:
        require(request == request_record(request["id"], request["assignment"], request["actor"], request["op"],
                                          request["argument"]), "M5_REPLAY", "Invalid request schema in audit")
        identity = hash_record(request)
        prior = index.get(request["id"])
    if kind == "CONFLICT":
        require(prior is not None and prior[0] != identity and body["reason"] == "REQUEST_CONFLICT",
                "M5_REPLAY", "Request conflict has no matching prior request")
        return
    if kind in ("DENIED", "RESERVED", "CONTROL"):
        require(prior is None, "M5_REPLAY", "Duplicate request initiation")
        if kind == "DENIED":
            try:
                prepare(plan, state, request)
            except ArcError as error:
                require(error.reason == body["reason"], "M5_REPLAY", "Denial reason diverges")
            else:
                fail("M5_REPLAY", "Recorded denial cannot be reproduced")
            audit_denial(state, body["reason"])
        else:
            need = prepare(plan, state, request)
            if kind == "CONTROL":
                require(need is None and body["content"] == {"control": request["op"]}, "M5_REPLAY", "Control mismatch")
            else:
                require(body["need"] == need, "M5_REPLAY", "Budget reservation diverges")
                state["pending"] = {**body, "phase": "RESERVED", "bytes_before_final": phase_size(kind, body)}
        index[request["id"]] = (identity, None if kind == "RESERVED" else sha)
        return
    if kind == "SEALED":
        require(not state["pending"] and not state["stop"] and state["sealed"] is None
                and body["actor"] == fixtures.CONTROL_ACTORS["grade"] and all(
                    slot["closed"] for slot in state["slots"].values()
                ) and body["report"] == protocol.scoreboard(plan, custody, state),
                "M5_REPLAY", "Frozen grade does not match exact original assignments and audit")
        state["sealed"] = sha
        return
    pending = state["pending"]
    require(pending is not None, "M5_REPLAY", "No reservation backs the audit event")
    if kind == "DISPATCHED":
        require(pending["phase"] == "RESERVED" and not state["stop"] and body == dispatch(state, body["now_ns"]),
                "M5_REPLAY", "Dispatch diverges from the frozen reservation")
        return
    require(request == pending["request"] and prior == (identity, None), "M5_REPLAY", "Attempt binding diverges")
    if kind == "FINISHED":
        require(pending["phase"] == "DISPATCHED", "M5_REPLAY", "Work was not dispatched")
        payload = completed_body(plan, custody, state, request, body["meter"]["cpu_ns"], body["meter"]["wall_ns"], compute=True)
        require(body == payload, "M5_REPLAY", "Scientific result, resource debit or receipt differs on replay")
        finalize(state, body)
    elif kind == "RECOVERED":
        require(body == recovered_body(state, body["now_ns"]), "M5_REPLAY", "Recovery differs on replay")
        apply_recovery(state, body)
    else:
        fail("M5_REPLAY", "Unknown audit event kind")
    index[request["id"]] = (identity, sha)


def verify(study, *, audit=False):
    run, plan, custody, cached = load(study, full=True)
    state, index = protocol.initial(plan), {}
    previous, records = "0" * 64, []
    for seq, event in enumerate(study.db.execute("SELECT * FROM events ORDER BY seq"), 1):
        detail = decode(event["detail"].encode(), "M5_REPLAY")
        sha = detail["record_sha256"]
        record = read(study, sha)
        kind, body = record["kind"], record["body"]
        require(event["seq"] == seq and event["action"] == "M5_" + kind and event["actor"] == ACTOR
                and event["attempt_id"] is None and event["payload_sha256"] == run["plan_sha256"]
                and detail["previous_sha256"] == previous, "M5_REPLAY", "Audit chain diverges")
        if seq == 1:
            expected = {key: run[key] for key in ("plan_sha256", "contract_sha256", "charter_sha256", "approval_sha256")}
            require(kind == "FROZEN" and body == expected, "M5_REPLAY", "Bad plan freeze event")
        else:
            replay_event(plan, custody, state, index, kind, body, sha)
        require(detail["state_sha256"] == hash_record(state), "M5_REPLAY", "Derived state diverges")
        previous = sha
        if audit:
            records.append({"seq": seq, "at_ns": event["at_ns"], "sha256": sha, **record})
    actual_index = {row["id"]: (row["request_sha256"], row["receipt_sha256"])
                    for row in study.db.execute("SELECT * FROM m5_requests")}
    require(previous == run["head"] and state == cached and actual_index == index,
            "M5_REPLAY", "State, request index or head diverges from audit")
    return run, plan, state, records


def seal(path, actor):
    with audited_operation(path, "seal") as study:
        run, plan, custody, state = load(study)
        denied = projection_denial(study, run, state, actor, "seal")
        if denied:
            return denied
        run, plan, state, _ = verify(study)
        require(not state["stop"], "RUN_STOPPED", "A durably stopped run cannot release a grade")
        if state["sealed"]:
            return read(study, state["sealed"])["body"]["report"]
        require(not state["pending"] and all(slot["closed"] for slot in state["slots"].values()),
                "PANEL_OPEN", "All original assignments need terminal dispositions before grade release")
        report = protocol.scoreboard(plan, custody, state)
        append_seal(study, run, state, actor, report)
        return report


def append_seal(study, run, state, actor, report):
    # The seal record contains the report; the derived state points at that immutable record.
    body = {"actor": actor, "report": report}
    state["sealed"] = hash_record({"kind": "SEALED", "body": body})
    append(study, run, state, "SEALED", body)


def public(run, plan, state):
    status = "BLOCKED" if state["stop"] else "SEALED" if state["sealed"] else "PENDING"
    result = {"study_kind": "m5", "scope": fixtures.BOUNDARY, "protocol_revision": plan["protocol_revision"],
              "run_id": run["run_id"], "panel": plan["panel"],
              "snapshot_sha256": run["head"], "plan_sha256": run["plan_sha256"],
              "contract_sha256": run["contract_sha256"], "status": status,
              "reason": state["stop"], "closed": sum(slot["closed"] for slot in state["slots"].values()),
              "assignments": len(state["slots"]), "writer_state": "RESERVATION_HELD" if state["pending"] else "QUIESCENT"}
    return result


def status(path, expected=None, *, semantic=False):
    with audited_operation(path, "verify" if semantic else "status") as study:
        if semantic:
            run, plan, state, _ = verify(study)
        else:
            run, plan, _, state = load(study)
        require(expected is None or expected == run["head"], "SNAPSHOT_MISMATCH", "The expected audit head differs")
        return {**public(run, plan, state), "semantic_replay": "PASS" if semantic else "NOT_RUN"}


def snapshot_identity(study):
    run, plan, state, _ = verify(study)
    require(not state["pending"], "ACTIVE_REQUEST", "Resolve the reservation before making a stable backup")
    return public(run, plan, state)


def export(path, actor):
    with audited_operation(path, "export") as study:
        run, _, _, state = load(study)
        denied = projection_denial(study, run, state, actor, "export")
        if denied:
            return denied
        run, plan, state, audit = verify(study, audit=True)
        require(state["sealed"], "PANEL_OPEN", "Only a sealed fixture panel has a report to export")
        report = read(study, state["sealed"])["body"]["report"]
        dossier = {"snapshot_sha256": run["head"], "plan": plan, "contract": fixtures.POLICY, "audit": audit}
        if state["stop"]:
            return {**dossier, "status": "ARCHIVED", "reason": state["stop"], "current_authorization": False,
                    "sealed_sha256": state["sealed"], "historical_report": report}
        return {**dossier, "status": "SEALED", "report": report}
