"""Physical PDF pages, exact text spans and reproducible extraction bindings."""
from datetime import date
from importlib.metadata import PackageNotFoundError, distribution
from os import name as os_name
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from . import lit_adapters as adapters, lit_content as content, lit_pdf_worker as worker
from .common import ArcError, decode, digest, encode, is_digest
from .lit_http import worker_env


VERSION = 3
MAX_DOCUMENTS = 8
MAX_CORPUS_PAGES = 1000
WORKER = Path(worker.__file__).resolve()
SCHEMA = (
    """CREATE TABLE lit_pdf_extractions(
        id TEXT PRIMARY KEY NOT NULL, document TEXT NOT NULL REFERENCES lit_documents(id),
        recipe_sha256 TEXT NOT NULL REFERENCES lit_blobs(sha256), rights_attestation TEXT NOT NULL,
        UNIQUE(document,recipe_sha256,rights_attestation)
    )""",
    """CREATE TABLE lit_pdf_pages(
        extraction TEXT NOT NULL REFERENCES lit_pdf_extractions(id), idx INTEGER NOT NULL,
        pdf_label TEXT, rotation INTEGER NOT NULL, text_sha256 TEXT NOT NULL REFERENCES lit_blobs(sha256),
        binding_sha256 TEXT NOT NULL, PRIMARY KEY(extraction,idx)
    )""",
    """CREATE TABLE lit_pdf_spans(
        id TEXT PRIMARY KEY NOT NULL REFERENCES lit_blobs(sha256),
        extraction TEXT NOT NULL, idx INTEGER NOT NULL,
        FOREIGN KEY(extraction,idx) REFERENCES lit_pdf_pages(extraction,idx)
    )""",
)
TABLES = ("lit_pdf_extractions", "lit_pdf_pages", "lit_pdf_spans")


def _attach_windows_job(process):
    from ctypes import Structure, WinDLL, WinError, byref, c_size_t, c_uint64, c_int64, sizeof
    from ctypes.wintypes import BOOL, DWORD, HANDLE, LPVOID

    class Basic(Structure):
        _fields_ = [
            ("process_time", c_int64), ("job_time", c_int64), ("flags", DWORD),
            ("working_min", c_size_t), ("working_max", c_size_t), ("active_processes", DWORD),
            ("affinity", c_size_t), ("priority_class", DWORD), ("scheduling_class", DWORD),
        ]

    class Extended(Structure):
        _fields_ = [
            ("basic", Basic), ("io", c_uint64 * 6), ("process_memory", c_size_t), ("job_memory", c_size_t),
            ("peak_process_memory", c_size_t), ("peak_job_memory", c_size_t),
        ]

    kernel = WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [LPVOID, LPVOID]
    kernel.CreateJobObjectW.restype = HANDLE
    kernel.SetInformationJobObject.argtypes = [HANDLE, DWORD, LPVOID, DWORD]
    kernel.SetInformationJobObject.restype = BOOL
    kernel.AssignProcessToJobObject.argtypes = [HANDLE, HANDLE]
    kernel.AssignProcessToJobObject.restype = BOOL
    kernel.CloseHandle.argtypes = [HANDLE]
    kernel.CloseHandle.restype = BOOL
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise WinError()
    limits = Extended()
    limits.basic.flags = 0x0002 | 0x0008 | 0x0100 | 0x2000
    limits.basic.process_time = worker.MAX_CPU_SECONDS * 10_000_000
    limits.basic.active_processes = 1
    limits.process_memory = worker.MAX_MEMORY
    if not kernel.SetInformationJobObject(job, 9, byref(limits), sizeof(limits)) or not kernel.AssignProcessToJobObject(
        job, HANDLE(int(process._handle))
    ):
        error = WinError()
        kernel.CloseHandle(job)
        raise error
    return lambda: kernel.CloseHandle(job)


def recipe():
    return {"schema": 1, "engine": "pypdf", "version": worker.PDF_VERSION, "settings": {
        "strict": True, **worker.LAYOUT, "ocr": False, "render": False,
    }, "worker_sha256": digest(WORKER.read_bytes()), "page_index_base": 0, "max_pages": worker.MAX_PAGES,
        "max_page_text": worker.MAX_PAGE_TEXT, "max_output": worker.MAX_OUTPUT,
        "max_cpu_seconds": worker.MAX_CPU_SECONDS, "max_memory_bytes": worker.MAX_MEMORY,
        "wall_seconds": worker.WALL_SECONDS}


def parse_pages(stream, temp, *, mode="layout"):
    try:
        library = distribution("pypdf")
    except PackageNotFoundError as error:
        raise ArcError("PDF_RUNTIME_UNAVAILABLE", "The pinned pypdf distribution is required", exit_code=2) from error
    if library.version != worker.PDF_VERSION or sys.platform not in ("win32", "linux", "darwin"):
        raise ArcError("PDF_RUNTIME_UNAVAILABLE", "The pinned parser and a supported resource guard are required",
                       exit_code=2)
    barrier = temp / "pdf-worker-ready"
    close_job = None
    try:
        args = [sys.executable, "-I", "-B", str(WORKER), str(library.locate_file("").resolve()), str(barrier), mode]
        process = subprocess.Popen(args, stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   cwd=temp, env=worker_env())
        try:
            if os_name == "nt":
                close_job = _attach_windows_job(process)
                barrier.touch(exist_ok=False)
            output, stderr = process.communicate(timeout=worker.WALL_SECONDS)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
            if close_job is not None:
                close_job()
    except subprocess.TimeoutExpired as error:
        raise ArcError("PDF_RESOURCE_LIMIT", "PDF extraction reached its wall limit", exit_code=2) from error
    except OSError as error:
        raise ArcError("PDF_RUNTIME_UNAVAILABLE", f"Cannot apply the PDF process guard: {error}", exit_code=2) from error
    if process.returncode == 3:
        raise ArcError("PDF_RUNTIME_UNAVAILABLE", "PDF worker refused the selected parser environment", exit_code=2)
    if process.returncode:
        # Worker diagnostics may include PDF-controlled text. Publish only bounded error classes.
        error_type = stderr.decode("ascii", "ignore").splitlines()[-1:] or ["NO_DIAGNOSTIC"]
        tag = error_type[0] if re.fullmatch(r"[A-Za-z_]{1,48}", error_type[0]) else "PARSER_ERROR"
        raise ArcError("PDF_EXTRACTION_REFUSED", "PDF parser rejected or could not read the file",
                       exit_code=2, parser_exit=process.returncode, parser_error=tag)
    content.require(0 < len(output) <= worker.MAX_OUTPUT, "PDF_RESOURCE_LIMIT", "PDF output exceeds limits")
    pages = [decode(line, "PDF_EXTRACTION_REFUSED") for line in output.splitlines()]
    content.require(0 < len(pages) <= worker.MAX_PAGES, "PDF_RESOURCE_LIMIT", "Invalid number of physical pages")
    for index, value in enumerate(pages):
        validate_page_output(value, index)
    return pages


def identify_local_arxiv(root, relative, identifier, version_date, title):
    exact = adapters.identifier(identifier, "arxiv", pinned=True)
    try:
        expected_date = date.fromisoformat(version_date)
    except ValueError as error:
        raise ArcError("INVALID_SOURCE_VERSION", "Provide the recorded version date as YYYY-MM-DD") from error
    title = adapters.text(title, 1024, "expected source title", reason="INVALID_SOURCE_VERSION")
    with content.selected_file(root, relative) as (source, size), tempfile.TemporaryDirectory(
        prefix="ARC M2b PDF identity "
    ) as folder:
        checksum, observed_size = content.stream(source, content.MAX_DOCUMENT, pdf=True)
        content.require(observed_size == size, "ARTIFACT_HASH_MISMATCH", "Selected local bytes changed during the check")
        source.seek(0)
        page = parse_pages(source, Path(folder), mode="identity")[0]
        source.seek(0)
        content.require(content.stream(source, content.MAX_DOCUMENT, pdf=True) == (checksum, size),
                        "ARTIFACT_HASH_MISMATCH", "Local PDF changed while checking the version stamp")
    text = " ".join(page["text"].casefold().split())
    identifier_stamp = r"\barxiv\s*:\s*" + re.escape(exact.split(":", 1)[1]) + r"\b"
    months = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
    date_stamp = rf"\b0?{expected_date.day}\s+{months[expected_date.month - 1]}[a-z]*\s+{expected_date.year}\b"
    # PDF font runs can split a word. Require the exact series of title characters,
    # independently of the extractor's punctuation and whitespace boundaries.
    normalized_title = "".join(character for character in title.casefold() if character.isalnum())
    normalized_page = "".join(character for character in text if character.isalnum())
    content.require(re.search(identifier_stamp, text) is not None and re.search(date_stamp, text) is not None
                    and bool(normalized_title) and normalized_title in normalized_page, "PDF_VERSION_MISMATCH",
                    "The first physical page did not confirm the requested arXiv version, date and title")
    method = {"engine": "pypdf", "version": worker.PDF_VERSION, "strict": True,
              "settings": {"extraction_mode": "plain", "orientations": [0, 90, 180, 270]},
              "first_page": 0, "title_match": "exact casefolded alphanumeric sequence",
              "worker_sha256": digest(WORKER.read_bytes())}
    return {"status": "PRINTED_SOURCE_VERSION_MATCH", "identifier": exact, "version_date": expected_date.isoformat(),
            "path": str(Path(root).resolve() / relative), "pdf_sha256": checksum, "bytes": size,
            "identity_page_text_sha256": page["text_sha256"], "method": method,
            "method_sha256": digest(encode(method))}


def validate_page_output(value, index):
    reason = "PDF_EXTRACTION_REFUSED"
    adapters.shape(value, ("index", "pdf_label", "rotation_degrees", "text", "text_sha256"), reason)
    text = value["text"]
    content.require(type(value["index"]) is int and value["index"] == index
                    and type(value["rotation_degrees"]) is int and value["rotation_degrees"] % 90 == 0
                    and isinstance(text, str) and len(text.encode("utf-8")) <= worker.MAX_PAGE_TEXT
                    and digest(text.encode("utf-8")) == value["text_sha256"],
                    reason, "PDF worker page differs from its ordered text binding")
    adapters.text(value["pdf_label"], 256, "PDF page label", optional=True, reason=reason)


def page_binding(document, recipe_sha, index, label, rotation, text_sha):
    return {"document": document["id"], "pdf_sha256": document["blob_sha256"], "recipe_sha256": recipe_sha,
            "page_index": index, "pdf_label": label, "rotation_degrees": rotation, "page_sha256": text_sha}


def extraction_id(document, recipe_sha, attestation, pages):
    return digest(encode({"document": document, "recipe_sha256": recipe_sha,
                          "rights_attestation": attestation, "pages": pages}))


def extract_document(store, document_id, rights_attestation):
    content.require(store.run()["namespace"] == "live", "PROVENANCE_CONFLICT", "Use a live literature study")
    doc = store.get_document(document_id)
    content.require(doc is not None and doc["media"] == "application/pdf" and doc["access"] == "FULL_TEXT",
                    "MISSING_FULL_PDF", "An exact lawfully supplied full-text PDF revision is required")
    adapters.text(rights_attestation, 1024, "rights to make derivative text", reason="PDF_RIGHTS_REQUIRED")
    recipe_bytes = encode(recipe())
    recipe_sha = digest(recipe_bytes)
    if store.run()["version"] != VERSION:
        from . import lit_human_review
        for statement in (*SCHEMA, *lit_human_review.SCHEMA):
            store.db.execute(statement)
        store.db.execute("UPDATE literature_run SET version=? WHERE singleton=1", (VERSION,))
    known = store.db.execute("""SELECT id FROM lit_pdf_extractions
        WHERE document=? AND recipe_sha256=? AND rights_attestation=?""",
        (document_id, recipe_sha, rights_attestation)).fetchone()
    if known:
        return inspect_extraction(store, known["id"])
    blob = content.blob_row(store.db, doc["blob_sha256"])
    with tempfile.TemporaryDirectory(prefix="ARC M2b PDF ") as folder:
        temp = Path(folder)
        staged = temp / "document.pdf"
        with staged.open("xb") as target, store.db.blobopen("lit_blobs", "content", blob["id"], readonly=True) as source:
            actual = content.stream(source, content.MAX_DOCUMENT, target.write, pdf=True)
        content.require(actual == (doc["blob_sha256"], blob["size"]), "ARTIFACT_HASH_MISMATCH",
                        "PDF bytes differ from the selected revision")
        with staged.open("rb") as stream:
            pages = parse_pages(stream, temp)
    prior = store.db.execute("SELECT COUNT(*) FROM lit_pdf_pages").fetchone()[0]
    content.require(prior + len(pages) <= MAX_CORPUS_PAGES, "PDF_RESOURCE_LIMIT", "PDF corpus page limit exceeded")
    bound = [page_binding(doc, recipe_sha, p["index"], p["pdf_label"], p["rotation_degrees"], p["text_sha256"])
             for p in pages]
    bindings = [digest(encode(page)) for page in bound]
    key = extraction_id(document_id, recipe_sha, rights_attestation, bindings)
    content.save_small(store.db, recipe_bytes, content.MAX_REQUEST)
    store.db.execute("INSERT INTO lit_pdf_extractions VALUES(?,?,?,?)", (key, document_id, recipe_sha, rights_attestation))
    for page, binding in zip(pages, bindings, strict=True):
        checksum = content.save_small(store.db, page["text"].encode("utf-8"), worker.MAX_PAGE_TEXT)
        store.db.execute("INSERT INTO lit_pdf_pages VALUES(?,?,?,?,?,?)",
                         (key, page["index"], page["pdf_label"], page["rotation_degrees"], checksum, binding))
    return inspect_extraction(store, key)


def inspect_extraction(store, key):
    content.require(store.run()["version"] == VERSION and is_digest(key),
                    "MISSING_EXTRACTION", "Choose a committed PDF extraction")
    row = store.db.execute("SELECT * FROM lit_pdf_extractions WHERE id=?", (key,)).fetchone()
    content.require(row is not None, "MISSING_EXTRACTION", "Unknown PDF extraction")
    document = store.get_document(row["document"])
    recipe_bytes = content.read_small(store.db, row["recipe_sha256"], content.MAX_REQUEST)
    recipe_value = decode(recipe_bytes, "SEMANTIC_MISMATCH")
    adapters.text(row["rights_attestation"], 1024, "extraction rights", reason="SEMANTIC_MISMATCH")
    content.require(digest(recipe_bytes) == row["recipe_sha256"] and recipe_bytes == encode(recipe_value)
                    and recipe_value.get("schema") == 1 and recipe_value.get("page_index_base") == 0
                    and document is not None and document["media"] == "application/pdf" and document["access"] == "FULL_TEXT",
                    "SEMANTIC_MISMATCH", "PDF extraction recipe or document is inconsistent")
    pdf_sha = document["blob_sha256"]
    if pdf_sha not in store.verified_pdf_inputs:
        content.verify_blob(store.db, content.blob_row(store.db, pdf_sha))
        store.verified_pdf_inputs.add(pdf_sha)
    result = []
    for index, page in enumerate(store.db.execute(
        "SELECT * FROM lit_pdf_pages WHERE extraction=? ORDER BY idx", (key,)
    )):
        binding = page_binding(document, row["recipe_sha256"], index, page["pdf_label"], page["rotation"], page["text_sha256"])
        data = content.read_small(store.db, page["text_sha256"], worker.MAX_PAGE_TEXT)
        content.require(page["idx"] == index and digest(encode(binding)) == page["binding_sha256"]
                        and digest(data) == page["text_sha256"] and type(page["rotation"]) is int
                        and page["rotation"] % 90 == 0,
                        "SEMANTIC_MISMATCH", "Physical PDF page differs from its recorded binding")
        adapters.text(page["pdf_label"], 256, "PDF page label", optional=True, reason="SEMANTIC_MISMATCH")
        result.append({**binding, "binding_sha256": page["binding_sha256"], "printed_label": None,
                       "text_bytes": len(data), "layout_status": (
                           "EXTRACTED_REQUIRES_VISUAL_REVIEW" if data.strip() else "EMPTY_REQUIRES_VISUAL_REVIEW")})
    content.require(0 < len(result) <= worker.MAX_PAGES and extraction_id(
        row["document"], row["recipe_sha256"], row["rights_attestation"], [p["binding_sha256"] for p in result]
    ) == key, "SEMANTIC_MISMATCH", "PDF page set differs from its exact extraction")
    return {"status": "PDF_EXTRACTION_RECORDED", **store.header(), "extraction": key, "document": row["document"],
            "identifier": document["identifier"], "pdf_sha256": document["blob_sha256"],
            "rights": document["rights"], "rights_attestation": row["rights_attestation"],
            "source_label": document["source_label"], "recipe_sha256": row["recipe_sha256"],
            "recipe": recipe_value, "pages": result}


def check_span(store, raw):
    reason = "INVALID_PDF_SPAN"
    item = adapters.shape(decode(raw, reason), ("extraction", "document", "page_index", "page_sha256",
        "binding_sha256", "start", "length", "quote", "locator", "kind", "basis", "claim"), reason)
    from .lit_evidence import KINDS, LOCATORS

    extraction = inspect_extraction(store, item["extraction"])
    idx = item["page_index"]
    content.require(type(idx) is int and 0 <= idx < len(extraction["pages"])
                    and item["document"] == extraction["document"]
                    and item["kind"] in KINDS and item["basis"] in ("EXTRACTED", "INFERENCE"),
                    reason, "Span is outside the exact document revision or page layout")
    page = extraction["pages"][idx]
    content.require(item["page_sha256"] == page["page_sha256"] and item["binding_sha256"] == page["binding_sha256"],
                    "PAGE_BINDING_MISMATCH", "Passage declares a different physical page artifact")
    locator = adapters.shape(item["locator"], ("kind", "label"), reason)
    content.require(locator["kind"] in LOCATORS, reason, "Unsupported exact locator kind")
    adapters.text(locator["label"], 256, "locator label", reason=reason)
    adapters.text(item["claim"], 4096, "claim", reason=reason)
    content.require(isinstance(item["quote"], str) and item["quote"].strip() and type(item["start"]) is int
                    and type(item["length"]) is int and 0 < item["length"] <= content.MAX_PASSAGE,
                    reason, "Expected a bounded nonempty UTF-8 quote and extent")
    data = content.read_extent(store.db, page["page_sha256"], item["start"], item["length"])
    content.require(data == item["quote"].encode("utf-8"), "PASSAGE_MISMATCH",
                    "Quote does not match the page bytes at the exact extent")
    return item, extraction, page


def record_span(store, raw):
    item, extraction, page = check_span(store, raw)
    key = content.save_small(store.db, raw, content.MAX_REQUEST)
    store.db.execute("INSERT OR IGNORE INTO lit_pdf_spans VALUES(?,?,?)",
                     (key, item["extraction"], item["page_index"]))
    return {"status": "EXACT_BYTES_ONLY", **store.header(), "span": key, "identifier": extraction["identifier"],
            "physical_page": page, "scientific_disposition": "PENDING_HUMAN_REVIEW"}


def get_span(store, key):
    content.require(store.run()["version"] == VERSION and is_digest(key),
                    "UNKNOWN_PDF_SPAN", "Expected an exact recorded PDF passage")
    row = store.db.execute("SELECT * FROM lit_pdf_spans WHERE id=?", (key,)).fetchone()
    content.require(row is not None, "UNKNOWN_PDF_SPAN", "Unknown PDF passage")
    raw = content.read_small(store.db, key, content.MAX_REQUEST)
    item, extraction, page = check_span(store, raw)
    content.require(digest(raw) == key and item["extraction"] == row["extraction"] and item["page_index"] == row["idx"],
                    "SEMANTIC_MISMATCH", "Stored passage binding differs from its exact extent")
    return item, extraction, page


def verify(store):
    if store.run()["version"] != VERSION:
        return
    content.require(store.db.execute("SELECT count(*) FROM lit_pdf_pages").fetchone()[0] <= MAX_CORPUS_PAGES,
                    "RESOURCE_LIMIT", "PDF corpus page limit exceeded")
    for row in store.db.execute("SELECT id FROM lit_pdf_extractions"):
        inspect_extraction(store, row["id"])
    for row in store.db.execute("SELECT id FROM lit_pdf_spans"):
        get_span(store, row["id"])
