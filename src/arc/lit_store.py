"""Versioned, offline literature records in the common ARC SQLite study."""
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import os
from pathlib import Path
import re
from uuid import uuid4

from . import lit_adapters as adapters
from . import lit_content as content, lit_live, lit_pdf
from .common import ArcError, decode, digest, encode, is_digest, safe_entry
from .store import DB_NAME, has_table, open_study, transaction


VERSION = 1
LIVE_VERSION = 2
NAMESPACES = ("synthetic", "local", "live")
MEDIA = ("text/plain", "application/pdf", "text/html")
RIGHTS = ("SYNTHETIC", "LOCAL_BACKUP", "LOCAL_ONLY")
ACCESS = ("FULL_TEXT", "ABSTRACT_ONLY")
INTEGRITY = ("CLEAR", "CORRECTED", "CONCERN", "RETRACTED", "UNKNOWN")
VIEW_LIMIT = 64
RUN = "literature_run"
SCHEMA = (
    """CREATE TABLE literature_run(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL,
        run_id TEXT NOT NULL UNIQUE, namespace TEXT NOT NULL CHECK(namespace IN ('synthetic','local')),
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE lit_blobs(
        id INTEGER PRIMARY KEY, sha256 TEXT NOT NULL UNIQUE, size INTEGER NOT NULL CHECK(size>=0),
        content BLOB NOT NULL CHECK(length(content)=size)
    )""",
    "CREATE TABLE lit_works(work_key TEXT PRIMARY KEY NOT NULL)",
    """CREATE TABLE lit_versions(
        identifier TEXT PRIMARY KEY NOT NULL, work_key TEXT NOT NULL REFERENCES lit_works(work_key),
        edition TEXT NOT NULL
    )""",
    """CREATE TABLE lit_captures(
        id TEXT PRIMARY KEY NOT NULL, request_sha256 TEXT NOT NULL REFERENCES lit_blobs(sha256),
        response_sha256 TEXT NOT NULL REFERENCES lit_blobs(sha256), outcome TEXT NOT NULL
    )""",
    """CREATE TABLE lit_observations(
        capture_id TEXT NOT NULL REFERENCES lit_captures(id), ordinal INTEGER NOT NULL,
        identifier TEXT NOT NULL REFERENCES lit_versions(identifier), metadata TEXT NOT NULL,
        PRIMARY KEY(capture_id,ordinal)
    )""",
    "CREATE INDEX lit_observation_version ON lit_observations(identifier)",
    """CREATE TABLE lit_links(
        capture_id TEXT NOT NULL, ordinal INTEGER NOT NULL, link_ordinal INTEGER NOT NULL,
        source_id TEXT NOT NULL REFERENCES lit_versions(identifier),
        relation TEXT NOT NULL, target_id TEXT NOT NULL, signal TEXT NOT NULL,
        FOREIGN KEY(capture_id,ordinal) REFERENCES lit_observations(capture_id,ordinal),
        PRIMARY KEY(capture_id,ordinal,link_ordinal)
    )""",
    "CREATE INDEX lit_links_target ON lit_links(target_id,relation)",
    """CREATE TABLE lit_families(
        family_key TEXT PRIMARY KEY NOT NULL
    )""",
    """CREATE TABLE lit_memberships(
        family_key TEXT NOT NULL REFERENCES lit_families(family_key),
        work_key TEXT NOT NULL REFERENCES lit_works(work_key), note TEXT NOT NULL, recorded_at TEXT NOT NULL,
        PRIMARY KEY(family_key,work_key)
    )""",
    """CREATE TABLE lit_documents(
        id TEXT PRIMARY KEY NOT NULL, identifier TEXT NOT NULL REFERENCES lit_versions(identifier),
        blob_sha256 TEXT NOT NULL REFERENCES lit_blobs(sha256), access TEXT NOT NULL,
        media TEXT NOT NULL, rights TEXT NOT NULL, title TEXT NOT NULL, attestation TEXT NOT NULL,
        source_label TEXT NOT NULL, recorded_at TEXT NOT NULL
    )""",
    "CREATE INDEX lit_documents_version ON lit_documents(identifier)",
    """CREATE TABLE lit_integrity(
        id TEXT PRIMARY KEY REFERENCES lit_blobs(sha256), identifier TEXT NOT NULL REFERENCES lit_versions(identifier),
        state TEXT NOT NULL, replacement TEXT REFERENCES lit_versions(identifier), note TEXT NOT NULL
    )""",
    "CREATE INDEX lit_integrity_version ON lit_integrity(identifier)",
    """CREATE TABLE lit_candidates(
        id TEXT PRIMARY KEY REFERENCES lit_blobs(sha256),
        document_id TEXT REFERENCES lit_documents(id), initial_reason TEXT NOT NULL
    )""",
    """CREATE TABLE lit_reviews(
        candidate_id TEXT NOT NULL REFERENCES lit_candidates(id), role TEXT NOT NULL,
        context_id TEXT NOT NULL UNIQUE, packet TEXT NOT NULL, packet_sha256 TEXT NOT NULL,
        result TEXT, result_sha256 TEXT, PRIMARY KEY(candidate_id,role)
    )""",
)
TABLES = ("lit_works", "lit_versions", "lit_captures", "lit_observations", "lit_links", "lit_families",
          "lit_memberships", "lit_documents", "lit_integrity", "lit_candidates", "lit_reviews")


def canonical(record):
    return encode(record).decode()


def utc():
    return datetime.now(timezone.utc).isoformat()


def owns(path):
    if not os.path.lexists(Path(path) / DB_NAME):
        return False
    with open_study(path) as study:
        return has_table(study, RUN)


def require_database_size(path):
    if path.stat().st_size > content.MAX_DATABASE:
        raise ArcError("RESOURCE_LIMIT", "Literature database exceeds its byte limit")


def configure(study, write):
    require_database_size(study.root / DB_NAME)
    study.db.execute("PRAGMA cache_size=-4096")
    study.db.execute("PRAGMA mmap_size=0")
    if write:
        size = study.db.execute("PRAGMA page_size").fetchone()[0]
        study.db.execute(f"PRAGMA max_page_count={content.MAX_DATABASE // size}")


@contextmanager
def open_literature(path, *, write=False):
    database = Path(path).absolute() / DB_NAME
    if os.path.lexists(database):
        safe_entry(database, "file")
        require_database_size(database)
    with open_study(path, write=write) as study:
        content.require(has_table(study, RUN), "UNSUPPORTED_OPERATION", "An initialized literature study is required")
        configure(study, write)
        store = Literature(study)
        store.run()
        if write:
            with transaction(study.db):
                yield store
                store.check_quota()
        else:
            yield store


def initialize(path, namespace):
    content.require(namespace in NAMESPACES, "INVALID_CONFIG", "Unknown literature namespace")
    with open_study(path, write=True, create=True) as study, transaction(study.db):
        if study.intent(required=False) or any(has_table(study, name) for name in ("council_run", "m3_run", "m5_run")):
            raise ArcError("REQUEST_CONFLICT", "The study already belongs to a different ARC mode")
        configure(study, True)
        store = Literature(study)
        if has_table(study, RUN):
            content.require(store.run()["namespace"] == namespace, "REQUEST_CONFLICT", "Literature namespace is frozen")
        else:
            statements = SCHEMA
            version = VERSION
            if namespace == "live":
                statements = (SCHEMA[0].replace("'synthetic','local'", "'synthetic','local','live'"),
                              *SCHEMA[1:], *lit_live.SCHEMA)
                version = LIVE_VERSION
            for statement in statements:
                study.db.execute(statement)
            study.db.execute("INSERT INTO literature_run VALUES(1,?,?,?,?)", (version, uuid4().hex, namespace, utc()))
        return store.status()


def document_digest(record):
    return digest(encode(record))


class Literature:
    def __init__(self, study):
        self.study, self.db = study, study.db
        self.verified_pdf_inputs = set()

    def run(self):
        row = self.db.execute("SELECT * FROM literature_run WHERE singleton=1").fetchone()
        content.require(row is not None, "UNINITIALIZED_STUDY", "No literature identity was committed")
        allowed = (LIVE_VERSION, lit_pdf.VERSION) if row["namespace"] == "live" else (VERSION,)
        content.require(row["namespace"] in NAMESPACES and row["version"] in allowed,
                        "SCHEMA_MISMATCH", "Unsupported literature schema")
        if row["namespace"] == "live":
            content.require(all(has_table(self.study, name) for name in ("lit_live_session", "lit_live_attempts")),
                            "SCHEMA_MISMATCH", "Incomplete live literature schema")
        if row["version"] == lit_pdf.VERSION:
            from . import lit_human_review
            content.require(all(has_table(self.study, name) for name in (*lit_pdf.TABLES, *lit_human_review.TABLES)),
                            "SCHEMA_MISMATCH", "Incomplete PDF provenance schema")
        return row

    def header(self):
        run = self.run()
        origin = {"synthetic": "synthetic", "local": "local_owner_attested", "live": "public_metadata_and_local"}
        return {"run_id": run["run_id"], "mode": "literature", "namespace": run["namespace"],
                "origin": origin[run["namespace"]], "schema": run["version"],
                "scientific_disposition": "NOT_EVALUATED", "pi_approval": None, "model_calls": 0}

    def rows(self, table):
        from . import lit_human_review
        assert table in (*TABLES, *lit_pdf.TABLES, *lit_human_review.TABLES)
        return self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def check_quota(self):
        from . import lit_human_review
        stats = content.blob_stats(self.db)
        extra = (*lit_pdf.TABLES, *lit_human_review.TABLES) if self.run()["version"] == lit_pdf.VERSION else ()
        content.require(stats["blobs"] <= content.MAX_BLOBS and stats["bytes"] <= content.MAX_CORPUS
                        and all(self.rows(table) <= content.MAX_ROWS for table in (*TABLES, *extra)),
                        "RESOURCE_LIMIT", "Literature record or corpus quota exceeded")

    def status(self):
        status = "AVAILABLE_LITERATURE" if self.run()["namespace"] == "live" else "AVAILABLE_OFFLINE"
        return {"status": status, **self.header(), **content.blob_stats(self.db),
                "counts": {table.removeprefix("lit_"): self.rows(table) for table in TABLES},
                "search_exhaustiveness": "NOT_ESTABLISHED"}

    def version(self, key):
        return self.db.execute("SELECT * FROM lit_versions WHERE identifier=?", (key,)).fetchone()

    def register_version(self, key):
        work, revision = adapters.work_key(key), adapters.edition(key)
        self.db.execute("INSERT OR IGNORE INTO lit_works VALUES(?)", (work,))
        self.db.execute("INSERT OR IGNORE INTO lit_versions VALUES(?,?,?)", (key, work, revision))

    def capture(self, request_bytes, response):
        content.require(self.run()["namespace"] == "synthetic", "PROVENANCE_CONFLICT",
                        "Saved provider fixtures require the synthetic namespace")
        spec = adapters.request(request_bytes)
        summary, bibliography = adapters.normalize_capture(spec, response)
        return self.record_capture(request_bytes, response, spec, summary, bibliography)

    def record_capture(self, request_bytes, response, spec, summary, bibliography):
        req = content.save_small(self.db, request_bytes, content.MAX_REQUEST)
        raw = content.save_small(self.db, response, content.MAX_RESPONSE)
        key = digest(encode({"request_sha256": req, "response_sha256": raw}))
        exists = self.db.execute("SELECT 1 FROM lit_captures WHERE id=?", (key,)).fetchone()
        if not exists:
            self.db.execute("INSERT INTO lit_captures VALUES(?,?,?,?)", (key, req, raw, canonical(summary)))
            for index, record in enumerate(bibliography):
                self.register_version(record.identifier)
                self.db.execute("INSERT INTO lit_observations VALUES(?,?,?,?)",
                                (key, index, record.identifier, canonical(asdict(record))))
                for position, (relation, target, signal) in enumerate(record.links):
                    self.db.execute("INSERT INTO lit_links VALUES(?,?,?,?,?,?,?)",
                                    (key, index, position, record.identifier, relation, target, signal))
        return {"status": "CAPTURE_RECORDED", **self.header(), "capture_id": key,
                "request_sha256": req, "response_sha256": raw, "request": spec, **summary,
                "identifiers": [item.identifier for item in bibliography]}

    def document(self, *, identifier, title, access, media, rights, attestation, source_label, file, size):
        key = adapters.identifier(identifier, pinned=True)
        namespace = self.run()["namespace"]
        record = {"identifier": key, "title": title, "access": access, "media": media, "rights": rights,
                  "attestation": attestation, "source_label": source_label}
        validate_document(record, namespace)
        content.require(size > 0, "INVALID_DOCUMENT", "Selected document has no bytes")
        checksum = content.save_stream(self.db, file, size, limit=content.MAX_DOCUMENT, media=media)
        record["blob_sha256"] = checksum
        revision = document_digest(record)
        if namespace == "live" and media == "application/pdf":
            existing = self.db.execute("SELECT id FROM lit_documents WHERE media='application/pdf'").fetchall()
            content.require(len(existing) < lit_pdf.MAX_DOCUMENTS or any(row["id"] == revision for row in existing),
                            "PDF_RESOURCE_LIMIT", "Pilot PDF document quota exceeded")
        self.register_version(key)
        self.db.execute("""INSERT OR IGNORE INTO lit_documents
            (id,identifier,blob_sha256,access,media,rights,title,attestation,source_label,recorded_at)
            VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (revision, key, checksum, access, media, rights, title, attestation, source_label, utc()))
        captured = self.db.execute("SELECT recorded_at FROM lit_documents WHERE id=?", (revision,)).fetchone()[0]
        return {"status": "DOCUMENT_STORED", **self.header(), "document": revision, "bytes": size,
                "recorded_at": captured, **record}

    def family(self, key, members, note):
        content.require(re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,95}", key) is not None,
                        "INVALID_FAMILY", "Expected a bounded family key")
        adapters.text(note, 1024, "family rationale", reason="INVALID_FAMILY")
        content.require(2 <= len(members) <= 64, "INVALID_FAMILY", "Select two to 64 recorded works")
        works = sorted({adapters.work_key(adapters.identifier(member)) for member in members})
        content.require(len(works) >= 2, "INVALID_FAMILY", "Family needs distinct works")
        for work in works:
            content.require(self.db.execute("SELECT 1 FROM lit_works WHERE work_key=?", (work,)).fetchone(),
                            "INVALID_FAMILY", "Family includes an unrecorded work")
        self.db.execute("INSERT OR IGNORE INTO lit_families VALUES(?)", (key,))
        for work in works:
            old = self.db.execute("SELECT note FROM lit_memberships WHERE family_key=? AND work_key=?", (key, work)).fetchone()
            content.require(old is None or old["note"] == note, "REQUEST_CONFLICT", "Existing membership has another rationale")
            self.db.execute("INSERT OR IGNORE INTO lit_memberships VALUES(?,?,?,?)", (key, work, note, utc()))
        return {"status": "FAMILY_RECORDED", **self.header(), "family": key, "works": works}

    def integrity(self, raw):
        content.require(self.run()["namespace"] == "synthetic", "PROVENANCE_CONFLICT",
                        "A synthetic integrity check cannot be recorded on a local corpus")
        item = integrity_record(raw)
        content.require(self.version(item["identifier"]) is not None, "UNKNOWN_SOURCE", "Integrity check needs an exact source")
        if item["replacement"]:
            content.require(self.version(item["replacement"]) is not None, "UNKNOWN_SOURCE", "Replacement source is absent")
        checksum = content.save_small(self.db, raw, content.MAX_REQUEST)
        self.db.execute("INSERT OR IGNORE INTO lit_integrity VALUES(?,?,?,?,?)",
                        (checksum, item["identifier"], item["state"], item["replacement"], item["note"]))
        return {"status": "INTEGRITY_RECORDED", **self.header(), "check_sha256": checksum, **item}

    def source(self, identifier):
        key = adapters.identifier(identifier)
        # A missing derived edge can hide an incoming update or alias. Reconcile
        # the retained captures before selecting rows from either derived index.
        self.check_quota()
        self.verify_captures()
        version = self.version(key)
        queried = key
        matches = [row[0] for row in self.db.execute("""SELECT DISTINCT source_id FROM lit_links
            WHERE relation='provider-alias' AND target_id=? ORDER BY source_id""", (key,))]
        conflict = len(matches) > 1 or (version is not None and bool(matches))
        if not conflict and matches:
            key = matches[0]
            version = self.version(key)
        result = {"identifier": key, "identity": "UNRESOLVED", "access": "UNAVAILABLE", "integrity": "UNKNOWN",
                  "conflicts": [], "work": adapters.work_key(key), "edition": None, "documents": [],
                  "observations": [], "integrity_checks": [], "links": [], "families": [], "queried_identifier": queried}
        if conflict or self.db.execute("""SELECT 1 FROM lit_links WHERE relation='provider-alias'
                AND target_id IN (SELECT target_id FROM lit_links WHERE source_id=? AND relation='provider-alias')
                GROUP BY target_id HAVING COUNT(DISTINCT source_id)>1""", (key,)).fetchone():
            result["conflicts"].append("EXTERNAL_ID_CONFLICT")
        if version is None:
            return result
        self.check_version(version)
        result["edition"] = version["edition"]
        observations = []
        seen, verified, abstract = 0, False, False
        statuses, titles, kinds = set(), set(), set()
        for row in self.db.execute("""SELECT o.metadata,c.id,c.outcome,c.response_sha256 FROM lit_observations o
              JOIN lit_captures c ON c.id=o.capture_id WHERE o.identifier=? ORDER BY c.id,o.ordinal""", (key,)):
            metadata = decode(row["metadata"].encode(), "SEMANTIC_MISMATCH")
            outcome = decode(row["outcome"].encode(), "SEMANTIC_MISMATCH")
            observed_key = outcome["verified_identifier"]
            verified |= observed_key in (key, queried) or (key.startswith("arxiv:") and observed_key == version["work_key"])
            abstract |= bool(metadata["abstract"])
            seen += 1
            if len(observations) < VIEW_LIMIT:
                observations.append({**metadata, "capture_id": row["id"], "response_sha256": row["response_sha256"],
                                     "lookup_identity": outcome["identity"], "lookup_identifier": observed_key})
            titles.add(" ".join(metadata["title"].casefold().split()))
            kinds.add(metadata["kind"])
            statuses.add(metadata["integrity"])
        documents = []
        public_fields = ("id", "blob_sha256", "access", "media", "rights", "title", "source_label", "recorded_at")
        for doc in self.db.execute("SELECT * FROM lit_documents WHERE identifier=? ORDER BY id", (key,)):
            self.check_document(doc)
            titles.add(" ".join(doc["title"].casefold().split()))
            documents.append({field: doc[field] for field in public_fields})
        links = [dict(row) for row in self.db.execute("""SELECT source_id,relation,target_id,signal,capture_id
            FROM lit_links WHERE source_id=? OR target_id=? ORDER BY capture_id,ordinal,link_ordinal""", (key, key))]
        for link in links:
            if (link["relation"] == "updated-by" and link["source_id"] == key
                    or link["relation"] == "update-to" and link["target_id"] == key):
                statuses.add(link["signal"])
        checks = [self.verified_integrity(row) for row in self.db.execute(
            "SELECT * FROM lit_integrity WHERE identifier=? ORDER BY id", (key,))]
        statuses.update(check["state"] for check in checks)
        families = [dict(row) for row in self.db.execute(
            "SELECT family_key,note FROM lit_memberships WHERE work_key=? ORDER BY family_key", (version["work_key"],))]
        if verified and "EXTERNAL_ID_CONFLICT" not in result["conflicts"]:
            result["identity"] = "VERIFIED_IN_CAPTURE"
        elif documents:
            result["identity"] = "LOCAL_DECLARATION"
        elif seen:
            result["identity"] = "OBSERVED_IN_CAPTURE"
        if any(doc["access"] == "FULL_TEXT" for doc in documents):
            result["access"] = "FULL_TEXT"
        elif documents or abstract:
            result["access"] = "ABSTRACT_ONLY"
        elif seen:
            result["access"] = "METADATA_ONLY"
        if len(titles) > 1:
            result["conflicts"].append("TITLE_DISAGREEMENT")
        if len(kinds) > 1:
            result["conflicts"].append("VERSION_KIND_DISAGREEMENT")
        materially_reported = statuses - {"UNKNOWN"}
        if len(materially_reported) > 1:
            result["conflicts"].append("INTEGRITY_DISAGREEMENT")
        result["integrity"] = next((state for state in ("RETRACTED", "CORRECTED", "CONCERN", "CLEAR")
                                    if state in materially_reported), "UNKNOWN")
        result.update(documents=documents[:VIEW_LIMIT], observations=observations,
                      integrity_checks=checks[:VIEW_LIMIT], links=links[:VIEW_LIMIT], families=families[:VIEW_LIMIT],
                      view_counts={"documents": len(documents), "observations": seen, "integrity_checks": len(checks),
                                   "links": len(links), "families": len(families)})
        return result

    def get_document(self, revision):
        if not is_digest(revision):
            return None
        row = self.db.execute("SELECT * FROM lit_documents WHERE id=?", (revision,)).fetchone()
        if row:
            self.check_document(row)
        return row

    def check_document(self, row):
        binding = dict(row)
        revision = binding.pop("id")
        recorded_at = binding.pop("recorded_at")
        try:
            timestamp = datetime.fromisoformat(recorded_at)
        except ValueError as error:
            raise ArcError("SEMANTIC_MISMATCH", "Invalid document recording time") from error
        content.require(timestamp.utcoffset() == timezone.utc.utcoffset(None), "SEMANTIC_MISMATCH", "Expected UTC document time")
        validate_document(binding, self.run()["namespace"])
        content.require(document_digest(binding) == revision, "SEMANTIC_MISMATCH", "Document revision differs from its binding")

    def check_version(self, row):
        key = adapters.identifier(row["identifier"], pinned=True)
        expected = (key, adapters.work_key(key), adapters.edition(key))
        content.require(tuple(row[field] for field in ("identifier", "work_key", "edition")) == expected,
                        "SEMANTIC_MISMATCH", "Source version differs from its exact work and edition")

    def verified_integrity(self, row):
        raw = content.read_small(self.db, row["id"], content.MAX_REQUEST)
        check = integrity_record(raw)
        content.require(self.run()["namespace"] == "synthetic" and digest(raw) == row["id"]
                        and all(row[field] == value for field, value in check.items()),
                        "SEMANTIC_MISMATCH", "Integrity observation differs from its retained record")
        return {"id": row["id"], **check}

    def verify(self):
        require_database_size(self.study.root / DB_NAME)
        self.check_quota()
        if self.study.intent(required=False) or has_table(self.study, "council_run"):
            raise ArcError("SCHEMA_MISMATCH", "Literature and fixture intents cannot share one study")
        for row in self.db.execute("SELECT id,sha256,size FROM lit_blobs ORDER BY id"):
            content.verify_blob(self.db, row)
        for row in self.db.execute("SELECT * FROM lit_versions"):
            self.check_version(row)
        for row in self.db.execute("SELECT * FROM lit_documents"):
            self.check_document(row)
        for row in self.db.execute("SELECT * FROM lit_integrity"):
            self.verified_integrity(row)
        self.verify_captures()
        from . import lit_evidence, lit_human_review
        lit_evidence.verify(self)
        lit_pdf.verify(self)
        lit_human_review.verify(self)
        return dict(self.status(), integrity="OK")

    def verify_captures(self):
        # Both callers check the study quota and use a single SQLite snapshot.
        live = lit_live.verify_session(self)
        remaining = set(live)
        for row in self.db.execute("SELECT * FROM lit_captures ORDER BY id"):
            binding = live.get(row["id"])
            if binding is None:
                self.verify_capture(row)
            else:
                self.verify_capture(row, binding)
            remaining.discard(row["id"])
        content.require(not remaining, "SEMANTIC_MISMATCH", "Live intent references captures outside the study")

    def verify_capture(self, row, live=None):
        binding = {key: row[key] for key in ("request_sha256", "response_sha256")}
        namespace = self.run()["namespace"]
        content.require(digest(encode(binding)) == row["id"]
                        and (namespace == "synthetic" or namespace == "live" and live is not None),
                        "SEMANTIC_MISMATCH", "Stored capture has a mismatched binding or namespace")
        request = content.read_small(self.db, row["request_sha256"], content.MAX_REQUEST)
        raw = content.read_small(self.db, row["response_sha256"], content.MAX_RESPONSE)
        content.require(digest(request) == row["request_sha256"] and digest(raw) == row["response_sha256"],
                        "ARTIFACT_HASH_MISMATCH", "Capture request or response bytes differ from the binding")
        spec = adapters.request(request)
        if live is None:
            outcome, records = adapters.normalize_capture(spec, raw)
        else:
            step, expected, _receipt = live
            content.require(request == encode(expected), "SEMANTIC_MISMATCH",
                            "Live capture differs from the verified request receipt")
            outcome, records = lit_live.result_for(step, spec, raw)
        content.require(row["outcome"] == canonical(outcome), "SEMANTIC_MISMATCH", "Stored capture outcome differs from replay")
        observations = self.db.execute("""SELECT ordinal,identifier,metadata FROM lit_observations
                                       WHERE capture_id=? ORDER BY ordinal""", (row["id"],))
        links = self.db.execute("""SELECT ordinal,link_ordinal,source_id,relation,target_id,signal FROM lit_links
                                 WHERE capture_id=? ORDER BY ordinal,link_ordinal""", (row["id"],))
        content.require([tuple(x) for x in observations] == [
            (i, record.identifier, canonical(asdict(record))) for i, record in enumerate(records)
        ] and [tuple(x) for x in links] == [
            (i, j, record.identifier, *link) for i, record in enumerate(records) for j, link in enumerate(record.links)
        ], "SEMANTIC_MISMATCH", "Bibliography or relations differ from saved response")


def validate_document(record, namespace):
    content.require(record["media"] in MEDIA and record["access"] in ACCESS and record["rights"] in RIGHTS,
                    "INVALID_DOCUMENT", "Unsupported document media, access or rights")
    content.require((record["rights"] == "SYNTHETIC") == (namespace == "synthetic"),
                    "PROVENANCE_CONFLICT", "Document rights are outside the study namespace")
    adapters.text(record["title"], 1024, "document title", reason="INVALID_DOCUMENT")
    adapters.text(record["attestation"], 1024, "source and rights attestation", reason="INVALID_DOCUMENT")
    content.portable_segments(record["source_label"])


def integrity_record(raw):
    reason = "INVALID_INTEGRITY_RECORD"
    item = adapters.shape(decode(raw, reason), ("identifier", "state", "replacement", "note"), reason)
    item["identifier"] = adapters.identifier(item["identifier"], pinned=True)
    content.require(item["state"] in INTEGRITY, reason, "Invalid source integrity disposition")
    if item["replacement"] is not None:
        item["replacement"] = adapters.identifier(item["replacement"], pinned=True)
        content.require(item["state"] == "CORRECTED" and item["replacement"] != item["identifier"],
                        reason, "Replacement requires a distinct corrected source")
    adapters.text(item["note"], 1024, "integrity observation", reason=reason)
    return item
