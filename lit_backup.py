"""Local SQLite snapshot and bounded byte-verified restore for literature."""
import os
from pathlib import Path
import sqlite3
import tempfile
import time

from . import lit_content as content
from .common import ArcError, decode, encode, is_digest, read_limited, safe_entry
from .lit_store import open_literature
from .review import BACKUP_MANIFEST, new_destination, sync_write
from .store import DB_NAME


BACKUP_SCHEMA = 4


def is_literature_backup(source):
    source = Path(source).absolute()
    path = source / BACKUP_MANIFEST
    if not safe_entry(source, "directory", missing=True) or not safe_entry(path, "file", missing=True):
        return False
    if path.stat().st_size > content.MAX_REQUEST:
        return False  # Historical fixture manifests have their own bounds.
    return decode(read_limited(path, "BACKUP_MISMATCH", limit=content.MAX_REQUEST),
                  "BACKUP_MISMATCH").get("schema") == BACKUP_SCHEMA


def allowed_copy(store):
    if store.db.execute("SELECT 1 FROM lit_documents WHERE rights='LOCAL_ONLY' LIMIT 1").fetchone():
        raise ArcError("BACKUP_RIGHTS_DENIED", "The study includes a document with local-only rights", exit_code=2)


def checked_identity(store):
    allowed_copy(store)
    if store.run()["namespace"] == "live" and store.db.execute(
        "SELECT 1 FROM lit_live_session WHERE ended_ns IS NULL"
    ).fetchone():
        raise ArcError("BACKUP_ACQUISITION_INCOMPLETE", "The study has an outstanding acquisition intent", exit_code=2)
    verified = store.verify()
    check = store.db.execute("PRAGMA quick_check").fetchall()
    content.require([row[0] for row in check] == ["ok"], "BACKUP_MISMATCH", "Literature SQLite snapshot failed quick_check")
    return {key: verified[key] for key in ("run_id", "namespace", "origin", "schema", "blobs", "bytes", "counts")}


def file_hash(path):
    safe_entry(path, "file")
    with path.open("rb") as file:
        return content.stream(file, content.MAX_DATABASE)


def backup(path, output):
    with open_literature(path) as source:
        original = checked_identity(source)
        target = new_destination(output)
        database = target / DB_NAME
        deadline = time.monotonic() + 30

        def progress(_status, _remaining, _total):
            if time.monotonic() > deadline:
                raise ArcError("BACKUP_TIMEOUT", "Literature snapshot exceeded its time limit")

        snapshot = sqlite3.connect(database)
        try:
            snapshot.execute("PRAGMA cache_size=-4096")
            source.db.backup(snapshot, pages=128, progress=progress, sleep=0.05)
        finally:
            snapshot.close()
    with open_literature(target) as copy:
        content.require(checked_identity(copy) == original, "BACKUP_MISMATCH", "Snapshot differs from its source")
    checksum, size = file_hash(database)
    declared = {"schema": BACKUP_SCHEMA, "study_kind": "literature", "identity": original,
                "database_sha256": checksum, "database_bytes": size}
    sync_write(target / BACKUP_MANIFEST, encode(declared))
    return {"status": "BACKUP_VERIFIED", "study_kind": "literature", **original,
            "database_sha256": checksum, "database_bytes": size, "output": str(target)}


def restore(source_path, target_path):
    source, target = Path(source_path).absolute(), Path(target_path).absolute()
    if os.path.lexists(target):
        raise ArcError("DESTINATION_EXISTS", f"Destination already exists: {target}")
    safe_entry(source, "directory")
    manifest = source / BACKUP_MANIFEST
    database = source / DB_NAME
    content.require(safe_entry(manifest, "file", missing=True) and safe_entry(database, "file", missing=True),
                    "BACKUP_INCOMPLETE", "Literature backup manifest or database is missing")
    declared = decode(read_limited(manifest, "BACKUP_MISMATCH", limit=content.MAX_REQUEST), "BACKUP_MISMATCH")
    content.require(set(declared) == {"schema", "study_kind", "identity", "database_sha256", "database_bytes"}
                    and declared["schema"] == BACKUP_SCHEMA and declared["study_kind"] == "literature"
                    and type(declared["database_bytes"]) is int and 0 < declared["database_bytes"] <= content.MAX_DATABASE
                    and is_digest(declared["database_sha256"]),
                    "BACKUP_MISMATCH", "Invalid literature backup binding")
    expected = (declared["database_sha256"], declared["database_bytes"])
    content.require(file_hash(database) == expected, "BACKUP_MISMATCH", "Literature database differs from its manifest")
    safe_entry(target.parent, "directory")
    with tempfile.TemporaryDirectory(prefix=".arc-lit-restore-", dir=target.parent) as stage:
        staged = Path(stage) / DB_NAME
        with open_literature(source) as saved:
            identity = checked_identity(saved)
            content.require(identity == declared["identity"], "BACKUP_MISMATCH", "Snapshot identity differs from its manifest")
            with database.open("rb") as read, staged.open("xb") as write:
                content.require(content.stream(read, content.MAX_DATABASE, write.write) == expected,
                                "BACKUP_MISMATCH", "Snapshot changed during restore")
                write.flush()
                os.fsync(write.fileno())
        with open_literature(stage) as copied:
            content.require(checked_identity(copied) == identity, "BACKUP_MISMATCH", "Staged restore changed study identity")
        restored = new_destination(target)
        os.link(staged, restored / DB_NAME)
    content.require(file_hash(restored / DB_NAME) == expected, "BACKUP_MISMATCH", "Restored database hash differs")
    return {"status": "RESTORED", "study_kind": "literature", **identity, "database_sha256": expected[0],
            "database_bytes": expected[1], "study": str(restored)}
