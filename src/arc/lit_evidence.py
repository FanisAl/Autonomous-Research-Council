"""Exact-passage candidates and independent scoped fixture review packets."""
import re
from uuid import uuid4

from . import lit_adapters as adapters
from . import lit_content as content
from .common import decode, digest, encode, is_digest


KINDS = ("REPORTED_CLAIM", "EQUATION", "ASSUMPTION", "DEFINITION", "UNIT", "CONVENTION",
         "METHOD", "OBSERVATION", "RESULT", "LIMITATION", "CONTRADICTION")
LOCATORS = ("page", "section", "equation", "table", "figure", "text")
ROLES = ("source-binding", "source-content")
RWA = re.compile(r"The rotating-wave approximation was (?P<negation>not )?used\.")


def proposal(raw):
    reason = "INVALID_EVIDENCE"
    item = adapters.shape(decode(raw, reason),
                          ("identifier", "document", "kind", "basis", "locator", "quote", "target"), reason)
    item["identifier"] = adapters.identifier(item["identifier"], pinned=True)
    content.require(item["kind"] in KINDS and item["basis"] in ("EXTRACTED", "INFERENCE"),
                    reason, "Unsupported evidence kind or basis")
    adapters.text(item["target"], content.MAX_PASSAGE, "target statement", reason=reason)
    if item["document"] is None:
        content.require(item["locator"] is None and item["quote"] is None, reason,
                        "A locator or passage needs a document revision")
    else:
        content.require(is_digest(item["document"]), reason, "Document must be an exact revision digest")
        locator = adapters.shape(item["locator"], ("kind", "label", "offset", "length"), reason)
        content.require(locator["kind"] in LOCATORS and type(locator["offset"]) is int and locator["offset"] >= 0
                        and type(locator["length"]) is int and 0 < locator["length"] <= content.MAX_PASSAGE,
                        reason, "Invalid locator extent")
        adapters.text(locator["label"], 256, "locator label", reason=reason)
        adapters.text(item["quote"], content.MAX_PASSAGE, "quoted text", reason=reason)
    return item


def bind(store, item, document, *, verify_bytes=False):
    """Derive the passage from persisted bytes using the exact requested extent."""
    if document is None:
        return ("DOCUMENT_REQUIRED" if item["document"] is None else "DOCUMENT_MISSING"), None, False
    if document["identifier"] != item["identifier"]:
        return "CITATION_MISMATCH", None, False
    if document["access"] != "FULL_TEXT":
        return "ABSTRACT_ONLY", None, False
    if document["media"] != "text/plain":
        return "OPAQUE_DOCUMENT", None, False
    row = content.blob_row(store.db, document["blob_sha256"])
    if verify_bytes:
        content.verify_blob(store.db, row)
    locator, checksum = item["locator"], document["blob_sha256"]
    start, length = locator["offset"], locator["length"]
    if start + length > row["size"]:
        return "LOCATOR_OUT_OF_RANGE", None, False
    span = content.read_extent(store.db, checksum, start, length)
    if span != item["quote"].encode():
        return "PASSAGE_MISMATCH", None, False
    end = start + length
    before = b"\n" if start == 0 else content.read_extent(store.db, checksum, start - 1, 1)
    after = b"\n" if end == row["size"] else content.read_extent(store.db, checksum, end, min(2, row["size"] - end))
    line = before == b"\n" and after.startswith((b"\n", b"\r\n"))
    return "EXACT_PASSAGE", digest(span), line


def candidate(store, key):
    content.require(is_digest(key), "INVALID_REFERENCE", "Expected a candidate SHA-256")
    row = store.db.execute("SELECT * FROM lit_candidates WHERE id=?", (key,)).fetchone()
    content.require(row is not None, "UNKNOWN_CANDIDATE", "No such source candidate")
    item = proposal(content.read_small(store.db, key, content.MAX_REQUEST))
    document = store.get_document(row["document_id"])
    content.require(row["document_id"] is None or row["document_id"] == item["document"],
                    "SEMANTIC_MISMATCH", "Candidate revision differs from its stored request")
    return row, item, document


def source_blocker(store, item, reason):
    source = store.source(item["identifier"])
    if source["integrity"] == "RETRACTED":
        return "SOURCE_RETRACTED"
    if source["integrity"] == "CORRECTED":
        return "SOURCE_CORRECTED"
    if source["conflicts"]:
        return "SOURCE_CONFLICT"
    if source["integrity"] == "CONCERN":
        return "SOURCE_CONCERN"
    if reason == "DOCUMENT_REQUIRED" and source["access"] in ("ABSTRACT_ONLY", "METADATA_ONLY", "UNAVAILABLE"):
        return "ABSTRACT_ONLY" if source["access"] == "ABSTRACT_ONLY" else "FULL_TEXT_UNAVAILABLE"
    if reason != "EXACT_PASSAGE":
        return reason
    if item["basis"] != "EXTRACTED":
        return "INFERENCE_PENDING"
    if store.run()["namespace"] != "synthetic":
        return "REAL_SOURCE_REVIEW_PENDING"
    if source["identity"] != "VERIFIED_IN_CAPTURE" and not item["identifier"].startswith("local:"):
        return "IDENTITY_UNRESOLVED"
    if source["integrity"] != "CLEAR":
        return "INTEGRITY_UNKNOWN"
    return None


def record_candidate(store, raw):
    item = proposal(raw)
    checksum = content.save_small(store.db, raw, content.MAX_REQUEST)
    existing = store.db.execute("SELECT 1 FROM lit_candidates WHERE id=?", (checksum,)).fetchone()
    if not existing:
        document = store.get_document(item["document"])
        reason, _, _ = bind(store, item, document, verify_bytes=True)
        store.db.execute("INSERT INTO lit_candidates VALUES(?,?,?)",
                         (checksum, document["id"] if document else None, reason))
    return inspect_candidate(store, checksum, bytes_checked=not existing)


def packet(row, item, role, context_id, passage_sha, line):
    return {"schema": 1, "origin": "synthetic", "author": "local-operator", "actor": f"fixture-{role}",
            "role": role, "context_id": context_id, "candidate": row["id"], "source": item["identifier"],
            "document": item["document"], "locator": item["locator"], "passage_sha256": passage_sha,
            "complete_line": line, "kind": item["kind"], "target": item["target"]}


def read_passage(store, context_id, document_id, start, length):
    """The packet grants only this exact passage and exposes no prior review."""
    slot = store.db.execute("SELECT * FROM lit_reviews WHERE context_id=?", (context_id,)).fetchone()
    content.require(slot is not None and type(start) is int and type(length) is int,
                    "ARTIFACT_DENIED", "Unknown or invalid review context")
    row, item, document = candidate(store, slot["candidate_id"])
    reason, passage, line = bind(store, item, document)
    expected = packet(row, item, slot["role"], context_id, passage, line)
    encoded = encode(expected)
    content.require(store.run()["namespace"] == "synthetic" and item["basis"] == "EXTRACTED"
                    and reason == "EXACT_PASSAGE" and slot["role"] in ROLES
                    and slot["packet"] == encoded.decode() and slot["packet_sha256"] == digest(encoded)
                    and document["id"] == document_id
                    and (start, length) == (item["locator"]["offset"], item["locator"]["length"]),
                    "ARTIFACT_DENIED", "Artifact or extent is outside the frozen review packet")
    result = content.read_extent(store.db, document["blob_sha256"], start, length)
    content.require(digest(result) == passage, "ARTIFACT_HASH_MISMATCH", "Frozen passage bytes differ")
    return result


def review_result(packet_data, span):
    role, target = packet_data["role"], packet_data["target"]
    if role == "source-binding":
        verdict = "EXACT_PASSAGE"
    else:
        source = span.decode("utf-8")
        observed, requested = RWA.fullmatch(source), RWA.fullmatch(target)
        if observed and requested and packet_data["complete_line"] and packet_data["kind"] in ("METHOD", "REPORTED_CLAIM"):
            verdict = "FIXTURE_MATCH" if observed["negation"] == requested["negation"] else "FIXTURE_CONTRADICTED"
        elif source == target:
            verdict = "TRANSCRIPTION_ONLY"
        else:
            verdict = "CLAIM_MISMATCH"
    return {"origin": "synthetic", "candidate": packet_data["candidate"], "role": role, "actor": packet_data["actor"],
            "context_id": packet_data["context_id"], "packet_sha256": digest(encode(packet_data)), "result": verdict}


def stored_reviews(store, key):
    return store.db.execute("SELECT * FROM lit_reviews WHERE candidate_id=? ORDER BY role", (key,)).fetchall()


def inspect_candidate(store, key, *, bytes_checked=False):
    row, item, document = candidate(store, key)
    binding, passage, line = bind(store, item, document, verify_bytes=not bytes_checked)
    content.require(binding == row["initial_reason"], "SEMANTIC_MISMATCH", "Candidate passage differs from its stored binding")
    blocker = source_blocker(store, item, binding)
    return candidate_result(store, row, item, document, binding, passage, line, blocker)


def candidate_result(store, row, item, document, binding, passage, line, blocker):
    outputs = verified_reviews(store, row, item, document, binding, passage, line)
    outcome = next((entry["result"] for entry in outputs if entry["role"] == "source-content"), None)
    disposition = blocker or outcome or "REVIEW_PENDING"
    success = disposition in ("REVIEW_PENDING", "FIXTURE_MATCH", "TRANSCRIPTION_ONLY")
    return {"status": "CANDIDATE_RECORDED" if success else "BLOCKED", **store.header(),
            "reason": disposition, "candidate": row["id"], "binding": binding,
            "source": item["identifier"], "document": row["document_id"], "evidence_kind": item["kind"],
            "basis": item["basis"], "locator": item["locator"], "reviews": outputs,
            "review_applicability": "HISTORICAL_ONLY" if blocker and outputs else ("CURRENT_FIXTURE" if outputs else "PENDING")}


def run_reviews(store, key):
    row, item, document = candidate(store, key)
    reason, passage, line = bind(store, item, document, verify_bytes=True)
    content.require(reason == row["initial_reason"], "SEMANTIC_MISMATCH", "Candidate passage differs from its original binding")
    blocker = source_blocker(store, item, reason)
    if blocker:
        return candidate_result(store, row, item, document, reason, passage, line, blocker)
    for role in ROLES:
        if not store.db.execute("SELECT 1 FROM lit_reviews WHERE candidate_id=? AND role=?", (key, role)).fetchone():
            context_id = uuid4().hex
            frozen = encode(packet(row, item, role, context_id, passage, line))
            store.db.execute("INSERT INTO lit_reviews VALUES(?,?,?,?,?,NULL,NULL)",
                             (key, role, context_id, frozen.decode(), digest(frozen)))
    # Both immutable packets exist before either reviewer receives a passage.
    # Each worker gets only an allowlisted extent and its own input contract.
    replies = []
    for slot in stored_reviews(store, key):
        frozen = packet(row, item, slot["role"], slot["context_id"], passage, line)
        extent = frozen["locator"]
        span = read_passage(store, slot["context_id"], frozen["document"], extent["offset"], extent["length"])
        result = encode(review_result(frozen, span))
        if slot["result"] is not None:
            content.require(slot["result_sha256"] == digest(result) and slot["result"] == result.decode(),
                            "SEMANTIC_MISMATCH", "Stored fixture source review differs from replay")
        else:
            replies.append((result.decode(), digest(result), key, slot["role"]))
    store.db.executemany("UPDATE lit_reviews SET result=?,result_sha256=? WHERE candidate_id=? AND role=?", replies)
    return candidate_result(store, row, item, document, reason, passage, line, blocker)


def verified_reviews(store, row, item, doc, reason, passage, line):
    slots = stored_reviews(store, row["id"])
    if not slots:
        return []
    content.require(tuple(slot["role"] for slot in slots) == ROLES and reason == "EXACT_PASSAGE"
                    and store.run()["namespace"] == "synthetic" and item["basis"] == "EXTRACTED",
                    "SEMANTIC_MISMATCH", "A committed review has an invalid source scope")
    reports = []
    extent = item["locator"]
    for slot in slots:
        frozen = packet(row, item, slot["role"], slot["context_id"], passage, line)
        data = encode(frozen)
        span = read_passage(store, slot["context_id"], doc["id"], extent["offset"], extent["length"])
        report = review_result(frozen, span)
        result = encode(report)
        content.require(slot["packet"] == data.decode() and slot["packet_sha256"] == digest(data)
                        and slot["result"] == result.decode() and slot["result_sha256"] == digest(result),
                        "SEMANTIC_MISMATCH", "Committed source review differs from deterministic replay")
        reports.append(report)
    return reports


def verify(store):
    for (key,) in store.db.execute("SELECT id FROM lit_candidates"):
        row, item, doc = candidate(store, key)
        reason, passage, line = bind(store, item, doc)
        content.require(reason == row["initial_reason"], "SEMANTIC_MISMATCH", "Stored passage binding differs")
        verified_reviews(store, row, item, doc, reason, passage, line)
