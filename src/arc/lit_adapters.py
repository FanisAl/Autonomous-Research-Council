"""Narrow parsers for saved bibliographic responses. No transport is installed."""
from dataclasses import dataclass
from datetime import datetime
import re
import xml.etree.ElementTree as ET

from .common import ArcError, decode
from .lit_content import MAX_RESPONSE, require


ROUTES = ("crossref", "arxiv", "openalex")
MAX_PAGE = 100
DOI = re.compile(r"10\.\d{4,9}/[a-z0-9._;()/:+\-]{1,180}")
ARXIV = re.compile(r"(?P<base>\d{4}\.\d{4,5}|[a-z][a-z.\-]{1,30}/\d{7})(?P<edition>v[1-9]\d{0,3})?")
OPENALEX = re.compile(r"w[1-9]\d{0,18}")
LOCAL_ID = re.compile(r"[a-z0-9][a-z0-9._\-]{0,95}")
ATOM = "{http://www.w3.org/2005/Atom}"
OPEN_SEARCH = "{http://a9.com/-/spec/opensearch/1.1/}"
ARXIV_NS = "{http://arxiv.org/schemas/atom}"
UNKNOWN = "UNKNOWN"


def identifier(value, scheme=None, *, pinned=False):
    require(isinstance(value, str) and 1 <= len(value) <= 240, "INVALID_IDENTIFIER", "Expected a bounded identifier")
    key = value.strip().lower()
    aliases = {
        "https://doi.org/": "doi", "http://doi.org/": "doi",
        "https://arxiv.org/abs/": "arxiv", "http://arxiv.org/abs/": "arxiv",
        "https://openalex.org/": "openalex", "http://openalex.org/": "openalex",
    }
    for prefix, label in aliases.items():
        if key.startswith(prefix):
            key = label + ":" + key.removeprefix(prefix)
            break
    names = {"doi": DOI, "arxiv": ARXIV, "openalex": OPENALEX, "local": LOCAL_ID}
    label, _, suffix = key.partition(":")
    if label not in names and scheme:
        label, suffix = scheme, key
    elif label not in names and DOI.fullmatch(key):
        label, suffix = "doi", key
    require(label in names and (scheme is None or label == scheme) and names[label].fullmatch(suffix),
            "INVALID_IDENTIFIER", "Unsupported or malformed identifier")
    if pinned and label == "arxiv":
        require(ARXIV.fullmatch(suffix)["edition"] is not None, "INVALID_IDENTIFIER", "An exact arXiv version is required")
    return f"{label}:{suffix}"


def work_key(key):
    label, suffix = key.split(":", 1)
    return f"arxiv:{ARXIV.fullmatch(suffix)['base']}" if label == "arxiv" else key


def edition(key):
    if key.startswith("arxiv:"):
        return ARXIV.fullmatch(key.removeprefix("arxiv:"))["edition"]
    return "doi" if key.startswith("doi:") else "record"


def text(value, limit, field, *, optional=False, reason="MALFORMED_RESPONSE"):
    if optional and value is None:
        return None
    require(isinstance(value, str) and 0 < len(value) <= limit and value.strip(),
            reason, f"Invalid {field}")
    try:
        raw = value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ArcError(reason, f"Invalid UTF-8 scalar in {field}") from error
    require(len(raw) <= limit and "\x00" not in value, reason, f"Invalid {field}")
    return value


def shape(record, fields, reason):
    require(isinstance(record, dict) and set(record) == set(fields), reason, "Unexpected or missing record fields")
    return record


def request(data):
    reason = "INVALID_CAPTURE"
    item = shape(decode(data, reason), ("route", "operation", "identifier", "query", "filters",
                                       "page", "cursor", "observed_at", "status"), reason)
    require(item["route"] in ROUTES and item["operation"] in ("lookup", "search"), reason, "Unsupported capture route")
    require(type(item["page"]) is int and 0 <= item["page"] <= 10000, reason, "Invalid page")
    require(item["status"] is None or type(item["status"]) is int and 100 <= item["status"] <= 599,
            reason, "Invalid recorded HTTP status")
    observed = text(item["observed_at"], 20, "UTC observation time", reason=reason)
    try:
        parsed = datetime.strptime(observed, "%Y-%m-%dT%H:%M:%SZ")
        require(parsed.strftime("%Y-%m-%dT%H:%M:%SZ") == observed, reason, "Time must use canonical UTC format")
    except ValueError as error:
        raise ArcError(reason, "Invalid UTC observation time") from error
    text(item["cursor"], 2048, "cursor", optional=True, reason=reason)
    require(isinstance(item["filters"], dict) and len(item["filters"]) <= 12, reason, "Invalid capture filters")
    for field, value in item["filters"].items():
        text(field, 64, "filter name", reason=reason)
        text(value, 512, "filter value", reason=reason)
    if item["operation"] == "lookup":
        scheme = {"crossref": "doi", "arxiv": "arxiv"}.get(item["route"])
        key = identifier(item["identifier"], scheme)
        require((item["route"] != "openalex" or key.startswith(("doi:", "openalex:", "arxiv:")))
                and item["query"] is None and item["cursor"] is None and item["page"] == 0,
                reason, "Invalid lookup descriptor")
    else:
        require(item["identifier"] is None, reason, "Search descriptor must not include a lookup identifier")
        text(item["query"], 1024, "query", reason=reason)
    return item


@dataclass(frozen=True)
class Bibliography:
    identifier: str
    title: str
    kind: str
    authors: tuple = ()
    year: int | None = None
    abstract: str | None = None
    aliases: tuple = ()
    links: tuple = ()
    integrity: str = UNKNOWN


@dataclass(frozen=True)
class Page:
    records: tuple
    total_hint: int | None = None
    cursor_hint: str | None = None
    offset: int | None = None


def obj(value):
    require(isinstance(value, dict), "MALFORMED_RESPONSE", "Expected a bibliographic object")
    return value


def sequence(value, limit=MAX_PAGE):
    require(isinstance(value, list) and len(value) <= limit, "MALFORMED_RESPONSE", "Invalid response array or item limit")
    return value


def total(value):
    require(value is None or type(value) is int and 0 <= value <= 10**10,
            "MALFORMED_RESPONSE", "Invalid provider total hint")
    return value


def year(value):
    require(value is None or type(value) is int and 1 <= value <= 9999,
            "MALFORMED_RESPONSE", "Invalid bibliographic year")
    return value


def signal(kind):
    return {"retraction": "RETRACTED", "withdrawal": "RETRACTED",
            "correction": "CORRECTED", "erratum": "CORRECTED",
            "expression-of-concern": "CONCERN", "expression_of_concern": "CONCERN"}.get(kind, UNKNOWN)


def crossref_record(body):
    item = obj(body)
    key = identifier(item.get("DOI"), "doi")
    titles = sequence(item.get("title"), 8)
    require(bool(titles), "MALFORMED_RESPONSE", "Crossref title is missing")
    title = text(titles[0], 1024, "title")
    authors = []
    for person in sequence(item.get("author", []), 64):
        person = obj(person)
        names = [text(person.get(field), 128, "author name", optional=True) for field in ("given", "family")]
        if any(names):
            authors.append(" ".join(part for part in names if part))
    issued = year(obj(item.get("issued", {})).get("year"))
    if "date-parts" in obj(item.get("issued", {})):
        dates = sequence(item["issued"]["date-parts"], 8)
        if dates:
            parts = sequence(dates[0], 3)
            issued = year(parts[0]) if parts else None
    links = []
    for field in ("updated-by", "update-to"):
        for value in sequence(item.get(field, []), 32):
            update = obj(value)
            kind = text(update.get("type"), 64, "update type")
            links.append((field, identifier(update.get("DOI"), "doi"), signal(kind)))
    relation = obj(item.get("relation", {}))
    for kind in ("is-preprint-of", "has-preprint", "is-version-of", "has-version", "is-identical-to"):
        for relation_item in sequence(relation.get(kind, []), 32):
            info = obj(relation_item)
            if info.get("id-type") == "doi":
                links.append((kind, identifier(info.get("id"), "doi"), UNKNOWN))
    kind = "PREPRINT" if item.get("type") == "posted-content" else "PUBLICATION"
    return Bibliography(key, title, kind, tuple(authors), issued,
                        text(item.get("abstract"), 8192, "abstract", optional=True), links=tuple(links))


def crossref(raw, operation):
    data = decode(raw, "MALFORMED_RESPONSE")
    expected = "work" if operation == "lookup" else "work-list"
    require(data.get("status") == "ok" and data.get("message-type") == expected,
            "MALFORMED_RESPONSE", "Unexpected saved Crossref envelope")
    body = obj(data.get("message"))
    if operation == "lookup":
        return Page((crossref_record(body),))
    return Page(tuple(crossref_record(item) for item in sequence(body.get("items"))),
                total(body.get("total-results")), text(body.get("next-cursor"), 2048, "cursor", optional=True))


def openalex_record(body):
    item = obj(body)
    alex = identifier(item.get("id"), "openalex")
    doi = identifier(item["doi"], "doi") if item.get("doi") else None
    ids = obj(item.get("ids", {}))
    arxiv_id = identifier(ids["arxiv"], "arxiv") if ids.get("arxiv") else None
    authors = []
    for authorship in sequence(item.get("authorships", []), 64):
        name = obj(obj(authorship).get("author", {})).get("display_name")
        if name:
            authors.append(text(name, 256, "author"))
    declaration = item.get("is_retracted")
    require(declaration is None or type(declaration) is bool,
            "MALFORMED_RESPONSE", "Invalid OpenAlex retraction indicator")
    links = []
    if arxiv_id:
        links.append(("arxiv-reference", arxiv_id, UNKNOWN))
    if doi:
        links.append(("provider-alias", alex, UNKNOWN))
    kind = "PREPRINT" if item.get("type") == "preprint" else "PUBLICATION"
    return Bibliography(doi or alex, text(item.get("display_name") or item.get("title"), 1024, "title"),
                        kind, tuple(authors), year(item.get("publication_year")),
                        openalex_abstract(item.get("abstract_inverted_index")),
                        aliases=(alex,) if doi else (), links=tuple(links),
                        integrity="RETRACTED" if declaration else UNKNOWN)


def openalex_abstract(value):
    if value is None:
        return None
    words = obj(value)
    require(len(words) <= 2048, "MALFORMED_RESPONSE", "OpenAlex abstract index exceeds its item limit")
    tokens = {}
    for word, positions in words.items():
        text(word, 256, "OpenAlex abstract token")
        require(not any(character.isspace() for character in word), "MALFORMED_RESPONSE", "Invalid abstract token")
        for position in sequence(positions, 2048):
            require(type(position) is int and 0 <= position < 2048 and position not in tokens,
                    "MALFORMED_RESPONSE", "Invalid or duplicate abstract position")
            tokens[position] = word
    if not tokens:
        return None
    require(max(tokens) == len(tokens) - 1, "MALFORMED_RESPONSE", "OpenAlex abstract index has gaps")
    return text(" ".join(tokens[i] for i in range(len(tokens))), 8192, "reconstructed abstract")


def openalex(raw, operation):
    data = decode(raw, "MALFORMED_RESPONSE")
    if operation == "lookup":
        return Page((openalex_record(data),))
    meta = obj(data.get("meta"))
    return Page(tuple(openalex_record(item) for item in sequence(data.get("results"))),
                total(meta.get("count")), text(meta.get("next_cursor"), 2048, "cursor", optional=True))


def xml_feed(raw):
    try:
        plain = raw.decode("utf-8-sig")
        require(not re.search(r"<!\s*(DOCTYPE|ENTITY)\b", plain, re.IGNORECASE),
                "MALFORMED_RESPONSE", "DTD and entity declarations are disabled")
        parser = ET.XMLPullParser(events=("start", "end"))
        root = None
        depth = count = 0
        for start in range(0, len(plain), 4096):
            parser.feed(plain[start:start + 4096])
            for label, element in parser.read_events():
                if label == "start":
                    root = element if root is None else root
                    depth += 1
                    count += 1
                    require(depth <= 32 and count <= 20000, "MALFORMED_RESPONSE", "Atom structure exceeds limits")
                else:
                    depth -= 1
        parser.close()
        require(root is not None and root.tag == ATOM + "feed", "MALFORMED_RESPONSE", "Expected an Atom feed")
        return root
    except (UnicodeError, ET.ParseError) as error:
        raise ArcError("MALFORMED_RESPONSE", "Invalid saved Atom response") from error


def arxiv_number(value):
    if value is None:
        return None
    require(re.fullmatch(r"\d{1,10}", value) is not None, "MALFORMED_RESPONSE", "Invalid Atom pagination integer")
    return int(value)


def arxiv(raw, _operation):
    root = xml_feed(raw)
    entries = root.findall(ATOM + "entry")
    require(len(entries) <= MAX_PAGE, "MALFORMED_RESPONSE", "Atom page has too many entries")
    records = []
    for entry in entries:
        raw_id = entry.findtext(ATOM + "id")
        if raw_id and raw_id.startswith(("https://arxiv.org/api/errors", "http://arxiv.org/api/errors")):
            raise ArcError("RETRIEVAL_FAILED", "The saved Atom feed reports a provider error")
        key = identifier(raw_id, "arxiv", pinned=True)
        title = text(entry.findtext(ATOM + "title"), 1024, "title")
        published = entry.findtext(ATOM + "published")
        issued = year(int(published[:4])) if published and re.match(r"\d{4}-", published) else None
        authors = tuple(text(node.findtext(ATOM + "name"), 256, "author")
                        for node in sequence(entry.findall(ATOM + "author"), 64))
        doi = entry.findtext(ARXIV_NS + "doi")
        links = (("reported-publication", identifier(doi, "doi"), UNKNOWN),) if doi else ()
        records.append(Bibliography(key, " ".join(title.split()), "PREPRINT", authors, issued,
                                    text(entry.findtext(ATOM + "summary"), 8192, "abstract", optional=True),
                                    links=links))
    offset = arxiv_number(root.findtext(OPEN_SEARCH + "startIndex"))
    found = total(arxiv_number(root.findtext(OPEN_SEARCH + "totalResults")))
    following = str(offset + len(records)) if records and offset is not None and found is not None and offset + len(records) < found else None
    return Page(tuple(records), found, following, offset)


def parse_response(route, raw, operation):
    require(route in ROUTES and operation in ("lookup", "search"), "INVALID_CAPTURE", "Unsupported adapter or operation")
    require(len(raw) <= MAX_RESPONSE, "RESOURCE_LIMIT", "Provider response exceeds its byte limit")
    return {"crossref": crossref, "arxiv": arxiv, "openalex": openalex}[route](raw, operation)


def matches_lookup(expected, record):
    if expected in (record.identifier, *record.aliases):
        return True
    return expected.startswith("arxiv:") and work_key(expected) == expected and work_key(record.identifier) == expected


def normalize_capture(descriptor, raw, *, max_records=MAX_PAGE, parser_operation=None, expected_offset=None):
    status = descriptor["status"]
    result = {"disposition": "RETRIEVAL_FAILED", "complete": False, "returned": 0, "total_hint": None,
              "cursor_hint": None, "identity": "UNRESOLVED", "verified_identifier": None, "issue": None}
    if status == 404:
        result["disposition"] = "NOT_FOUND_IN_CAPTURE"
        return result, ()
    if status != 200:
        return result, ()
    try:
        page = parse_response(descriptor["route"], raw, parser_operation or descriptor["operation"])
        require(len(page.records) <= max_records and (expected_offset is None or page.offset == expected_offset),
                "MALFORMED_RESPONSE", "Returned page differs from the requested page bound or offset")
    except ArcError as error:
        result["disposition"] = "RETRIEVAL_FAILED" if error.reason == "RETRIEVAL_FAILED" else "MALFORMED_RESPONSE"
        result["issue"] = error.reason
        return result, ()
    result.update(returned=len(page.records), total_hint=page.total_hint, cursor_hint=page.cursor_hint)
    if descriptor["operation"] == "lookup":
        scheme = {"crossref": "doi", "arxiv": "arxiv"}.get(descriptor["route"])
        key = identifier(descriptor["identifier"], scheme)
        if len(page.records) == 1 and matches_lookup(key, page.records[0]):
            result.update(disposition="SAVED_LOOKUP", identity="VERIFIED_IN_CAPTURE", verified_identifier=key)
        else:
            result["disposition"] = "IDENTIFIER_MISMATCH" if page.records else "NOT_FOUND_IN_CAPTURE"
    else:
        result["disposition"] = "PARTIAL_SEARCH"
        result["identity"] = "OBSERVED_IN_SEARCH"
    return result, page.records
