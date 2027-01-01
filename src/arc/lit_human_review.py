"""Locally assigned human source-review packets and immutable first commitments."""
import re

from . import lit_adapters as adapters, lit_content as content, lit_pdf
from .common import decode, digest, encode, is_digest


SCHEMA = (
    """CREATE TABLE lit_source_handoffs(
        id TEXT PRIMARY KEY NOT NULL REFERENCES lit_blobs(sha256),
        span TEXT NOT NULL REFERENCES lit_pdf_spans(id)
    )""",
    """CREATE TABLE lit_source_commitments(
        handoff TEXT NOT NULL REFERENCES lit_source_handoffs(id), slot INTEGER NOT NULL CHECK(slot IN (1,2)),
        receipt TEXT NOT NULL REFERENCES lit_blobs(sha256), PRIMARY KEY(handoff,slot)
    )""",
)
TABLES = ("lit_source_handoffs", "lit_source_commitments")
DECISIONS = ("SUPPORT_WITH_LIMITS", "UNSUPPORTED", "ABSTAIN", "CONFLICT")


def source_disposition(source, has_page):
    if source["integrity"] == "RETRACTED":
        return "SOURCE_RETRACTED"
    if source["conflicts"] or source["integrity"] in ("CORRECTED", "CONCERN"):
        return "SOURCE_INTEGRITY_REVIEW_REQUIRED"
    if source["identity"] == "UNRESOLVED":
        return "UNRESOLVED_SOURCE"
    if source["access"] != "FULL_TEXT":
        return "MISSING_FULL_TEXT"
    if not has_page:
        return "EXACT_PDF_PASSAGE_REQUIRED"
    return "PENDING_SEPARATE_HUMAN_REVIEW"


def prepare(store, identifier, claim):
    content.require(store.run()["namespace"] == "live", "PROVENANCE_CONFLICT", "Use a live literature study")
    adapters.text(claim, 4096, "claim", reason="INVALID_REVIEW")
    source = store.source(identifier)
    return {"status": "SOURCE_REVIEW_PENDING", **store.header(), "claim": claim, "source": source,
            "disposition": source_disposition(source, False), "qualified_human_commitments": 0,
            "requirements": ["exact physical page and passage", "two qualified independent first judgments",
                             "assumptions, units, conventions and limitations", "source reliability and conflicts"]}


def actor(value):
    content.require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,96}", value),
                    "INVALID_REVIEW", "Use a bounded local reviewer or proposer identifier")
    return value


def assignment_value(store, span, proposer, first, second, attestation):
    actor_ids = [actor(x) for x in (proposer, first, second)]
    content.require(len(set(actor_ids)) == 3, "REVIEW_CONFLICT", "Proposer and two reviewers must be distinct")
    adapters.text(attestation, 1024, "reviewer assignment attestation", reason="INVALID_REVIEW")
    item, extraction, page = lit_pdf.get_span(store, span)
    source = store.source(extraction["identifier"])
    value = {"schema": 1, "span": span, "proposer": proposer, "reviewers": [first, second],
             "authority": "OPERATOR_ATTESTED_HUMAN_HANDOFF", "attestation": attestation,
             "source_sha256": digest(encode(source)), "identifier": extraction["identifier"],
             "document": item["document"], "page_binding": page["binding_sha256"]}
    return value, source


def assign(store, span, proposer, first, second, attestation):
    record, source = assignment_value(store, span, proposer, first, second, attestation)
    content.require(source_disposition(source, True) == "PENDING_SEPARATE_HUMAN_REVIEW",
                    "SOURCE_REVIEW_BLOCKED", "The current source requires provenance or integrity resolution")
    key = content.save_small(store.db, encode(record), content.MAX_REQUEST)
    store.db.execute("INSERT OR IGNORE INTO lit_source_handoffs VALUES(?,?)", (key, span))
    return status(store, key)


def assignment(store, key):
    content.require(store.run()["version"] == lit_pdf.VERSION and is_digest(key),
                    "INVALID_REVIEW", "Expected an exact recorded handoff")
    row = store.db.execute("SELECT * FROM lit_source_handoffs WHERE id=?", (key,)).fetchone()
    content.require(row is not None, "UNKNOWN_HANDOFF", "Unknown human-review handoff")
    raw = content.read_small(store.db, key, content.MAX_REQUEST)
    record = adapters.shape(decode(raw, "SEMANTIC_MISMATCH"), ("schema", "span", "proposer", "reviewers",
        "authority", "attestation", "source_sha256", "identifier", "document", "page_binding"), "SEMANTIC_MISMATCH")
    content.require(digest(raw) == key and raw == encode(record) and row["span"] == record["span"]
                    and is_digest(record["source_sha256"]) and isinstance(record["reviewers"], list)
                    and len(record["reviewers"]) == 2,
                    "SEMANTIC_MISMATCH", "Handoff differs from its stored assignment")
    current, _ = assignment_value(store, record["span"], record["proposer"], *record["reviewers"], record["attestation"])
    current_sha = current.pop("source_sha256")
    old_sha = record["source_sha256"]
    content.require(current == {name: value for name, value in record.items() if name != "source_sha256"},
                    "SEMANTIC_MISMATCH", "Handoff no longer binds the original passage")
    return record, "CURRENT" if current_sha == old_sha else "HISTORICAL"


def packet_value(store, key, slot, record):
    item, extraction, page = lit_pdf.get_span(store, record["span"])
    return {"schema": 1, "handoff": key, "slot": slot, "assigned_reviewer": record["reviewers"][slot - 1],
            "source_sha256": record["source_sha256"], "identifier": extraction["identifier"],
            "pdf_sha256": extraction["pdf_sha256"], "page": page, "span": item,
            "instructions": "Inspect the exact physical page. Independently record attribution, scientific scope, "
                            "equation or passage, assumptions, units, conventions, limitations and conflicts before "
                            "discussion. Leave unreadable or uncertain material unresolved."}


def packet(store, key, slot, reviewer):
    record, applicability = assignment(store, key)
    content.require(type(slot) is int and slot in (1, 2) and record["reviewers"][slot - 1] == actor(reviewer),
                    "REVIEW_SCOPE_DENIED", "The requester is not assigned to this packet")
    value = packet_value(store, key, slot, record)
    return {"status": "HUMAN_REVIEW_PACKET", "applicability": applicability, "packet": value,
            "packet_sha256": digest(encode(value)), "authority": "OPERATOR_ATTESTED_HUMAN_HANDOFF"}


def validate_commitment(raw, value, reviewer):
    reason = "INVALID_HUMAN_COMMITMENT"
    decision = adapters.shape(decode(raw, reason), ("packet_sha256", "reviewer", "decision", "visual_page_checked",
        "printed_label", "source_attribution", "equation_or_passage", "assumptions", "units", "conventions",
        "limitations", "rationale", "qualification_attestation", "conflict_attestation", "independent_first"), reason)
    content.require(decision["packet_sha256"] == digest(encode(value)) and decision["reviewer"] == reviewer,
                    "STALE_REVIEW_PACKET", "Commitment must address the exact assigned first-review packet")
    content.require(decision["decision"] in DECISIONS and decision["independent_first"] is True
                    and type(decision["visual_page_checked"]) is bool,
                    reason, "Invalid source-review disposition or first-judgment attestation")
    content.require(decision["decision"] != "SUPPORT_WITH_LIMITS" or
                    (decision["visual_page_checked"] and value["span"]["basis"] == "EXTRACTED"),
                    reason, "A positive reported judgment requires visual review of an extracted passage")
    adapters.text(decision["printed_label"], 256, "visually observed printed label", optional=True, reason=reason)
    for field in ("source_attribution", "equation_or_passage", "rationale", "qualification_attestation",
                  "conflict_attestation"):
        adapters.text(decision[field], 1024, field, reason=reason)
    for field in ("assumptions", "units", "conventions", "limitations"):
        for note in adapters.sequence(decision[field], 12):
            adapters.text(note, 256, field, reason=reason)
    return decision


def commit(store, key, slot, reviewer, raw):
    built = packet(store, key, slot, reviewer)
    content.require(built["applicability"] == "CURRENT", "STALE_REVIEW_PACKET", "Source changed after assignment")
    validate_commitment(raw, built["packet"], reviewer)
    checksum = digest(raw)
    prior = store.db.execute("SELECT receipt FROM lit_source_commitments WHERE handoff=? AND slot=?", (key, slot)).fetchone()
    if prior:
        content.require(prior["receipt"] == checksum, "REVIEW_ALREADY_COMMITTED", "First judgment is immutable")
    else:
        content.save_small(store.db, raw, content.MAX_REQUEST)
        store.db.execute("INSERT INTO lit_source_commitments VALUES(?,?,?)", (key, slot, checksum))
    return status(store, key)


def status(store, key):
    record, applicability = assignment(store, key)
    committed = []
    for row in store.db.execute("SELECT slot,receipt FROM lit_source_commitments WHERE handoff=? ORDER BY slot", (key,)):
        raw = content.read_small(store.db, row["receipt"], content.MAX_REQUEST)
        value = packet_value(store, key, row["slot"], record)
        content.require(digest(raw) == row["receipt"], "ARTIFACT_HASH_MISMATCH", "Commitment bytes changed")
        decision = validate_commitment(raw, value, value["assigned_reviewer"])
        committed.append({"slot": row["slot"], "sha256": row["receipt"], "reported_decision": decision["decision"],
                          "printed_label": decision["printed_label"],
                          "visual_page_checked": decision["visual_page_checked"]})
    compared = committed if len(committed) == 2 else []
    return {"status": "SOURCE_REVIEW_HANDOFF", **store.header(), "handoff": key,
            "applicability": applicability, "human_attested_commitments": len(committed),
            "reported_judgments": compared, "disagreement": (
                compared[0]["reported_decision"] != compared[1]["reported_decision"] if compared else None),
            "scientific_disposition": "PENDING_INDEPENDENT_ACCEPTANCE"}


def verify(store):
    if store.run()["version"] == lit_pdf.VERSION:
        for row in store.db.execute("SELECT id FROM lit_source_handoffs ORDER BY id"):
            status(store, row["id"])
