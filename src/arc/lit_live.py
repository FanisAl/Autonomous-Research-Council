"""Frozen M2b pilot, durable request reservations and replay of provider captures."""
from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import re
import time
from urllib.parse import urlencode

from . import lit_adapters as adapters
from . import lit_content as content
from . import lit_http as transport
from .common import ArcError, decode, digest, encode


CHARTER = None
CHARTER_SHA256 = None
NS = 1_000_000_000
STOP = {
    "REDIRECT_DENIED", "AUTH_OR_PAYMENT_REQUIRED", "RIGHTS_UNRESOLVED",
    "UNEXPECTED_MEDIA", "NETWORK_DENIED",
}
SCHEMA = (
    """CREATE TABLE lit_live_session(
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        charter_sha256 TEXT NOT NULL REFERENCES lit_blobs(sha256), started_ns INTEGER NOT NULL,
        ended_ns INTEGER, stop_reason TEXT
    )""",
    """CREATE TABLE lit_live_attempts(
        ordinal INTEGER PRIMARY KEY CHECK(ordinal>0),
        step INTEGER NOT NULL CHECK(step>=0), try INTEGER NOT NULL CHECK(try IN (1,2)),
        started_ns INTEGER NOT NULL, ended_ns INTEGER,
        capture_id TEXT UNIQUE REFERENCES lit_captures(id),
        receipt_sha256 TEXT REFERENCES lit_blobs(sha256),
        UNIQUE(step,try)
    )""",
)


def freeze():
    if CHARTER is None:
        raise ArcError("CHARTER_UNAVAILABLE", "This distribution has no approved live acquisition charter", exit_code=2)
    raw = CHARTER.read_bytes()
    content.require(digest(raw) == CHARTER_SHA256, "CHARTER_INVALID", "Charter bytes differ from the frozen pilot")
    item = decode(raw, "CHARTER_INVALID")
    bounds = item["limits"]
    content.require(bounds == {
        "per_provider": 12, "total": 36, "concurrency": 1, "records": 10, "response_bytes": 524288,
        "request_seconds": 15, "session_seconds": 900, "interval_seconds": {
            "crossref": 1, "arxiv": 3.5, "openalex": 1,
        }, "cash_cost": 0,
    }, "CHARTER_INVALID", "Charter exceeds approved pilot limits")
    return raw, item


def iso_time(ns):
    return datetime.fromtimestamp(ns // NS, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def target_for(step):
    parameters = step["parameters"]
    content.require(not ({"mailto", "api_key", "token"} & parameters.keys()),
                    "CHARTER_INVALID", "The pilot is anonymous")
    return step["path"] + "?" + urlencode(parameters)


def spec_for(step, receipt):
    params = step["parameters"]
    query = params.get("query.bibliographic") or params.get("search_query") or params.get("filter")
    return {
        "route": step["provider"], "operation": step["operation"], "identifier": step["identifier"],
        "query": query if step["operation"] == "search" else None,
        "filters": {key: value for key, value in params.items() if key not in ("search_query", "query.bibliographic")},
        "page": 0, "cursor": None, "observed_at": iso_time(receipt["ended_ns"]),
        "status": receipt["status"] if receipt["disposition"] == "CAPTURED" else None,
    }


def result_for(step, spec, raw):
    params = step["parameters"]
    max_records = int(params.get("rows", params.get("max_results", "1")))
    return adapters.normalize_capture(
        spec, raw, max_records=max_records,
        parser_operation="search" if step["provider"] == "crossref" else None,
        expected_offset=0 if step["provider"] == "arxiv" else None,
    )


def retention(step, raw):
    """Check that the byte-exact body only carries material approved for this route."""
    if step["provider"] == "arxiv":
        root = adapters.xml_feed(raw)
        allowed_ns = (adapters.ATOM, adapters.OPEN_SEARCH, adapters.ARXIV_NS)
        content.require(all(isinstance(node.tag, str) and node.tag.startswith(allowed_ns)
                            and not (node.tag == adapters.ATOM + "content" or "base" in node.attrib)
                            for node in root.iter()), "RIGHTS_UNRESOLVED",
                        "Unexpected content in a descriptive Atom feed")
        return
    value = decode(raw, "MALFORMED_RESPONSE")
    if step["provider"] == "crossref" and isinstance(value, dict):
        message = value.get("message")
        if isinstance(message, dict):
            records = message.get("items")
            if isinstance(records, list):
                allowed = {key.lower() for key in step["parameters"]["select"].split(",")}
                content.require(all(isinstance(row, dict) and (set(key.lower() for key in row) <= allowed)
                                    for row in records), "RIGHTS_UNRESOLVED",
                                "Crossref returned fields outside the metadata selection")
    elif step["provider"] == "openalex" and isinstance(value, dict):
        allowed = set(step["parameters"]["select"].split(",")) | {"meta"}
        content.require(set(value) <= allowed, "RIGHTS_UNRESOLVED",
                        "OpenAlex returned fields outside the metadata selection")
    prohibited = {"abstract", "abstract_inverted_index", "full_text", "fulltext", "content", "pdf"}
    pending = [value]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            content.require(not (prohibited & {key.lower() for key in node}), "RIGHTS_UNRESOLVED",
                            "The response included fields whose retention was not cleared")
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)


def receipt_for(step, observation, started, ended):
    observation = observation if len(observation.wire) <= transport.MAX_RESPONSE else transport.Response(
        observation.status, observation.headers, error="RESPONSE_LIMIT")
    raw = observation.wire
    disposition = observation.error or "CAPTURED"
    if disposition == "CAPTURED" and observation.status == 200:
        try:
            retention(step, raw)
        except (ArcError, AttributeError) as error:
            disposition = error.reason if isinstance(error, ArcError) else "MALFORMED_RESPONSE"
    receipt = {
        "format": 1, "step_id": step["id"], "method": "GET",
        "url": "https://" + providers()[step["provider"]] + target_for(step),
        "request_headers": transport.headers_for(providers()[step["provider"]]),
        "started_ns": started, "ended_ns": ended, "status": observation.status,
        "headers": observation.headers, "redirect_host": observation.redirect_host,
        "error": observation.error, "os_error": observation.os_error,
        "observed_bytes": len(raw), "observed_sha256": digest(raw),
        "disposition": disposition, "retained": disposition == "CAPTURED",
    }
    return receipt, raw if receipt["retained"] else b""


def providers():
    return {"crossref": "api.crossref.org", "arxiv": "export.arxiv.org", "openalex": "api.openalex.org"}


def retry_delay(receipt):
    if receipt["status"] not in (429, 500, 502, 503, 504) or receipt["disposition"] != "CAPTURED":
        return None
    value = receipt["headers"].get("retry-after")
    if not value:
        return None
    if re.fullmatch(r"[0-9]{1,6}", value):
        return int(value)
    try:
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is not None:
            return max(0, math.ceil(retry_at.timestamp() - receipt["ended_ns"] / NS))
    except (ValueError, OverflowError):
        pass
    return None


def interval_ns(charter, provider, previous):
    seconds = charter["limits"]["interval_seconds"][provider]
    headers = previous["headers"] if previous else {}
    number = headers.get("x-rate-limit-limit", "")
    window = re.fullmatch(r"([0-9]{1,6}(?:\.[0-9]{1,6})?)(ms|s|m)", headers.get("x-rate-limit-interval", ""))
    if number.isascii() and number.isdigit() and 0 < int(number) and window:
        unit = {"ms": 0.001, "s": 1, "m": 60}[window[2]]
        seconds = max(seconds, float(window[1]) * unit / int(number))
    return math.ceil(NS * seconds)


def session_row(store):
    return store.db.execute("SELECT * FROM lit_live_session WHERE singleton=1").fetchone()


def read_receipt(store, checksum):
    initial = content.read_small(store.db, checksum, content.MAX_REQUEST)
    content.require(digest(initial) == checksum, "ARTIFACT_HASH_MISMATCH", "HTTP receipt digest differs")
    return decode(initial, "SEMANTIC_MISMATCH")


def validate_receipt(step, row, receipt, raw):
    status = receipt.get("status")
    headers = receipt.get("headers")
    error = receipt.get("error")
    content.require(type(receipt.get("retained")) is bool and isinstance(headers, dict)
                    and all(key in transport.RESPONSE_HEADERS and isinstance(value, str)
                            and len(value.encode("utf-8")) <= 512 and not any(c in value for c in "\r\n\x00")
                            for key, value in headers.items())
                    and (status is None or type(status) is int and 100 <= status <= 599)
                    and (error is None or error in transport.ERRORS),
                    "SEMANTIC_MISMATCH", "Invalid HTTP receipt fields")
    if receipt["retained"]:
        observation = transport.Response(status, headers, raw, error, receipt["redirect_host"], receipt["os_error"])
        actual, _ = receipt_for(step, observation, row["started_ns"], row["ended_ns"])
        content.require(receipt == actual, "SEMANTIC_MISMATCH", "Retained body differs from its capture receipt")
    else:
        observation = transport.Response(status, headers, b"", error, receipt["redirect_host"], receipt["os_error"])
        actual, _ = receipt_for(step, observation, row["started_ns"], row["ended_ns"])
        if receipt["disposition"] in ("RIGHTS_UNRESOLVED", "MALFORMED_RESPONSE"):
            # A withheld body is represented by its digest and cannot be replayed as a source.
            actual.update(disposition=receipt["disposition"], retained=False,
                          observed_sha256=receipt["observed_sha256"], observed_bytes=receipt["observed_bytes"])
            content.require(status == 200 and error is None and 0 <= receipt["observed_bytes"] <= transport.MAX_RESPONSE
                            and re.fullmatch(r"[a-f0-9]{64}", receipt["observed_sha256"]) is not None,
                            "SEMANTIC_MISMATCH", "Invalid withheld response receipt")
        content.require(raw == b"" and actual == receipt, "SEMANTIC_MISMATCH", "Invalid withheld capture")


def verify_session(store):
    """Replay scheduling and return the validated intent binding for each capture."""
    if store.run()["namespace"] != "live":
        return {}
    session = session_row(store)
    output = {}
    seen = Counter()
    last = {}
    prior = None
    expected_step = 0
    blocked = False
    rows = store.db.execute("SELECT * FROM lit_live_attempts ORDER BY ordinal").fetchall()
    if session is None:
        content.require(not rows, "SEMANTIC_MISMATCH", "Acquisition attempts lack a frozen intent")
        return output
    raw, charter = freeze()
    checksum = session["charter_sha256"]
    content.require(content.read_small(store.db, checksum, content.MAX_REQUEST) == raw and checksum == digest(raw),
                    "SEMANTIC_MISMATCH", "Stored charter differs from the frozen pilot")
    start = session["started_ns"]
    deadline = start + charter["limits"]["session_seconds"] * NS
    content.require(start > 0 and len(rows) <= charter["limits"]["total"], "SEMANTIC_MISMATCH", "Invalid session bounds")
    for ordinal, row in enumerate(rows, 1):
        content.require(not blocked and row["ordinal"] == ordinal and row["step"] < len(charter["requests"])
                        and start <= row["started_ns"] < deadline,
                        "SEMANTIC_MISMATCH", "Attempt is outside the frozen schedule")
        step = charter["requests"][row["step"]]
        provider = step["provider"]
        seen[provider] += 1
        content.require(seen[provider] <= charter["limits"]["per_provider"],
                        "SEMANTIC_MISMATCH", "Provider request budget exceeded")
        previous = last.get(provider)
        content.require(previous is None or row["started_ns"] >= previous["started_ns"] + interval_ns(charter, provider, previous),
                        "SEMANTIC_MISMATCH", "Provider interval is inconsistent")
        if row["try"] == 2:
            delay = retry_delay(prior) if prior else None
            content.require(row["step"] == expected_step - 1 and prior is not None and prior["try"] == 1
                            and delay is not None and row["started_ns"] >= prior["ended_ns"] + delay * NS,
                            "SEMANTIC_MISMATCH", "Retry is unsupported by the preceding receipt")
        else:
            content.require(row["step"] == expected_step, "SEMANTIC_MISMATCH", "Frozen request sequence differs")
            expected_step += 1
        content.require(prior is None or row["started_ns"] >= prior["ended_ns"],
                        "SEMANTIC_MISMATCH", "More than one request was active")
        if row["ended_ns"] is None:
            content.require(ordinal == len(rows) and row["capture_id"] is None and row["receipt_sha256"] is None
                            and session["ended_ns"] is None,
                            "SEMANTIC_MISMATCH", "Incomplete attempt has a completed transition")
            break
        content.require(row["ended_ns"] >= row["started_ns"] and row["capture_id"] and row["receipt_sha256"],
                        "SEMANTIC_MISMATCH", "Completed attempt lacks an HTTP receipt")
        capture = store.db.execute("SELECT * FROM lit_captures WHERE id=?", (row["capture_id"],)).fetchone()
        content.require(capture is not None, "SEMANTIC_MISMATCH", "Attempt capture is missing")
        receipt = read_receipt(store, row["receipt_sha256"])
        data = content.read_small(store.db, capture["response_sha256"], content.MAX_RESPONSE)
        validate_receipt(step, row, receipt, data)
        output[row["capture_id"]] = (step, spec_for(step, receipt), row["receipt_sha256"])
        prior = last[provider] = {**receipt, "try": row["try"]}
        blocked = receipt["disposition"] in STOP
    if session["ended_ns"] is not None:
        reason = session["stop_reason"]
        exhausted = session["ended_ns"] >= deadline
        if expected_step < len(charter["requests"]):
            provider = charter["requests"][expected_step]["provider"]
            previous = last.get(provider)
            if previous:
                exhausted |= previous["started_ns"] + interval_ns(charter, provider, previous) >= deadline
        content.require((prior is None or session["ended_ns"] >= prior["ended_ns"])
                        and (reason == "ROUTES_EXERCISED" and not blocked and expected_step == len(charter["requests"])
                             or blocked and reason == prior["disposition"]
                             or reason == "SESSION_LIMIT" and exhausted
                             or reason == "REQUEST_BUDGET" and (len(rows) >= charter["limits"]["total"]
                                 or max(seen.values(), default=0) >= charter["limits"]["per_provider"])),
                        "SEMANTIC_MISMATCH", "Session closure differs from the captured attempts")
    else:
        content.require(session["stop_reason"] is None, "SEMANTIC_MISMATCH", "Unclosed session has a stop reason")
    return output


def acquisition_report(store):
    content.require(store.run()["namespace"] == "live", "PROVENANCE_CONFLICT", "The live pilot requires a live study")
    store.check_quota()
    store.verify_captures()
    session = session_row(store)
    attempts = []
    for row in store.db.execute("SELECT * FROM lit_live_attempts ORDER BY ordinal"):
        detail = read_receipt(store, row["receipt_sha256"]) if row["receipt_sha256"] else {"disposition": "USAGE_UNKNOWN"}
        capture = store.db.execute("SELECT * FROM lit_captures WHERE id=?", (row["capture_id"],)).fetchone()
        attempts.append({**dict(row), **detail, "bibliographic_outcome": (
            decode(capture["outcome"].encode(), "SEMANTIC_MISMATCH") if capture else None),
            "response_sha256": capture["response_sha256"] if capture else None})
    state = "NOT_STARTED" if session is None else session["stop_reason"] or "INCOMPLETE"
    return {"status": "ACQUISITION_INSPECTED", **store.header(), "state": state,
            "charter_sha256": digest(freeze()[0]), "attempts": attempts, "reserved_requests": len(attempts),
            "http_responses": sum(attempt.get("status") is not None for attempt in attempts),
            "usable_captures": sum(bool(attempt["bibliographic_outcome"] and
                attempt["bibliographic_outcome"]["disposition"] in
                {"SAVED_LOOKUP", "PARTIAL_SEARCH", "NOT_FOUND_IN_CAPTURE"}) for attempt in attempts),
            "cash_cost": 0, "completeness": "NOT_ESTABLISHED"}


def acquire(path, *, exchange=None):
    from .lit_store import open_literature

    if exchange is None:
        raise ArcError("CHARTER_UNAVAILABLE", "Live acquisition is unavailable in this distribution", exit_code=2)
    raw, charter = freeze()
    with open_literature(path, write=True) as store:
        content.require(store.run()["namespace"] == "live", "PROVENANCE_CONFLICT", "The live pilot requires a live study")
        if session_row(store) is not None:
            return acquisition_report(store)
        checksum = content.save_small(store.db, raw, content.MAX_REQUEST)
        start = time.time_ns()
        store.db.execute("INSERT INTO lit_live_session VALUES(1,?,?,NULL,NULL)", (checksum, start))
    limits = charter["limits"]
    deadline = start + limits["session_seconds"] * NS
    monotonic_deadline = time.monotonic() + limits["session_seconds"]
    total, seen, last = 0, Counter(), {}
    stop_reason = "ROUTES_EXERCISED"
    for index, step in enumerate(charter["requests"]):
        provider = step["provider"]
        host = providers()[provider]
        repeat_after = 0
        for attempt in (1, 2):
            previous = last.get(provider)
            next_start = previous["started_ns"] + interval_ns(charter, provider, previous) if previous else start
            next_start = max(next_start, repeat_after)
            if total >= limits["total"] or seen[provider] >= limits["per_provider"]:
                stop_reason = "REQUEST_BUDGET"
                break
            if next_start >= deadline:
                # A Retry-After beyond the charter does not authorize an extra wait or request.
                if attempt == 1:
                    stop_reason = "SESSION_LIMIT"
                break
            wait_s = (next_start - time.time_ns()) / NS
            if wait_s > 0:
                time.sleep(wait_s)
            with open_literature(path, write=True) as store:
                started = time.time_ns()
                timeout = min(limits["request_seconds"], (deadline - started) / NS,
                              monotonic_deadline - time.monotonic())
                if timeout <= 0:
                    stop_reason = "SESSION_LIMIT"
                    break
                total += 1
                seen[provider] += 1
                store.db.execute("INSERT INTO lit_live_attempts VALUES(?,?,?,?,NULL,NULL,NULL)",
                                 (total, index, attempt, started))
            # The intent is committed before the only call site which can send an HTTP request.
            remaining = timeout - max(0, (time.time_ns() - started) / NS)
            response = exchange(host, target_for(step), remaining) if remaining > 0 else transport.Response(
                None, {}, error="TIMEOUT")
            ended = time.time_ns()
            receipt, retained = receipt_for(step, response, started, ended)
            with open_literature(path, write=True) as store:
                spec = spec_for(step, receipt)
                summary, records = result_for(step, spec, retained)
                capture = store.record_capture(encode(spec), retained, spec, summary, records)
                receipt_id = content.save_small(store.db, encode(receipt), content.MAX_REQUEST)
                store.db.execute("UPDATE lit_live_attempts SET ended_ns=?,capture_id=?,receipt_sha256=? WHERE ordinal=?",
                                 (ended, capture["capture_id"], receipt_id, total))
            last[provider] = receipt
            if receipt["disposition"] in STOP:
                stop_reason = receipt["disposition"]
                break
            retry = retry_delay(receipt)
            if retry is None or ended + retry * NS >= deadline:
                break
            repeat_after = ended + retry * NS
        if stop_reason != "ROUTES_EXERCISED":
            break
    with open_literature(path, write=True) as store:
        end = time.time_ns()
        store.db.execute("UPDATE lit_live_session SET ended_ns=?,stop_reason=? WHERE singleton=1", (end, stop_reason))
        return acquisition_report(store)
