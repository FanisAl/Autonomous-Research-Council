from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import os
import sqlite3
import time

from . import artifacts, box, inventory, m5_store
from .common import AUTHORITY, ArcError, decode, digest, encode, is_digest, read_limited, safe_entry
from .council_state import State, has_tables
from .store import DB_NAME, check_references, has_table, intent_payload_matches, open_study


BACKUP_MANIFEST = "backup.json"
DATABASE_LIMIT = 16 * 1024 * 1024


@dataclass
class Bundle:
    intent: sqlite3.Row
    outcome: sqlite3.Row | None
    references: dict
    checks: dict | None
    contents: dict

    @property
    def snapshot_sha256(self):
        return self.references.get("scientific_manifest")


def inspect(study, expected_snapshot=None):
    if study.db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise ArcError("DATABASE_INTEGRITY", "SQLite quick_check failed")
    check_references(study.db)
    intent = study.intent()
    references = {"case": intent["case_sha256"], "source": intent["source_sha256"]}
    if not intent_payload_matches(intent):
        raise ArcError("INTEGRITY_MISMATCH", "Intent payload digest differs from its stored inputs")
    outcome = study.outcome()
    if outcome is not None:
        references.update(checks=outcome["checks_sha256"], dossier=outcome["dossier_sha256"],
                          scientific_manifest=outcome["manifest_sha256"])
    snapshot = references.get("scientific_manifest")
    if expected_snapshot is not None and snapshot != expected_snapshot:
        raise ArcError("SNAPSHOT_MISMATCH", "The study differs from the supplied snapshot digest")
    contents = {name: study.read_artifact(sha256) for name, sha256 in references.items()}
    checks = None
    if outcome is not None:
        attempts = study.attempts()
        if (intent["revision"] != 1 or not attempts or attempts[-1]["attempt_id"] != outcome["attempt_id"]
                or attempts[-1]["status"] != "COMMITTED"):
            raise ArcError("INTEGRITY_MISMATCH", "Outcome, committed attempt, and revision disagree")
        checks = decode(contents["checks"], "INTEGRITY_MISMATCH")
        manifest = decode(contents["scientific_manifest"], "INTEGRITY_MISMATCH")
        try:
            recorded = {key: value for key, value in references.items() if key != "scientific_manifest"}
            projection = box.science_manifest(intent["checker"], checks, recorded)
        except (KeyError, TypeError) as error:
            raise ArcError("INTEGRITY_MISMATCH", "Malformed scientific records") from error
        if (manifest != projection or checks.get("checker") != intent["checker"] or checks.get("origin") != "fixture"
                or checks.get("approval_authority") != AUTHORITY or checks.get("model_calls") != 0):
            raise ArcError("INTEGRITY_MISMATCH", "Manifest and recorded artifacts disagree")
    elif intent["revision"] != 0:
        raise ArcError("INTEGRITY_MISMATCH", "An incomplete intent has a committed revision")
    return Bundle(intent, outcome, references, checks, contents)


def replay(bundle):
    if bundle.intent["checker"] != box.CHECKER:
        raise ArcError("CHECKER_UNAVAILABLE", "The pinned checker cannot replay this study",
                       integrity="OK", replay="UNAVAILABLE")
    if bundle.outcome is None:
        raise ArcError("NO_OUTCOME", "No recorded scientific disposition is available",
                       integrity="OK", replay="UNAVAILABLE")
    try:
        rederived = box.evaluate(bundle.contents["case"], bundle.contents["source"])
    except ArcError as error:
        raise ArcError("SEMANTIC_MISMATCH", "Persisted inputs cannot produce the recorded disposition",
                       integrity="OK", replay="FAIL") from error
    new_checks = encode(rederived)
    new_dossier = box.dossier(rederived, digest(new_checks), bundle.references["case"])
    if new_checks != bundle.contents["checks"] or new_dossier != bundle.contents["dossier"]:
        raise ArcError("SEMANTIC_MISMATCH", "Exact re-evaluation differs from the recorded scientific evidence",
                       integrity="OK", replay="FAIL", recomputed_scientific=box.dispositions(rederived))
    return box.dispositions(rederived)


def verification(path, check, expected_snapshot):
    if expected_snapshot is not None and not is_digest(expected_snapshot):
        raise ArcError("INVALID_ARGUMENT", "Expected a lowercase SHA-256 snapshot digest")
    try:
        with open_study(path) as study:
            bundle = inspect(study, expected_snapshot)
    except ArcError as error:
        raise ArcError(error.reason, str(error), integrity="FAIL", replay="UNAVAILABLE") from error
    verified = {
        "status": "VERIFIED", "integrity": "OK", "replay": "NOT_RUN",
        "run_id": bundle.intent["run_id"], "snapshot_sha256": bundle.snapshot_sha256, "origin": "fixture",
    }
    if check == "full":
        verified.update(scientific=replay(bundle), replay="OK")
    return verified


def new_destination(path):
    result = Path(path).absolute()
    try:
        result.mkdir()
    except FileExistsError as error:
        raise ArcError("DESTINATION_EXISTS", f"Destination already exists: {result}") from error
    safe_entry(result, "directory")
    return result


def artifact_bytes(study):
    digests = [row[0] for row in study.db.execute("SELECT sha256 FROM artifacts ORDER BY sha256")]
    custody = m5_store.meta(study)["custody_sha256"] if has_table(study, m5_store.RUN) else None
    return {sha256: m5_store.custody_bytes(study, sha256) if sha256 == custody else study.read_artifact(sha256)
            for sha256 in digests}


def recovery_records(study):
    records = {}
    table = "council_events" if has_tables(study) else "events"
    for row in study.db.execute(f"SELECT detail FROM {table} WHERE action='ORPHAN_RETAINED' ORDER BY seq"):
        item = decode(row[0].encode("utf-8"), "RECOVERY_EVIDENCE_INVALID")
        name, size, path = item.get("sha256"), item.get("size"), item.get("path")
        if not is_digest(name) or type(size) is not int or size < 0 or path != f"blobs/{name}":
            raise ArcError("RECOVERY_EVIDENCE_INVALID", "Malformed retained recovery evidence record")
        record = (size, path)
        if name in records and records[name] != record:
            raise ArcError("RECOVERY_EVIDENCE_INVALID", "Conflicting retained recovery evidence records")
        records[name] = record
    return records


def recovery_bytes(study, records):
    contents = {}
    for name, (size, path) in records.items():
        try:
            contents[name] = artifacts.load(study.root, name, size, path)
        except (ArcError, OSError) as error:
            reason = "RECOVERY_EVIDENCE_MISSING" if getattr(error, "reason", "") == "ARTIFACT_MISSING" else "RECOVERY_EVIDENCE_INVALID"
            raise ArcError(reason, f"Cannot verify retained recovery artifact {name}") from error
    return contents


def recovery_result(records, retained, *, legacy=False):
    return {"state": "LEGACY_SCIENTIFIC_ONLY" if legacy else "VERIFIED_RETAINED",
            "recorded_count": len(records), "verified_count": len(retained)}


def sync_write(path, data):
    with path.open("xb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


def snapshot_identity(study):
    if has_table(study, m5_store.RUN):
        return m5_store.snapshot_identity(study)
    if has_table(study, "m3_run"):
        from .m3_store import inspect as inspect_prototype

        return inspect_prototype(study)[3]
    if not has_tables(study):
        bundle = inspect(study)
        if bundle.outcome is not None:
            replay(bundle)
        return {"run_id": bundle.intent["run_id"], "snapshot_sha256": bundle.snapshot_sha256}
    state = State(study)
    if study.intent(required=False):
        raise ArcError("SCHEMA_MISMATCH", "One study cannot contain two fixture intents")
    state.verify()
    run, gate = state.run(), state.decision()
    if run["lease_token"]:
        if run["lease_until_ns"] > time.time_ns():
            raise ArcError("ACTIVE_LEASE", "Council backup requires a quiescent writer", exit_code=2,
                           run_id=run["run_id"], writer_state="ACTIVE_LEASE")
        raise ArcError("RECOVERY_REQUIRED", "Resume the council study to reconcile its expired lease", exit_code=2,
                       run_id=run["run_id"], writer_state="EXPIRED_LEASE")
    return {"study_kind": "council", "writer_state": "QUIESCENT", "run_id": run["run_id"],
            "snapshot_sha256": gate["record_sha256"] if gate else None, "receipt": gate["receipt"] if gate else None}


@contextmanager
def snapshot_source(path, operation):
    with open_study(path) as study:
        try:
            yield study
            return
        except ArcError as error:
            if error.reason != "GOLD_DEFECT" or not has_table(study, m5_store.RUN):
                raise
            incident = error
            run_id = m5_store.meta(study)["run_id"]
    # Release the SQLite read snapshot before serializing the stop on the affected study.
    m5_store.quarantine_snapshot(path, run_id, operation)
    raise incident


def backup(path, output):
    with snapshot_source(path, "backup") as source:
        identity = snapshot_identity(source)
        blobs = artifact_bytes(source)
        records = recovery_records(source)
        retained = recovery_bytes(source, records)
        coverage = inventory.snapshot_scope(source.db)
        target = new_destination(output)
        database = target / DB_NAME
        deadline = time.monotonic() + 10

        def progress(_status, _remaining, _total):
            if time.monotonic() > deadline:
                raise ArcError("BACKUP_TIMEOUT", "SQLite backup exceeded its time limit")

        snapshot = sqlite3.connect(database)
        try:
            source.db.backup(snapshot, pages=128, progress=progress, sleep=0.05)
        finally:
            snapshot.close()
        for data in (blobs | retained).values():
            artifacts.publish(target, data)

    with snapshot_source(target, "backup") as copy:
        if snapshot_identity(copy) != identity or artifact_bytes(copy) != blobs:
            raise ArcError("BACKUP_MISMATCH", "Snapshot does not have the same artifact set")
        if recovery_records(copy) != records or recovery_bytes(copy, records) != retained:
            raise ArcError("BACKUP_MISMATCH", "Snapshot does not have the recorded recovery evidence")
        if inventory.snapshot_scope(copy.db) != coverage:
            raise ArcError("BACKUP_MISMATCH", "Snapshot does not have the original inventory checkpoint")
    manifest = {"schema": 3 if "study_kind" in identity else 2, "origin": "fixture", **identity, "blobs": sorted(blobs),
                "recovery_blobs": sorted(retained), "recovery_coverage": coverage,
                "database_sha256": digest(read_limited(database, "BACKUP_MISMATCH", limit=DATABASE_LIMIT))}
    sync_write(target / BACKUP_MANIFEST, encode(manifest))
    return {"status": "BACKUP_VERIFIED", "origin": "fixture", **identity,
            "blob_count": len(blobs), "output": str(target),
            "recovery": recovery_result(records, retained), "recovery_coverage": coverage}


def restore(source_path, target_path):
    source = Path(source_path).absolute()
    target = Path(target_path).absolute()
    if target.exists() or target.is_symlink():
        raise ArcError("DESTINATION_EXISTS", f"Destination already exists: {target}")
    manifest_file = source / BACKUP_MANIFEST
    safe_entry(source, "directory")
    if not safe_entry(manifest_file, "file", missing=True):
        raise ArcError("BACKUP_INCOMPLETE", "No completed backup manifest is available")
    declared = decode(read_limited(manifest_file, "BACKUP_MISMATCH", limit=DATABASE_LIMIT), "BACKUP_MISMATCH")
    schema = declared.get("schema")
    if type(schema) is not int or schema not in (1, 2, 3):
        raise ArcError("BACKUP_MISMATCH", "Unsupported backup schema")
    if not safe_entry(source / DB_NAME, "file", missing=True):
        raise ArcError("BACKUP_INCOMPLETE", "Backup database is missing")
    database_bytes = read_limited(source / DB_NAME, "BACKUP_MISMATCH", limit=DATABASE_LIMIT)
    database_sha = digest(database_bytes)
    if declared.get("database_sha256") != database_sha:
        raise ArcError("BACKUP_MISMATCH", "Backup database bytes differ from the manifest")
    with snapshot_source(source, "restore") as study:
        identity = snapshot_identity(study)
        if ("study_kind" in identity) != (schema == 3):
            raise ArcError("BACKUP_MISMATCH", "Backup schema does not describe the study kind")
        blobs = artifact_bytes(study)
        records = recovery_records(study)
        retained = {} if schema == 1 else recovery_bytes(study, records)
        observed = {"schema": schema, "origin": "fixture", **identity, "blobs": sorted(blobs),
                    "database_sha256": database_sha}
        if schema >= 2:
            observed["recovery_blobs"] = sorted(retained)
            if schema == 3 or "recovery_coverage" in declared:
                observed["recovery_coverage"] = inventory.snapshot_scope(study.db)
        if declared != observed:
            raise ArcError("BACKUP_MISMATCH", "Backup manifest does not describe the verified study")
    target = new_destination(target)
    for data in (blobs | retained).values():
        artifacts.publish(target, data)
    # The database becomes available only after all referenced content is present.
    staged_database = target / ".staged-snapshot"
    sync_write(staged_database, database_bytes)
    os.link(staged_database, target / DB_NAME)
    staged_database.unlink()
    with snapshot_source(target, "restore") as copied:
        if snapshot_identity(copied) != identity or artifact_bytes(copied) != blobs:
            raise ArcError("BACKUP_MISMATCH", "Restored study identity or registered bytes differ from the verified backup")
        if schema >= 2 and (recovery_records(copied) != records or recovery_bytes(copied, records) != retained):
            raise ArcError("BACKUP_MISMATCH", "Restored recovery evidence differs from the verified backup")
    return {"status": "RESTORED", "origin": "fixture", **identity,
            "blob_count": len(blobs), "study": str(target),
            "recovery": recovery_result(records, retained, legacy=schema == 1),
            "recovery_coverage": observed.get("recovery_coverage")}

