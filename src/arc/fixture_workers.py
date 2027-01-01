"""Cooperative, offline M1b workers and their untrusted result boundary."""
from dataclasses import dataclass
import os
from threading import BrokenBarrierError, get_native_id
import time

from .common import ArcError, decode, encode, is_digest


RESULT_LIMIT = 8192
AUTHOR = "fixture-author"
REVIEW_ROLES = ("evidence-review", "methods-review")
EDITOR = "fixture-editor"
FAULTS = ("timeout", "provider-error", "unknown-usage")
BAD_RESULTS = (
    "self-review", "spoof-actor", "missing-role", "wrong-context", "stale-submission", "malformed",
    "unsupported-enum", "oversized", "missing-field", "foreign-artifact", "unsupported-closure",
)
CASES = ("success", "critical-veto", "major-veto", "review-unavailable", "editor-only", "reject",
         "revision-limit", *FAULTS, *BAD_RESULTS)
IDENTITY = ("task_id", "actor", "role", "context_id", "submission")
VOTES = ("ACCEPT", "REVISE", "REJECT")


@dataclass(frozen=True)
class Observation:
    start_ns: int
    end_ns: int
    pid: int
    tid: int
    state: str
    raw: bytes


def validate(raw, packet):
    """Return a typed document without ever promoting an untrusted identity."""
    reason = "INVALID_WORKER_RESULT"

    def require(condition, message):
        if not condition:
            raise ArcError(reason, message)

    require(len(raw) <= RESULT_LIMIT, "Worker result exceeds byte limit")
    record = decode(raw, reason)
    common = {"schema", "origin", "references", *IDENTITY}
    kind = packet["kind"]
    shape = {"research": {"finding"}, "review": {"vote", "issues"}, "editor": {"recommendation"}}[kind]
    require(set(record) == common | shape, "Wrong result fields")
    require(type(record["schema"]) is int and record["schema"] == 1 and record["origin"] == "fixture",
            "Invalid result version or origin")
    require(all(record[key] == packet[key] for key in IDENTITY), "Worker identity or submission mismatch")
    require(kind != "review" or record["actor"] != AUTHOR, "Author cannot review their own submission")
    refs = record["references"]
    require(isinstance(refs, list) and len(refs) <= len(packet["allowed"])
            and all(is_digest(item) and item in packet["allowed"] for item in refs)
            and len(set(refs)) == len(refs), "Worker referenced an unauthorized artifact")
    if kind == "research":
        require(len(refs) == 1 and record["finding"] in ("CONDITIONAL", "LIMITATION"), "Invalid research result")
    elif kind == "editor":
        require(refs == packet["allowed"] and record["recommendation"] in VOTES, "Invalid editor recommendation")
    else:
        require(refs == [packet["submission"]] and record["vote"] in VOTES, "Invalid review result")
        issues = record["issues"]
        require(isinstance(issues, list) and len(issues) <= 4, "Invalid issue count")
        for issue in issues:
            require(isinstance(issue, dict) and set(issue) == {"severity", "detail", "evidence"}
                    and issue["severity"] in ("CRITICAL", "MAJOR", "MINOR")
                    and isinstance(issue["detail"], str) and 1 <= len(issue["detail"]) <= 200
                    and issue["evidence"] in refs, "Invalid issue or unsupported issue closure")
    return record


def fixture_result(packet, case, slot):
    record = {key: packet[key] for key in IDENTITY}
    record.update(schema=1, origin="fixture", references=packet["allowed"])
    if packet["kind"] == "research":
        record["finding"] = "LIMITATION" if slot == 2 else "CONDITIONAL"
    elif packet["kind"] == "editor":
        record["recommendation"] = "ACCEPT"
    else:
        record.update(vote={"reject": "REJECT", "revision-limit": "REVISE"}.get(case, "ACCEPT"), issues=[])
        if slot == 0 and case in ("critical-veto", "major-veto"):
            record["issues"].append({"severity": case.split("-")[0].upper(),
                                     "detail": "Synthetic unresolved concern",
                                     "evidence": packet["submission"]})
        if slot == 0 and case in BAD_RESULTS:
            if case == "malformed":
                return b'{"schema":'
            if case == "oversized":
                return b" " * (RESULT_LIMIT + 10)
            key, value = {
                "self-review": ("actor", AUTHOR),
                "spoof-actor": ("actor", "unknown-actor"),
                "missing-role": ("role", None),
                "wrong-context": ("context_id", "foreign-context"),
                "stale-submission": ("submission", "1" * 64),
                "unsupported-enum": ("vote", "APPROVE_FOR_PUBLICATION"),
                "missing-field": ("issues", None),
                "foreign-artifact": ("references", ["2" * 64]),
                "unsupported-closure": ("issues", [{"status": "CLOSED", "severity": "CRITICAL"}]),
            }[case]
            if value is None:
                del record[key]
            else:
                record[key] = value
    return encode(record)


def run(packet, case, slot, read, barrier, stop, deadline):
    # QPC on Windows can distinguish intervals within a single coarse clock tick.
    start = time.perf_counter_ns()
    state, raw = "RESULT", b""
    try:
        if barrier is not None:
            barrier.wait(timeout=max(0, deadline - time.monotonic()))
        # The fixture consumes only its own scoped artifact reader.
        for checksum in packet["allowed"]:
            read(checksum)
        if packet["kind"] == "research" and slot == 0 and case in FAULTS:
            state = {"timeout": "TIMEOUT", "provider-error": "PROVIDER_ERROR",
                     "unknown-usage": "UNKNOWN"}[case]
            if case == "timeout":
                stop.wait(max(0, deadline - time.monotonic()))
        elif packet["kind"] == "review" and case == "review-unavailable" and slot == 1:
            state = "UNAVAILABLE"
        else:
            raw = fixture_result(packet, case, slot)
    except BrokenBarrierError:
        state = "TIMEOUT"
    if stop.is_set():
        state, raw = "CANCELLED", b""
    elif time.monotonic() >= deadline:
        state, raw = "TIMEOUT", b""
    if state != "RESULT":
        raw = encode({"origin": "fixture", "fixture_event": state})
    return Observation(start, time.perf_counter_ns(), os.getpid(), get_native_id(), state, raw)
