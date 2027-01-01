"""M1b offline controller: durable attempts, bounded fixture workers and scoped outputs."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from threading import Barrier, Event
import os
import time
from uuid import uuid4

from . import fixture_workers as workers
from .common import ArcError, digest, encode
from .council_state import QUESTION, RETRYABLE, SCHEMA, VERSION, State, has_tables, saved_config
from .store import DB_NAME, check_references, has_table, open_study, transaction


def owns(path, *, write=False):
    if not os.path.lexists(Path(path) / DB_NAME):
        return False
    with open_study(path, write=write) as study:
        return has_tables(study)


def initialize(args):
    config = saved_config(args)
    with open_study(args.study, write=True, create=True) as study, transaction(study.db):
        state = State(study)
        if study.intent(required=False) or any(has_table(study, name) for name in ("literature_run", "m3_run", "m5_run")):
            raise ArcError("REQUEST_CONFLICT", "The study already belongs to a different ARC mode")
        if has_tables(study):
            if state.config() != config:
                raise ArcError("REQUEST_CONFLICT", "The study already owns a different frozen configuration")
            state.verify()
        else:
            for statement in SCHEMA:
                study.db.execute(statement)
            study.db.execute("INSERT INTO council_run(id,schema_version,run_id,config_sha256,created_ns)"
                             " VALUES(1,?,?,?,?)", (VERSION, uuid4().hex, state.document(config), time.time_ns()))
            state.publish(QUESTION)
            state.event("INTENT", config_sha256=state.run()["config_sha256"], run_id=state.run()["run_id"])
            for slot in range(3):
                state.new_task("research", slot, 0, f"fixture-research-{slot}", "researcher")
        return read_status(state)


def packet_read(path, task_id, context_id, checksum):
    with open_study(path) as study:
        return State(study).packet_read(task_id, context_id, checksum)


def peak_concurrency(state):
    observed = state.db.execute("SELECT batch_id,worker_start_ns,worker_end_ns FROM council_attempts "
                                "WHERE worker_start_ns IS NOT NULL")
    batches = {}
    for batch_id, start, end in observed:
        if start < end:
            batches.setdefault(batch_id, []).extend(((start, 1), (end, -1)))
    peak = 0
    for points in batches.values():
        active = 0
        for _, delta in sorted(points):
            active += delta
            peak = max(active, peak)
    return peak


def read_status(state):
    config = state.verify()
    run, decision = state.run(), state.decision()
    submission = state.submission()
    usage = state.db.execute("""SELECT count(*) AS attempts, COALESCE(sum(fixture_units),0) AS known_units,
        count(CASE WHEN reservation='HELD' THEN 1 END) AS held,
        count(CASE WHEN usage_state='UNKNOWN' THEN 1 END) AS unknown FROM council_attempts""").fetchone()
    status, reason = "PENDING", "READY"
    if decision:
        reason = decision["reason"]
        status = "COMPLETED" if reason == "FIXTURE_ACCEPTED" else "BLOCKED"
    elif run["cancelled"]:
        status, reason = "PENDING", "CANCELLATION_REQUESTED"
    elif run["lease_token"]:
        status, reason = ("RUNNING", "ACTIVE_LEASE") if run["lease_until_ns"] > time.time_ns() else ("PENDING", "LEASE_EXPIRED")
    units = dict(usage)
    units.update(budget=config["budget"],
                 total_units=None if usage["held"] else usage["known_units"])
    return {"status": status, "reason": reason, "run_id": run["run_id"], "mode": "fixture",
            "profile": "council-demo", "origin": "fixture", "contract_version": VERSION,
            "approval_authority": "PI", "pi_approval": None, "scientific_disposition": "NOT_EVALUATED",
            "next_action": "inspect_or_export_dossier" if decision else "inspect_or_resume",
            "model_calls": 0, "usage": units, "peak_concurrency": peak_concurrency(state),
            "submission_sha256": submission["sha256"] if submission else None,
            "receipt": decision["receipt"] if decision else None,
            "gate_sha256": decision["record_sha256"] if decision else None, "integrity": "OK",
            "fixture_gate_validation": "OK" if decision else "PENDING"}


def status(path, *, expected=None):
    with open_study(path) as study:
        state = State(study)
        info = read_status(state)
        if expected is not None and (info["gate_sha256"] is None or expected != info["gate_sha256"]):
            raise ArcError("SNAPSHOT_MISMATCH", "Expected gate receipt digest differs from the study")
        return info


def cancel(path):
    with open_study(path, write=True) as study, transaction(study.db):
        require_council(study)
        state = State(study)
        info = read_status(state)
        if not state.decision() and not state.run()["cancelled"]:
            study.db.execute("UPDATE council_run SET cancelled=1 WHERE id=1")
            state.event("CANCEL_REQUESTED", actor="local-fixture-operator")
            return read_status(state)
        return info


def export(path, kind, output):
    # Validate in read-only mode before opening an existing study for denial audit.
    with open_study(path) as study:
        require_council(study)
        state = State(study)
        info = read_status(state)
        if kind == "dossier" and info["receipt"] is not None:
            return write_dossier(state, info, output)

    with open_study(path, write=True) as study, transaction(study.db):
        require_council(study)
        state = State(study)
        info = read_status(state)
        if kind == "dossier" and info["receipt"] is not None:
            return write_dossier(state, info, output)
        if kind == "dossier":
            reason, message = "GATE_PENDING", "No terminal decision exists yet"
        else:
            reason, message = "FIXTURE_PROMOTION_DENIED", "Fixture origin permits a diagnostic dossier only"
        context = {key: info[key] for key in ("run_id", "submission_sha256", "gate_sha256")}
        state.event("DENIED", actor="local-fixture-operator", operation="export", kind=kind, reason=reason, **context)
    # The refusal must outlive the failing command.
    raise ArcError(reason, message, exit_code=2, **context)


def write_dossier(state, info, output):
    data = encode(dict(info, kind="diagnostic_fixture_dossier",
                       gate=state.gate_document(info["reason"], info["receipt"], state.submission())))
    with Path(output).open("xb") as file:
        file.write(data)
    return dict(info, export_sha256=digest(data))


class Controller:
    def __init__(self, state, checkpoint, lease_seconds):
        self.state, self.db = state, state.db
        self.lease_ns = int(lease_seconds * 1_000_000_000)
        self.token, self.checkpoint = uuid4().hex, checkpoint
        self.config = state.config()
        self.inventory_advanced = False

    def guard(self):
        run = self.state.run()
        if run["lease_token"] != self.token or run["lease_until_ns"] <= time.time_ns():
            raise ArcError("STALE_LEASE", "The controller no longer holds a live lease", exit_code=2)
        return run

    def claim(self):
        with transaction(self.db):
            check_references(self.db)
            run = self.state.run()
            self.state.verify()
            if run["lease_token"] and run["lease_until_ns"] > time.time_ns():
                self.state.event("ACTIVE_LEASE_DENIED", actor="local-fixture-operator")
                return "ACTIVE_LEASE"
            if self.state.decision():
                self.state.record_orphans()
                return "TERMINAL"
            if run["lease_token"]:
                # The writer lock and expired lease fence the old publisher.
                self.state.record_orphans()
                self.inventory_advanced = True
            self.db.execute("UPDATE council_run SET lease_token=?,lease_until_ns=? WHERE id=1",
                            (self.token, time.time_ns() + self.lease_ns))
            self.state.event("LEASE_ACQUIRED", recovered=bool(run["lease_token"]))
            # The known offline dispatch budget is charged once at reservation.
            # Reopening cannot establish that an interrupted host thread completed.
            for attempt in self.db.execute("SELECT * FROM council_attempts WHERE state='RUNNING'").fetchall():
                self.db.execute("""UPDATE council_attempts SET state='INTERRUPTED',reservation='CLOSED',
                                usage_state='KNOWN_FIXTURE',fixture_units=1,result_error='Lease expired before observation'
                                WHERE id=?""", (attempt["id"],))
                exhausted = attempt["ordinal"] >= self.config["attempt_limit"]
                self.db.execute("UPDATE council_tasks SET state=? WHERE id=?",
                                ("FAILED" if exhausted else "PENDING", attempt["task_id"]))
                self.state.event("ATTEMPT_INTERRUPTED", attempt=attempt["id"], task=attempt["task_id"], units=1)
            self.guard()
        return "ACQUIRED"

    def run(self):
        claim = self.claim()
        if claim == "ACTIVE_LEASE":
            raise ArcError(claim, "Another controller owns the active lease", exit_code=2)
        if claim == "ACQUIRED":
            while not self.state.decision():
                batch = self.prepare()
                if batch:
                    self.checkpoint("council_after_dispatch")
                    self.observe(batch)
                    self.checkpoint("council_after_artifacts")

    def prepare(self):
        with transaction(self.db):
            run = self.guard()
            self.db.execute("UPDATE council_run SET lease_until_ns=? WHERE id=1",
                            (time.time_ns() + self.lease_ns,))
            if run["cancelled"]:
                self.finish_cancelled()
                return []
            self.apply_results()
            step, item = self.state.next_step(self.config)
            if step == "dispatch":
                return self.reserve(item)
            if step == "freeze":
                self.state.freeze(item, self.config["case"])
            elif step == "editor":
                self.state.new_task("editor", 0, item["revision"], workers.EDITOR, "editor", item["sha256"])
            elif step == "gate":
                self.finish(item)
                return []
            else:
                raise ArcError("SEMANTIC_MISMATCH", "Controller cannot dispatch unresolved attempts")
            self.guard()
            return []

    def reserve(self, pending):
        batch = []
        batch_id = uuid4().hex
        deadline = min(self.state.run()["lease_until_ns"] - 50_000_000,
                       time.time_ns() + self.config["timeout_ms"] * 1_000_000)
        for task in pending:
            ordinal = self.db.execute("SELECT count(*)+1 FROM council_attempts WHERE task_id=?", (task["id"],)).fetchone()[0]
            row = self.db.execute(
                """INSERT INTO council_attempts(task_id,ordinal,batch_id,state,reservation,usage_state,deadline_ns,registered_ns)
                   VALUES(?,?,?,'RUNNING','HELD','PENDING',?,?)""",
                (task["id"], ordinal, batch_id, deadline, time.time_ns()))
            self.db.execute("UPDATE council_tasks SET state='RUNNING' WHERE id=?", (task["id"],))
            self.state.event("DISPATCH", task=task["id"], attempt=row.lastrowid, ordinal=ordinal,
                             role=task["role"], task_actor=task["actor"], context=task["context_id"],
                             packet_sha256=task["packet_sha256"], batch_id=batch_id, deadline_ns=deadline, reserved_units=1)
            batch.append((task, row.lastrowid, deadline))
        self.checkpoint("council_before_dispatch_commit")
        self.guard()
        return batch

    def observe(self, batch):
        if self.guard()["cancelled"]:
            return  # The cancellation transaction on the next step owns these attempts.
        remaining = max(0, (batch[0][2] - time.time_ns()) / 1e9)
        deadline = time.monotonic() + remaining
        stop = Event()
        barrier = Barrier(len(batch)) if len(batch) > 1 and batch[0][0]["kind"] == "research" else None
        with ThreadPoolExecutor(max_workers=len(batch), thread_name_prefix="arc-fixture") as pool:
            futures = []
            for task, attempt, _ in batch:
                packet = self.state.packet(task)
                def read(checksum, task_id=task["id"], context=task["context_id"]):
                    return packet_read(self.state.study.root, task_id, context, checksum)
                futures.append((attempt, pool.submit(workers.run, packet, self.config["case"], task["slot"],
                                                     read, barrier, stop, deadline)))
            pending = {future for _, future in futures}
            while pending:
                _, pending = wait(pending, timeout=0.02, return_when=FIRST_COMPLETED)
                if pending and self.state.run()["cancelled"]:
                    stop.set()
                    if barrier is not None:
                        barrier.abort()
            observations = [(attempt, future.result()) for attempt, future in futures]
        with transaction(self.db):
            self.guard()
            for attempt, item in observations:
                raw_sha = self.state.publish(item.raw[:workers.RESULT_LIMIT])
                fields = (item.state, raw_sha, len(item.raw), digest(item.raw), item.start_ns, item.end_ns, item.pid, item.tid)
                self.db.execute("""UPDATE council_attempts SET state='READY',observed_state=?,raw_sha256=?,
                    raw_length=?,full_raw_sha256=?,worker_start_ns=?,worker_end_ns=?,worker_pid=?,worker_tid=?
                    WHERE id=?""", (*fields, attempt))
                self.state.event("WORKER_OBSERVED", attempt=attempt, observation=item.state,
                                 raw_sha256=raw_sha, full_raw_sha256=fields[3], bytes=len(item.raw),
                                 retained_bytes=min(len(item.raw), workers.RESULT_LIMIT), start_ns=item.start_ns,
                                 end_ns=item.end_ns, pid=item.pid, tid=item.tid, clock="perf_counter_ns")
            self.checkpoint("council_before_observation_commit")
            self.guard()

    def apply_results(self):
        for row in self.db.execute("SELECT * FROM council_attempts WHERE state='READY' ORDER BY id").fetchall():
            task = self.state.task(row["task_id"])
            raw = self.state.observed_bytes(row)
            outcome, problem = row["observed_state"], None
            if outcome == "RESULT":
                try:
                    if row["raw_length"] != len(raw):
                        raise ArcError("INVALID_WORKER_RESULT", "Worker result exceeds byte limit")
                    record = workers.validate(raw, self.state.packet(task))
                except ArcError as error:
                    if error.reason != "INVALID_WORKER_RESULT":
                        raise
                    outcome, problem = "INVALID", str(error)
                else:
                    self.commit_result(task, row, record)
                    outcome = "COMMITTED"
            if outcome != "COMMITTED":
                retry = outcome in RETRYABLE and row["ordinal"] < self.config["attempt_limit"]
                self.db.execute("UPDATE council_tasks SET state=? WHERE id=?",
                                ("PENDING" if retry else "FAILED", task["id"]))
                self.state.event("ATTEMPT_FAILED", attempt=row["id"], task=task["id"], outcome=outcome,
                                 reason=problem or outcome, retry=retry, raw_sha256=row["raw_sha256"])
            usage = ("UNKNOWN", "HELD", None) if outcome == "UNKNOWN" else ("KNOWN_FIXTURE", "CLOSED", 1)
            self.db.execute("""UPDATE council_attempts SET state=?,result_error=?,usage_state=?,reservation=?,
                               fixture_units=? WHERE id=?""",
                            (outcome, problem or (outcome if outcome != "COMMITTED" else None), *usage, row["id"]))

    def commit_result(self, task, attempt, record):
        raw_sha = attempt["raw_sha256"]
        if task["kind"] == "review":
            self.db.execute("INSERT INTO council_reviews VALUES(?,?,?,?,?,?,?)",
                            (task["id"], task["submission_sha256"], task["actor"], task["role"],
                             task["context_id"], record["vote"], raw_sha))
            for ordinal, issue in enumerate(record["issues"]):
                self.db.execute("INSERT INTO council_issues VALUES(?,?,?,'OPEN',?,?)",
                                (task["id"], ordinal, issue["severity"], issue["detail"], issue["evidence"]))
        self.db.execute("UPDATE council_tasks SET state='DONE',result_sha256=? WHERE id=?", (raw_sha, task["id"]))
        self.state.event("RESULT_COMMITTED", actor=task["actor"], task=task["id"], attempt=attempt["id"],
                         role=task["role"], submission=task["submission_sha256"], result_sha256=raw_sha)

    def finish_cancelled(self):
        for row in self.db.execute("SELECT * FROM council_attempts WHERE state IN ('RUNNING','READY')").fetchall():
            unknown = row["observed_state"] == "UNKNOWN"
            usage = ("UNKNOWN", "HELD", None) if unknown else ("KNOWN_FIXTURE", "CLOSED", 1)
            self.db.execute("""UPDATE council_attempts SET state='CANCELLED',usage_state=?,reservation=?,
                               fixture_units=?,result_error='Cancelled by operator' WHERE id=?""", (*usage, row["id"]))
            self.state.event("ATTEMPT_CANCELLED", attempt=row["id"], task=row["task_id"], usage_state=usage[0])
        self.db.execute("UPDATE council_tasks SET state='CANCELLED' WHERE state IN ('PENDING','RUNNING')")
        self.finish("CANCELLED")

    def finish(self, reason):
        run = self.guard()
        if run["cancelled"] and reason != "CANCELLED":
            raise ArcError("CANCELLED", "Cancellation supersedes the proposed gate", exit_code=2)
        self.state.verify()
        submission = self.state.submission()
        receipt = uuid4().hex
        document = self.state.gate_document(reason, receipt, submission)
        gate_sha = self.state.document(document)
        self.db.execute("INSERT INTO council_decision VALUES(1,?,?,?,?)",
                        (reason, receipt, document["submission_sha256"], gate_sha))
        self.state.event("GATE", reason=reason, receipt=receipt, gate_sha256=gate_sha,
                         submission=document["submission_sha256"])
        if not self.inventory_advanced:
            self.state.record_orphans()
        self.guard()
        self.db.execute("UPDATE council_run SET lease_token=NULL,lease_until_ns=0 WHERE id=1")


def execute(path, checkpoint, lease_seconds):
    with open_study(path, write=True) as study:
        require_council(study)
        Controller(State(study), checkpoint, lease_seconds).run()
    return status(path)


def require_council(study):
    if not has_tables(study):
        raise ArcError("UNSUPPORTED_OPERATION", "This operation requires an initialized council fixture")
