"""Persisted fixture council contract and checks shared by the CLI and scheduler."""
import time
from uuid import uuid4

from . import artifacts, inventory
from .common import ArcError, decode, digest, encode, is_digest
from .fixture_workers import AUTHOR, CASES, EDITOR, RESULT_LIMIT, REVIEW_ROLES, validate


VERSION = 1
PROFILE = "council-demo"
QUESTION = encode({"origin": "fixture", "prompt": "Report synthetic input assumptions and limitations."})
QUESTION_SHA = digest(QUESTION)
RETRYABLE = {"INTERRUPTED", "TIMEOUT", "PROVIDER_ERROR"}
FAILURES = {
    "INVALID": "INVALID_WORKER_RESULT", "UNKNOWN": "UNKNOWN_USAGE",
    "TIMEOUT": "TIMEOUT", "PROVIDER_ERROR": "PROVIDER_ERROR", "INTERRUPTED": "ATTEMPT_LIMIT",
}
OBSERVED_STATES = {"RESULT", "TIMEOUT", "PROVIDER_ERROR", "UNKNOWN", "UNAVAILABLE", "CANCELLED"}
SCHEMA = (
    """CREATE TABLE council_run (
        id INTEGER PRIMARY KEY CHECK(id=1), schema_version INTEGER NOT NULL,
        run_id TEXT NOT NULL UNIQUE, config_sha256 TEXT NOT NULL REFERENCES artifacts(sha256),
        created_ns INTEGER NOT NULL, lease_token TEXT, lease_until_ns INTEGER NOT NULL DEFAULT 0,
        cancelled INTEGER NOT NULL DEFAULT 0 CHECK(cancelled IN (0,1))
    )""",
    """CREATE TABLE council_submissions (
        revision INTEGER PRIMARY KEY, sha256 TEXT NOT NULL UNIQUE REFERENCES artifacts(sha256),
        author TEXT NOT NULL, created_ns INTEGER NOT NULL
    )""",
    """CREATE TABLE council_tasks (
        id TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('research','review','editor')),
        slot INTEGER NOT NULL, revision INTEGER NOT NULL, actor TEXT NOT NULL, role TEXT NOT NULL,
        context_id TEXT NOT NULL UNIQUE, submission_sha256 TEXT REFERENCES council_submissions(sha256),
        packet_sha256 TEXT NOT NULL REFERENCES artifacts(sha256),
        state TEXT NOT NULL CHECK(state IN ('PENDING','RUNNING','DONE','FAILED','CANCELLED')),
        result_sha256 TEXT REFERENCES artifacts(sha256), created_ns INTEGER NOT NULL,
        UNIQUE(kind,slot,revision)
    )""",
    """CREATE TABLE council_attempts (
        id INTEGER PRIMARY KEY, task_id TEXT NOT NULL REFERENCES council_tasks(id), ordinal INTEGER NOT NULL,
        batch_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('RUNNING','READY','COMMITTED','INVALID','INTERRUPTED',
            'TIMEOUT','PROVIDER_ERROR','UNKNOWN','UNAVAILABLE','CANCELLED')),
        reservation TEXT NOT NULL CHECK(reservation IN ('HELD','CLOSED')),
        usage_state TEXT NOT NULL CHECK(usage_state IN ('PENDING','KNOWN_FIXTURE','UNKNOWN')),
        fixture_units INTEGER,
        deadline_ns INTEGER NOT NULL, registered_ns INTEGER NOT NULL,
        raw_sha256 TEXT REFERENCES artifacts(sha256), raw_length INTEGER, full_raw_sha256 TEXT,
        result_error TEXT, observed_state TEXT, worker_start_ns INTEGER, worker_end_ns INTEGER,
        worker_pid INTEGER, worker_tid INTEGER, UNIQUE(task_id,ordinal),
        CHECK ((usage_state='KNOWN_FIXTURE' AND fixture_units IN (0,1))
            OR (usage_state IN ('PENDING','UNKNOWN') AND fixture_units IS NULL AND reservation='HELD'))
    )""",
    """CREATE TABLE council_reviews (
        task_id TEXT PRIMARY KEY NOT NULL REFERENCES council_tasks(id),
        submission_sha256 TEXT NOT NULL REFERENCES council_submissions(sha256),
        actor TEXT NOT NULL CHECK(actor<>'fixture-author'), role TEXT NOT NULL,
        context_id TEXT NOT NULL UNIQUE, vote TEXT NOT NULL CHECK(vote IN ('ACCEPT','REVISE','REJECT')),
        result_sha256 TEXT NOT NULL REFERENCES artifacts(sha256),
        UNIQUE(submission_sha256,role), UNIQUE(submission_sha256,actor)
    )""",
    """CREATE TABLE council_issues (
        task_id TEXT NOT NULL REFERENCES council_reviews(task_id), ordinal INTEGER NOT NULL,
        severity TEXT NOT NULL CHECK(severity IN ('CRITICAL','MAJOR','MINOR')),
        status TEXT NOT NULL CHECK(status='OPEN'), detail TEXT NOT NULL,
        evidence_sha256 TEXT NOT NULL REFERENCES artifacts(sha256), PRIMARY KEY(task_id,ordinal)
    )""",
    """CREATE TABLE council_decision (
        id INTEGER PRIMARY KEY CHECK(id=1), reason TEXT NOT NULL, receipt TEXT NOT NULL UNIQUE,
        submission_sha256 TEXT REFERENCES council_submissions(sha256),
        record_sha256 TEXT NOT NULL REFERENCES artifacts(sha256)
    )""",
    """CREATE TABLE council_events (
        seq INTEGER PRIMARY KEY, action TEXT NOT NULL, at_ns INTEGER NOT NULL,
        actor TEXT NOT NULL, detail TEXT NOT NULL
    )""",
    """CREATE TRIGGER council_submission_no_update BEFORE UPDATE ON council_submissions
        BEGIN SELECT RAISE(ABORT,'Immutable council submission'); END""",
    """CREATE TRIGGER council_submission_no_delete BEFORE DELETE ON council_submissions
        BEGIN SELECT RAISE(ABORT,'Immutable council submission'); END""",
)


def saved_config(args):
    record = {"schema": VERSION, "mode": args.mode, "origin": "fixture", "profile": args.profile,
              "case": args.case, "concurrency": args.concurrency, "budget": args.budget,
              "timeout_ms": args.timeout_ms, "attempt_limit": args.attempt_limit, "revision_limit": args.revision_limit}
    validate_config(record)
    return record


def validate_config(record):
    bounds = {"concurrency": (1, 3), "budget": (1, 100), "attempt_limit": (1, 4),
              "timeout_ms": (50, 5000), "revision_limit": (0, 3)}
    if (set(record) != {"schema", "mode", "origin", "profile", "case", *bounds}
            or type(record["schema"]) is not int or record["schema"] != VERSION
            or record["mode"] != "fixture" or record["origin"] != "fixture"
            or record["profile"] != PROFILE or record["case"] not in CASES
            or any(type(record[key]) is not int or not low <= record[key] <= high
                   for key, (low, high) in bounds.items())):
        raise ArcError("INVALID_CONFIG", "Unsupported fixture configuration or bounds")


def require(condition, message):
    if not condition:
        raise ArcError("SEMANTIC_MISMATCH", message)


def has_tables(study):
    row = study.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='council_run'").fetchone()
    return row is not None


class State:
    def __init__(self, study):
        self.study, self.db = study, study.db

    def run(self):
        row = self.db.execute("SELECT * FROM council_run").fetchone()
        if row is None:
            raise ArcError("UNINITIALIZED_STUDY", "No council intent was committed")
        if row["schema_version"] != VERSION:
            raise ArcError("SCHEMA_MISMATCH", "Unsupported council schema")
        return row

    def config(self):
        config = decode(self.study.read_artifact(self.run()["config_sha256"]), "INVALID_CONFIG")
        validate_config(config)
        return config

    def publish(self, data):
        artifact = artifacts.publish(self.study.root, data)
        self.study.register(artifact)
        return artifact.sha256

    def document(self, data):
        return self.publish(encode(data))

    def event(self, action, actor="fixture-controller", **detail):
        self.db.execute("INSERT INTO council_events(action,at_ns,actor,detail) VALUES (?,?,?,?)",
                        (action, time.time_ns(), actor, encode(detail).decode()))

    def recovery_event_once(self, action, **detail):
        stored = self.db.execute("SELECT 1 FROM council_events WHERE action=? AND detail=? LIMIT 1",
                                 (action, encode(detail).decode())).fetchone()
        if not stored:
            self.event(action, **detail)

    def record_orphans(self):
        self.db.execute("CREATE INDEX IF NOT EXISTS council_recovery_event_lookup ON council_events(action,detail)")
        inventory.scan(self.study, self.recovery_event_once)

    def tasks(self, kind, revision):
        return self.db.execute("SELECT * FROM council_tasks WHERE kind=? AND revision=? ORDER BY slot",
                               (kind, revision)).fetchall()

    def submission(self):
        return self.db.execute("SELECT * FROM council_submissions ORDER BY revision DESC LIMIT 1").fetchone()

    def decision(self):
        return self.db.execute("SELECT * FROM council_decision").fetchone()

    def task(self, task_id):
        return self.db.execute("SELECT * FROM council_tasks WHERE id=?", (task_id,)).fetchone()

    def attempts(self):
        return self.db.execute("SELECT * FROM council_attempts ORDER BY id").fetchall()

    def event_details(self, action):
        return [row["detail"] for row in self.db.execute(
            "SELECT detail FROM council_events WHERE action=? ORDER BY seq", (action,))]

    def packet_spec(self, task):
        binding = task["submission_sha256"]
        allowed = [QUESTION_SHA] if task["kind"] == "research" else [binding]
        if task["kind"] == "editor":
            allowed.extend(row["result_sha256"] for row in self.tasks("review", task["revision"])
                           if row["state"] == "DONE")
        return {"schema": VERSION, "origin": "fixture", "kind": task["kind"], "task_id": task["id"],
                "actor": task["actor"], "role": task["role"], "context_id": task["context_id"],
                "submission": binding, "allowed": allowed}

    def packet(self, task):
        expected = self.packet_spec(task)
        if self.study.read_artifact(task["packet_sha256"]) != encode(expected):
            raise ArcError("PACKET_MISMATCH", "Stored packet differs from the controller scope")
        return expected

    def packet_read(self, task_id, context_id, checksum):
        task = self.task(task_id)
        if (task is None or task["context_id"] != context_id or not is_digest(checksum)
                or checksum not in self.packet(task)["allowed"]):
            raise ArcError("ARTIFACT_DENIED", "Artifact is outside the task context allowlist")
        return self.study.read_artifact(checksum)

    def new_task(self, kind, slot, revision, actor, role, binding=None):
        task = {"id": uuid4().hex, "kind": kind, "slot": slot, "revision": revision, "actor": actor,
                "role": role, "context_id": uuid4().hex, "submission_sha256": binding}
        packet_sha = self.document(self.packet_spec(task))
        self.db.execute(
            """INSERT INTO council_tasks(id,kind,slot,revision,actor,role,context_id,submission_sha256,
                   packet_sha256,state,created_ns) VALUES(?,?,?,?,?,?,?,?,?,'PENDING',?)""",
            (*task.values(), packet_sha, time.time_ns()))
        self.event("TASK_CREATED", task=task["id"], role=role, task_actor=actor,
                   context=task["context_id"], packet_sha256=packet_sha, revision=revision, submission=binding)

    def submission_document(self, revision):
        findings = [validate(self.study.read_artifact(row["result_sha256"]), self.packet(row))["finding"]
                    for row in self.tasks("research", 0)]
        if len(findings) != 3:
            raise ArcError("SEMANTIC_MISMATCH", "Submission requires three fixture results")
        return {"schema": VERSION, "origin": "fixture", "question": QUESTION_SHA, "author": AUTHOR,
                "revision": revision, "findings": findings,
                "limitation": "Synthetic fixture outputs and no scientific disposition"}

    def freeze(self, revision, case):
        binding = self.document(self.submission_document(revision))
        self.db.execute("INSERT INTO council_submissions VALUES(?,?,?,?)",
                        (revision, binding, AUTHOR, time.time_ns()))
        self.event("SUBMISSION_FROZEN", author=AUTHOR, revision=revision, submission=binding)
        if case != "editor-only":
            for slot, role in enumerate(REVIEW_ROLES):
                self.new_task("review", slot, revision, f"fixture-{role}", role, binding)
        return self.submission()

    def review_reason(self, submission, revision_limit):
        binding = submission["sha256"]
        issues = self.db.execute("SELECT DISTINCT severity FROM council_issues WHERE status='OPEN'").fetchall()
        severities = {row["severity"] for row in issues}
        for veto in ("CRITICAL", "MAJOR"):
            if veto in severities:
                return f"UNRESOLVED_{veto}"
        votes = {row["role"]: row["vote"] for row in self.db.execute(
            "SELECT role,vote FROM council_reviews WHERE submission_sha256=?", (binding,))}
        if "REJECT" in votes.values():
            return "REVIEW_REJECTED"
        if set(votes) != set(REVIEW_ROLES):
            return "REVIEW_PENDING"
        if "REVISE" in votes.values():
            return "REVISION_LIMIT" if submission["revision"] >= revision_limit else "REVISE"
        return "FIXTURE_ACCEPTED"

    def next_step(self, config):
        """Derive the next transition from persisted tasks and limits."""
        if self.run()["cancelled"]:
            return "gate", "CANCELLED"
        attempts = self.attempts()
        latest = {row["task_id"]: row for row in attempts}
        submission = self.submission()
        tasks = self.tasks("review", submission["revision"]) if submission else self.tasks("research", 0)
        work = self.task_step(tasks, latest, len(attempts), config)
        if work is not None:
            return work
        if submission is None:
            return "freeze", 0
        editors = self.tasks("editor", submission["revision"])
        if not editors:
            return "editor", submission
        work = self.task_step(editors, latest, len(attempts), config)
        if work is not None:
            return work
        reason = self.review_reason(submission, config["revision_limit"])
        return ("freeze", submission["revision"] + 1) if reason == "REVISE" else ("gate", reason)

    @staticmethod
    def task_step(tasks, latest, reserved, config):
        if any(task["state"] in ("RUNNING", "CANCELLED") for task in tasks):
            return "incomplete", None
        for task in tasks:
            if task["state"] == "FAILED":
                reason = FAILURES.get(latest[task["id"]]["state"])
                if reason:
                    return "gate", reason
        pending = [task for task in tasks if task["state"] == "PENDING"]
        if pending:
            slots = min(config["concurrency"], config["budget"] - reserved)
            return ("dispatch", pending[:slots]) if slots > 0 else ("gate", "BUDGET_EXHAUSTED")
        return None

    def gate_document(self, reason, receipt, submission):
        binding = submission["sha256"] if submission else None
        reviews = [row["result_sha256"] for row in self.db.execute(
            "SELECT result_sha256 FROM council_reviews WHERE submission_sha256=? ORDER BY role", (binding,))]
        editors = self.tasks("editor", submission["revision"]) if submission else ()
        return {"schema": VERSION, "origin": "fixture", "run_id": self.run()["run_id"],
                "config_sha256": self.run()["config_sha256"], "reason": reason, "receipt": receipt,
                "submission_sha256": binding, "reviews": reviews,
                "editor_sha256": editors[0]["result_sha256"] if editors else None,
                "approval_authority": "PI", "pi_approval": None, "scientific_disposition": "NOT_EVALUATED"}

    def verify(self):
        """Verify the frozen intent, persisted execution and any terminal result."""
        config, run = self.config(), self.run()
        intent = encode({"run_id": run["run_id"], "config_sha256": run["config_sha256"]}).decode()
        require(self.event_details("INTENT") == [intent], "Frozen intent binding differs from the original run")
        require(bool(run["lease_token"]) == (run["lease_until_ns"] > 0), "Invalid controller lease state")
        require(len(self.event_details("CANCEL_REQUESTED")) == run["cancelled"],
                "Cancellation flag has no matching operator transition")
        for row in self.db.execute("SELECT sha256 FROM artifacts ORDER BY sha256"):
            self.study.read_artifact(row["sha256"])
        submissions = self.db.execute("SELECT * FROM council_submissions ORDER BY revision").fetchall()
        for revision, sub in enumerate(submissions):
            require(sub["revision"] == revision <= config["revision_limit"], "Invalid submission revision sequence")
            if (self.study.read_artifact(sub["sha256"]) != encode(self.submission_document(sub["revision"]))
                    or sub["author"] != AUTHOR):
                raise ArcError("SEMANTIC_MISMATCH", "Frozen submission differs from committed research")
        tasks = {row["id"]: row for row in self.db.execute("SELECT * FROM council_tasks")}
        require(len(self.tasks("research", 0)) == 3, "The frozen run requires three research tasks")
        required_reviews = 0 if config["case"] == "editor-only" else len(REVIEW_ROLES)
        for sub in submissions:
            require(len(self.tasks("review", sub["revision"])) == required_reviews,
                    "The review tasks differ from the frozen review profile")
        for task in tasks.values():
            self.verify_task(task)
        self.verify_attempts(config, run, tasks)
        decision = self.decision()
        if decision:
            self.verify_gate(decision, config, run)
        else:
            require(not self.event_details("GATE"), "A gate transition is missing its decision row")
        return config

    def verify_attempts(self, config, run, tasks):
        attempts = self.attempts()
        require(len(attempts) <= config["budget"], "Persisted reservations exceed the frozen budget")
        by_task, batches, dispatches = {}, {}, []
        for row in attempts:
            task = tasks[row["task_id"]]
            history = by_task.setdefault(task["id"], [])
            require(row["ordinal"] == len(history) + 1 <= config["attempt_limit"],
                    "Attempt sequence exceeds the frozen attempt limit")
            require(not history or history[-1]["state"] in RETRYABLE, "A final attempt was retried")
            history.append(row)
            batch = batches.setdefault(row["batch_id"], [])
            require(len(batch) < config["concurrency"], "Dispatch exceeded the frozen concurrency limit")
            if batch:
                require(batch[0]["deadline_ns"] == row["deadline_ns"], "Dispatch batch has inconsistent deadlines")
            batch.append(row)
            self.verify_attempt(row, task, run)
            dispatches.append(encode({"task": task["id"], "attempt": row["id"], "ordinal": row["ordinal"],
                                      "role": task["role"], "task_actor": task["actor"], "context": task["context_id"],
                                      "packet_sha256": task["packet_sha256"], "batch_id": row["batch_id"],
                                      "deadline_ns": row["deadline_ns"], "reserved_units": 1}).decode())
        require(dispatches == self.event_details("DISPATCH"), "Dispatch history differs from durable reservations")
        for task in tasks.values():
            history = by_task.get(task["id"], ())
            last = history[-1] if history else None
            attempt_state = last["state"] if last else None
            retrying = attempt_state in RETRYABLE and last["ordinal"] < config["attempt_limit"]
            possible = {
                "PENDING": last is None or retrying,
                "RUNNING": attempt_state in ("RUNNING", "READY"),
                "DONE": attempt_state == "COMMITTED",
                "FAILED": attempt_state in {*FAILURES, "UNAVAILABLE"} and not retrying,
                "CANCELLED": run["cancelled"] and (last is None or retrying or attempt_state == "CANCELLED"),
            }
            require(possible[task["state"]], "Task state is inconsistent with its last attempt")

    def verify_attempt(self, attempt, task, run):
        status, observed = attempt["state"], attempt["observed_state"]
        actual = (attempt["usage_state"], attempt["reservation"], attempt["fixture_units"])
        if status in ("RUNNING", "READY"):
            expected = ("PENDING", "HELD", None)
            require(run["lease_token"], "Unsettled attempt has no controller lease")
        elif status == "UNKNOWN" or (status == "CANCELLED" and observed == "UNKNOWN"):
            expected = ("UNKNOWN", "HELD", None)
        else:
            expected = ("KNOWN_FIXTURE", "CLOSED", 1)
        require(actual == expected, "Attempt usage or reservation is inconsistent with its outcome")
        if status in ("RUNNING", "INTERRUPTED"):
            require(observed is None, "Unobserved attempt has an outcome")
        elif status in ("COMMITTED", "INVALID"):
            require(observed == "RESULT", "Normalized attempt has no result observation")
        elif status == "READY" or (status == "CANCELLED" and observed is not None):
            require(observed in OBSERVED_STATES, "Invalid durable worker observation")
        elif status != "CANCELLED":
            require(observed == status, "Worker observation differs from the attempt outcome")
        if status == "CANCELLED":
            require(run["cancelled"], "Cancelled attempt has no cancellation request")
        if observed is None:
            require(attempt["raw_sha256"] is None, "Unobserved attempt has a raw result")
            return
        data = self.observed_bytes(attempt)
        if observed != "RESULT":
            require(data == encode({"origin": "fixture", "fixture_event": observed}),
                    "Worker failure is inconsistent with the retained observation")
        if status == "INVALID" and attempt["raw_length"] <= RESULT_LIMIT:
            try:
                validate(data, self.packet(task))
            except ArcError as error:
                if error.reason != "INVALID_WORKER_RESULT":
                    raise
            else:
                raise ArcError("SEMANTIC_MISMATCH", "A valid worker result was recorded as invalid")

    def observed_bytes(self, attempt):
        data = self.study.read_artifact(attempt["raw_sha256"])
        length = attempt["raw_length"]
        if (type(length) is not int or length < 0 or len(data) != min(length, RESULT_LIMIT)
                or not is_digest(attempt["full_raw_sha256"])
                or (length <= RESULT_LIMIT and attempt["raw_sha256"] != attempt["full_raw_sha256"])):
            raise ArcError("SEMANTIC_MISMATCH", "Attempt bytes do not match the recorded observation")
        return data

    def verify_task(self, task):
        binding = self.db.execute("SELECT sha256 FROM council_submissions WHERE revision=?",
                                  (task["revision"],)).fetchone()
        slot, revision, kind = task["slot"], task["revision"], task["kind"]
        if kind == "research":
            valid = 0 <= slot < 3 and revision == 0 and task["submission_sha256"] is None
            identity = (f"fixture-research-{slot}", "researcher")
        else:
            valid = binding is not None and task["submission_sha256"] == binding["sha256"]
            if kind == "review" and 0 <= slot < len(REVIEW_ROLES):
                identity = (f"fixture-{REVIEW_ROLES[slot]}", REVIEW_ROLES[slot])
            else:
                identity = (EDITOR, "editor")
                valid = valid and kind == "editor" and slot == 0
        if not valid or (task["actor"], task["role"]) != identity:
            raise ArcError("PACKET_MISMATCH", "Task identity or submission binding is invalid")
        packet = self.packet(task)
        review = self.db.execute("SELECT * FROM council_reviews WHERE task_id=?", (task["id"],)).fetchone()
        if task["state"] != "DONE":
            if review or task["result_sha256"]:
                raise ArcError("SEMANTIC_MISMATCH", "Uncommitted task has trusted output")
            return
        source = self.db.execute(
            "SELECT raw_sha256 FROM council_attempts WHERE task_id=? AND state='COMMITTED'", (task["id"],)).fetchall()
        if [row["raw_sha256"] for row in source] != [task["result_sha256"]]:
            raise ArcError("SEMANTIC_MISMATCH", "Task output is not bound to a single committed attempt")
        record = validate(self.study.read_artifact(task["result_sha256"]), packet)
        if task["kind"] != "review":
            return
        expected_review = (task["id"], record["submission"], record["actor"], record["role"],
                           record["context_id"], record["vote"], task["result_sha256"])
        actual = self.db.execute("SELECT severity,status,detail,evidence_sha256 FROM council_issues "
                                 "WHERE task_id=? ORDER BY ordinal", (task["id"],))
        expected_issues = [(issue["severity"], "OPEN", issue["detail"], issue["evidence"]) for issue in record["issues"]]
        if not review or tuple(review) != expected_review or [tuple(row) for row in actual] != expected_issues:
            raise ArcError("SEMANTIC_MISMATCH", "Normalized review or issues differ from the committed report")

    def verify_gate(self, decision, config, run):
        require(not run["lease_token"], "A terminal gate still has a controller lease")
        if run["cancelled"]:
            unfinished = self.db.execute("SELECT 1 FROM council_tasks WHERE state IN ('PENDING','RUNNING')").fetchone()
            require(not unfinished, "Cancellation has not settled all pending tasks")
        step, reason = self.next_step(config)
        require(step == "gate" and decision["reason"] == reason,
                "Stored decision reason is unsupported by the controller state")
        if reason == "FIXTURE_ACCEPTED":
            require(not self.db.execute("SELECT 1 FROM council_attempts WHERE reservation='HELD'").fetchone(),
                    "Fixture acceptance has an unsettled reservation")
        submission = self.submission()
        expected = self.gate_document(reason, decision["receipt"], submission)
        if (decision["submission_sha256"] != expected["submission_sha256"]
                or self.study.read_artifact(decision["record_sha256"]) != encode(expected)):
            raise ArcError("SEMANTIC_MISMATCH", "Gate receipt differs from the current frozen input")
        event = {"reason": reason, "receipt": decision["receipt"], "gate_sha256": decision["record_sha256"],
                 "submission": decision["submission_sha256"]}
        require(self.event_details("GATE") == [encode(event).decode()], "Gate decision differs from the committed transition")
