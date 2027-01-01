"""Durable, bounded recovery inventory for local content-addressed blobs."""
from hashlib import sha256
from itertools import islice
import os

from . import artifacts
from .common import ArcError, is_digest, safe_entry


PAGE = 256
SQL = """CREATE TABLE IF NOT EXISTS orphan_inventory (
    id INTEGER PRIMARY KEY CHECK(id=1), signature TEXT NOT NULL, prefix TEXT NOT NULL,
    examined INTEGER NOT NULL, last_page INTEGER NOT NULL, prefix_pages INTEGER NOT NULL,
    invalid INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('IN_PROGRESS','INCOMPLETE','COMPLETE'))
)"""


def signature(directory):
    info = directory.stat()
    return ":".join(str(value) for value in (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns))


def checkpoint(db, generation, fingerprint, offset, page, prefix_pages, invalid, state):
    db.execute(
        """INSERT INTO orphan_inventory VALUES (1,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET signature=excluded.signature, prefix=excluded.prefix,
           examined=excluded.examined, last_page=excluded.last_page, prefix_pages=excluded.prefix_pages,
           invalid=excluded.invalid, state=excluded.state""",
        (generation, fingerprint, offset, page, prefix_pages, invalid, state),
    )


def scan(study, record_once):
    """Advance one new page while the study's exclusive writer transaction is held."""
    db = study.db
    directory = study.root / "blobs"
    db.execute(SQL)
    previous = db.execute("SELECT * FROM orphan_inventory WHERE id=1").fetchone()
    fingerprint = sha256()
    offset = page = replayed_pages = invalid = 0
    generation = ""
    try:
        if not safe_entry(directory, "directory", missing=True):
            checkpoint(db, generation, fingerprint.hexdigest(), 0, 0, 0, 0, "COMPLETE")
            return
        generation = signature(directory)
        continuing = previous is not None and previous["signature"] == generation
        if continuing and previous["state"] == "COMPLETE":
            return
        with os.scandir(directory) as entries:
            if continuing and previous["state"] == "IN_PROGRESS":
                offset, invalid = previous["examined"], previous["invalid"]
                # Python directory handles have no portable durable seek cookie. Replay the
                # saved prefix in name-only pages, without re-reading payloads or re-auditing.
                for start in range(0, offset, PAGE):
                    replayed_pages += 1
                    for entry in islice(entries, min(PAGE, offset - start)):
                        fingerprint.update(os.fsencode(entry.name) + b"\0")
                if fingerprint.hexdigest() != previous["prefix"]:
                    record_once("ORPHAN_SCAN_INCOMPLETE", reason="PREFIX_CHANGED")
                    checkpoint(db, generation, sha256().hexdigest(), 0, 0, replayed_pages, 0, "IN_PROGRESS")
                    return
            for entry in islice(entries, PAGE):
                page += 1
                name = entry.name
                fingerprint.update(os.fsencode(name) + b"\0")
                if not is_digest(name):
                    if not name.startswith(".staged-"):
                        invalid += 1
                        record_once("ORPHAN_SCAN_INCOMPLETE", reason="UNEXPECTED_BLOB_ENTRY", path=f"blobs/{name}")
                    continue
                if db.execute("SELECT 1 FROM artifacts WHERE sha256=?", (name,)).fetchone():
                    continue
                relative = f"blobs/{name}"
                try:
                    size = entry.stat(follow_symlinks=False).st_size
                    artifacts.load(study.root, name, size, relative)
                except (ArcError, OSError) as error:
                    invalid += 1
                    record_once("ORPHAN_SCAN_INCOMPLETE", reason=getattr(error, "reason", "IO_ERROR"), path=relative)
                    continue
                record_once("ORPHAN_RETAINED", sha256=name, path=relative, size=size,
                            classification="UNREGISTERED_PUBLISHED_BLOB", disposition="RETAINED")
        if signature(directory) != generation:
            record_once("ORPHAN_SCAN_INCOMPLETE", reason="DIRECTORY_CHANGED")
            checkpoint(db, "", sha256().hexdigest(), 0, page, replayed_pages, 0, "INCOMPLETE")
            return
    except (ArcError, OSError) as error:
        record_once("ORPHAN_SCAN_INCOMPLETE", reason=getattr(error, "reason", "IO_ERROR"), path="blobs")
        checkpoint(db, "", sha256().hexdigest(), 0, page, replayed_pages, 0, "INCOMPLETE")
        return
    if page == PAGE:
        record_once("ORPHAN_SCAN_INCOMPLETE", reason="ENTRY_LIMIT", entries_examined=PAGE, limit=PAGE)
        state = "IN_PROGRESS"
    else:
        state = "INCOMPLETE" if invalid else "COMPLETE"
    checkpoint(db, generation, fingerprint.hexdigest(), offset + page, page, replayed_pages, invalid, state)


def snapshot_scope(db):
    row = None
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='orphan_inventory'").fetchone():
        row = db.execute("SELECT state,examined,invalid FROM orphan_inventory WHERE id=1").fetchone()
    return {"scope": "RECORDED_ORPHANS_ONLY",
            "last_inventory_checkpoint": dict(row) if row else None}

