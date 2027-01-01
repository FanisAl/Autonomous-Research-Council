from contextlib import contextmanager
from functools import partial
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from . import artifacts, inventory
from .box import CHECKER, FIXTURE
from .common import ACTOR, ArcError, digest, encode, safe_entry


DB_NAME = "study.sqlite3"
SCHEMA_VERSION = 1
MAX_ATTEMPTS = 4
SQL = (
    """CREATE TABLE artifacts (
        sha256 TEXT PRIMARY KEY NOT NULL, size INTEGER NOT NULL CHECK (size >= 0),
        path TEXT NOT NULL UNIQUE
    )""",
    """CREATE TABLE intent (
        id INTEGER PRIMARY KEY CHECK (id = 1), run_id TEXT NOT NULL UNIQUE,
        request_key TEXT NOT NULL, payload_sha256 TEXT NOT NULL, case_name TEXT NOT NULL,
        case_sha256 TEXT NOT NULL REFERENCES artifacts(sha256),
        source_sha256 TEXT NOT NULL REFERENCES artifacts(sha256),
        checker TEXT NOT NULL, revision INTEGER NOT NULL CHECK (revision IN (0, 1))
    )""",
    """CREATE TABLE attempts (
        attempt_id INTEGER PRIMARY KEY, intent_id INTEGER NOT NULL REFERENCES intent(id),
        token TEXT NOT NULL UNIQUE, revision INTEGER NOT NULL, lease_until_ns INTEGER NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('RUNNING', 'INTERRUPTED', 'FAILED', 'COMMITTED')),
        usage_state TEXT NOT NULL CHECK (usage_state IN ('KNOWN_ZERO', 'UNKNOWN')),
        model_calls INTEGER, reservation TEXT NOT NULL CHECK (reservation IN ('HELD', 'CLOSED')),
        reason TEXT NOT NULL,
        CHECK ((usage_state = 'KNOWN_ZERO' AND model_calls IS NOT NULL AND model_calls = 0)
          OR (usage_state = 'UNKNOWN' AND model_calls IS NULL AND reservation = 'HELD'))
    )""",
    """CREATE TABLE outcome (
        id INTEGER PRIMARY KEY REFERENCES intent(id) CHECK (id = 1),
        attempt_id INTEGER NOT NULL UNIQUE REFERENCES attempts(attempt_id),
        receipt_id TEXT NOT NULL UNIQUE,
        checks_sha256 TEXT NOT NULL REFERENCES artifacts(sha256),
        dossier_sha256 TEXT NOT NULL REFERENCES artifacts(sha256),
        manifest_sha256 TEXT NOT NULL REFERENCES artifacts(sha256)
    )""",
    """CREATE TABLE events (
        seq INTEGER PRIMARY KEY,
        action TEXT NOT NULL, actor TEXT NOT NULL, at_ns INTEGER NOT NULL,
        attempt_id INTEGER REFERENCES attempts(attempt_id),
        payload_sha256 TEXT NOT NULL, detail TEXT NOT NULL
    )""",
)


def payload_digest(name, case_sha256, source_sha256, checker):
    return digest(encode({"fixture": FIXTURE, "mode": "fixture", "actor": ACTOR, "case_name": name,
                          "case_sha256": case_sha256, "source_sha256": source_sha256, "checker": checker}))


def intent_payload_matches(intent):
    observed = payload_digest(intent["case_name"], intent["case_sha256"], intent["source_sha256"], intent["checker"])
    return observed == intent["payload_sha256"]


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def check_references(db):
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ArcError("BROKEN_REFERENCE", "SQLite contains a broken foreign-key reference")


def has_table(study, name):
    return study.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


@contextmanager
def open_study(path, *, write=False, create=False):
    root = Path(path).absolute()
    if create:
        root.mkdir(parents=True, exist_ok=True)
    file = root / DB_NAME
    present = safe_entry(root, "directory", missing=True) and safe_entry(file, "file", missing=True)
    if not present and not create:
        raise ArcError("UNINITIALIZED_STUDY", "No initialized study database is available")
    if not present:
        allowed = {DB_NAME, f"{DB_NAME}-journal", "blobs"}
        if any(entry.name not in allowed for entry in root.iterdir()):
            raise ArcError("UNRECOGNIZED_STUDY", "Study directory contains unrelated entries")
    if write:
        safe_entry(root / f"{DB_NAME}-journal", "file", missing=True)
    mode = "rwc" if create else "rw" if write else "ro"
    db = sqlite3.connect(f"{file.as_uri()}?mode={mode}", uri=True, timeout=5, isolation_level=None)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if write:
            db.execute("PRAGMA synchronous=FULL")
        # Schema creation is serialized across independent local CLI processes.
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if create and version == 0:
            with transaction(db):
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    if db.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone() is not None:
                        raise ArcError("SCHEMA_MISMATCH", "Existing database has an unknown schema")
                    for statement in SQL:
                        db.execute(statement)
                    db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                    version = SCHEMA_VERSION
        if version != SCHEMA_VERSION:
            raise ArcError("SCHEMA_MISMATCH", f"Unsupported study schema version {version}")
        # Hold a read snapshot for multi-query status and replay.
        if not write:
            db.execute("BEGIN")
        check_references(db)
        yield Study(root, db)
    finally:
        db.close()


class Study:
    def __init__(self, root, db):
        self.root = root
        self.db = db

    def intent(self, *, required=True):
        row = self.db.execute("SELECT * FROM intent WHERE id=1").fetchone()
        if row is None and required:
            raise ArcError("UNINITIALIZED_STUDY", "The study has no committed intent")
        return row

    def outcome(self):
        return self.db.execute("SELECT * FROM outcome WHERE id=1").fetchone()

    def attempts(self):
        return self.db.execute("SELECT * FROM attempts ORDER BY attempt_id").fetchall()

    def read_artifact(self, sha256):
        row = self.db.execute("SELECT size,path FROM artifacts WHERE sha256=?", (sha256,)).fetchone()
        if row is None:
            raise ArcError("BROKEN_REFERENCE", f"No registered artifact: {sha256}")
        return artifacts.load(self.root, sha256, row["size"], row["path"])

    def register(self, artifact):
        artifacts.load(self.root, artifact.sha256, artifact.size, artifact.path)
        self.db.execute(
            "INSERT INTO artifacts VALUES (?, ?, ?) ON CONFLICT(sha256) DO NOTHING",
            (artifact.sha256, artifact.size, artifact.path),
        )
        self.read_artifact(artifact.sha256)

    def event(self, intent, action, attempt, **detail):
        self.db.execute(
            "INSERT INTO events(action,actor,at_ns,attempt_id,payload_sha256,detail) VALUES (?,?,?,?,?,?)",
            (action, ACTOR, time.time_ns(), attempt, intent["payload_sha256"], encode(detail).decode()),
        )

    def recovery_event_once(self, intent, action, **detail):
        record = encode(detail).decode()
        if self.db.execute("SELECT 1 FROM events WHERE action=? AND detail=? LIMIT 1", (action, record)).fetchone() is None:
            self.event(intent, action, None, **detail)

    def record_orphans(self, intent):
        self.db.execute("CREATE INDEX IF NOT EXISTS orphan_event_lookup ON events(action,detail)")
        inventory.scan(self, partial(self.recovery_event_once, intent))

    def deny(self, intent, reason, message, *, exit_code=1, attempt=None, **details):
        self.event(intent, "DENIED", attempt, reason=reason, **details)
        return ArcError(reason, message, exit_code=exit_code,
                        run_id=intent["run_id"], expected_revision=intent["revision"], **details)

    def begin(self, *, name=None, case=None, source=None, request_key=None, expected_revision=0,
              lease_seconds, checkpoint):
        with transaction(self.db):
            if any(has_table(self, table) for table in ("council_run", "literature_run", "m3_run", "m5_run")):
                raise ArcError("REQUEST_CONFLICT", "The study already belongs to a different ARC mode")
            intent = self.intent(required=name is None)
            new = intent is None
            if not new and not intent_payload_matches(intent):
                return self.deny(intent, "INTEGRITY_MISMATCH", "Intent payload digest differs from its stored inputs")
            if name is not None:
                payload = payload_digest(name, digest(case), digest(source), CHECKER)
                key = request_key or payload
                if new:
                    if expected_revision != 0:
                        raise ArcError("STALE_REVISION", "A new study requires revision zero")
                    case_blob = artifacts.publish(self.root, case)
                    source_blob = artifacts.publish(self.root, source)
                    self.register(case_blob)
                    self.register(source_blob)
                    self.db.execute(
                        """INSERT INTO intent(id,run_id,request_key,payload_sha256,case_name,case_sha256,source_sha256,checker,revision)
                           VALUES (1,?,?,?,?,?,?,?,0)""",
                        (uuid4().hex, key, payload, name, case_blob.sha256, source_blob.sha256, CHECKER),
                    )
                    intent = self.intent()
                    self.record_orphans(intent)
                elif (key, payload) != (intent["request_key"], intent["payload_sha256"]):
                    return self.deny(intent, "REQUEST_CONFLICT", "The study is bound to another intent",
                                     requested_key=key, requested_payload_sha256=payload)
            if self.outcome() is not None:
                self.record_orphans(intent)
                return None
            if name is not None and expected_revision != intent["revision"]:
                return self.deny(intent, "STALE_REVISION", "The expected revision does not match", requested_revision=expected_revision)
            if intent["checker"] != CHECKER:
                return self.deny(intent, "CHECKER_UNAVAILABLE", "The pinned checker version is unavailable", exit_code=2)

            attempts = self.attempts()
            now = time.time_ns()
            if attempts:
                previous = attempts[-1]
                attempt_id = previous["attempt_id"]
                if any(row["usage_state"] == "UNKNOWN" for row in attempts):
                    return self.deny(intent, "UNRESOLVED_USAGE", "Unknown usage retains its reservation",
                                     exit_code=2, attempt=attempt_id, model_calls=None, reservation="HELD", usage_state="UNKNOWN")
                if previous["status"] == "FAILED":
                    self.record_orphans(intent)
                    return self.deny(intent, previous["reason"], "The frozen inputs have a recorded failure",
                                     attempt=attempt_id)
                if previous["status"] == "RUNNING":
                    if previous["lease_until_ns"] > now:
                        return self.deny(intent, "ACTIVE_LEASE", "A worker still holds the lease",
                                         exit_code=2, attempt=attempt_id)
                    self.db.execute("UPDATE attempts SET status='INTERRUPTED',reservation='CLOSED',reason='LEASE_EXPIRED' WHERE attempt_id=?",
                                    (attempt_id,))
                    self.event(intent, "INTERRUPTED", attempt_id, reason="LEASE_EXPIRED", model_calls=0)
            if len(attempts) >= MAX_ATTEMPTS:
                self.record_orphans(intent)
                return self.deny(intent, "ATTEMPT_LIMIT", "Fixture retry limit reached", exit_code=2)

            token = uuid4().hex
            until = now + int(lease_seconds * 1_000_000_000)
            row = self.db.execute(
                """INSERT INTO attempts(intent_id,token,revision,lease_until_ns,status,usage_state,model_calls,reservation,reason)
                   VALUES (1,?,?,?,'RUNNING','KNOWN_ZERO',0,'HELD','DISPATCHED')""",
                (token, intent["revision"], until),
            )
            attempt_id = row.lastrowid
            self.event(intent, "DISPATCH", attempt_id, lease_until_ns=until, revision=intent["revision"], model_calls=0)
            if new:
                checkpoint("before_intent_commit")
        return attempt_id, token

    def live_attempt(self, intent, attempt_id, token):
        row = self.db.execute("SELECT * FROM attempts ORDER BY attempt_id DESC LIMIT 1").fetchone()
        return (row is not None and row["attempt_id"] == attempt_id and row["token"] == token
                and row["status"] == "RUNNING" and row["lease_until_ns"] > time.time_ns()
                and row["revision"] == intent["revision"] and row["usage_state"] == "KNOWN_ZERO")

    def publish_documents(self, attempt, contents):
        attempt_id, token = attempt
        # A retired worker cannot create final files during a recovery inventory.
        with transaction(self.db):
            intent = self.intent()
            if not self.live_attempt(intent, attempt_id, token) or self.outcome() is not None:
                raise ArcError("STALE_LEASE", "The publication lease is no longer current")
            return {name: artifacts.publish(self.root, data) for name, data in contents.items()}

    def complete(self, attempt, checks, documents):
        attempt_id, token = attempt
        with transaction(self.db):
            intent = self.intent()
            if not self.live_attempt(intent, attempt_id, token) or self.outcome() is not None:
                return self.deny(intent, "STALE_LEASE", "The outcome lease is no longer current", attempt=attempt_id)
            for artifact in documents.values():
                self.register(artifact)
            # Registration can block on I/O. Fence against expiry again before the outcome write.
            if not self.live_attempt(intent, attempt_id, token):
                return self.deny(intent, "STALE_LEASE", "The outcome lease expired before commit", attempt=attempt_id)
            self.db.execute(
                "INSERT INTO outcome VALUES (1,?,?,?,?,?)",
                (attempt_id, uuid4().hex, documents["checks"].sha256, documents["dossier"].sha256,
                 documents["scientific_manifest"].sha256),
            )
            self.db.execute("UPDATE intent SET revision=1 WHERE id=1")
            self.db.execute("UPDATE attempts SET status='COMMITTED', reservation='CLOSED', reason=? WHERE attempt_id=?",
                            (checks["reason"], attempt_id))
            self.event(intent, "OUTCOME", attempt_id, reason=checks["reason"], execution=checks["execution"],
                       snapshot_sha256=documents["scientific_manifest"].sha256)
            self.record_orphans(intent)
        return None

    def failed(self, attempt, error):
        attempt_id, token = attempt
        with transaction(self.db):
            intent = self.intent()
            if not self.live_attempt(intent, attempt_id, token):
                return self.deny(intent, "STALE_LEASE", "The failed worker no longer holds the lease", attempt=attempt_id)
            self.db.execute("UPDATE attempts SET status='FAILED', reservation='CLOSED', reason=? WHERE attempt_id=?",
                            (error.reason, attempt_id))
            self.event(intent, "FAILED", attempt_id, reason=error.reason, message=str(error))
            self.record_orphans(intent)
        return error

