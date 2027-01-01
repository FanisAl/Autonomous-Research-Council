"""Read one staged PDF without rendering, external references or active actions."""
import codecs
import hashlib
import json
import logging
import os
from pathlib import Path
import sys
import time
import warnings


PDF_VERSION = "6.12.0"
MAX_PAGES = 250
MAX_PAGE_TEXT = 256 * 1024
MAX_OUTPUT = 8 * 1024 * 1024
MAX_CPU_SECONDS = 10
MAX_MEMORY = 384 * 1024 * 1024
WALL_SECONDS = 15
LAYOUT = {"extraction_mode": "layout", "layout_mode_space_vertically": True,
          "layout_mode_strip_rotated": True}


def restrict(event, arguments):
    if (event == "open" or event.startswith(("socket.", "subprocess.", "ctypes."))
            or event in ("os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.startfile")):
        raise PermissionError("The PDF worker may only use its inherited input and output streams")


def extract(reader, mode):
    # This parser never renders, follows links, runs scripts, or opens attachments.
    if reader.is_encrypted:
        raise ValueError("Encrypted PDF requires a separate authorized rendering workflow")
    catalog = reader.root_object
    if any(key in catalog for key in ("/OpenAction", "/AA", "/AcroForm", "/RichMedia", "/Collection")):
        raise ValueError("Active or interactive PDF is outside this extraction recipe")
    names = catalog.get("/Names")
    if names and any(key in names.get_object() for key in ("/JavaScript", "/EmbeddedFiles")):
        raise ValueError("Embedded files and scripts are outside this extraction recipe")
    count = len(reader.pages)
    if not 0 < count <= MAX_PAGES:
        raise ValueError("PDF page count is outside the pilot limits")
    labels = reader.page_labels if "/PageLabels" in catalog else [None] * count
    output = 0
    indices = range(1) if mode == "identity" else range(count)
    for index in indices:
        page = reader.pages[index]
        if "/AA" in page:
            raise ValueError("Page actions are outside this extraction recipe")
        text = page.extract_text(orientations=(0, 90, 180, 270)) if mode == "identity" else page.extract_text(**LAYOUT)
        raw = text.encode("utf-8")
        label = labels[index]
        if len(raw) > MAX_PAGE_TEXT or (label is not None and len(label.encode("utf-8")) > 256):
            raise ValueError("Extracted page text or label exceeds its limit")
        record = {"index": index, "pdf_label": label, "rotation_degrees": page.rotation,
                  "text": text, "text_sha256": hashlib.sha256(raw).hexdigest()}
        line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        output += len(line)
        if output > MAX_OUTPUT:
            raise ValueError("PDF extraction exceeds its output limit")
        sys.stdout.buffer.write(line)


def main():
    library, ready, mode = sys.argv[1:]
    if mode not in ("layout", "identity"):
        return 3
    # Windows releases the workers only after assigning the process to its resource-limited job.
    if os.name == "nt":
        expires = time.monotonic() + WALL_SECONDS
        while not Path(ready).is_file():
            if time.monotonic() >= expires:
                return 3
            time.sleep(0.01)
    else:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (MAX_MEMORY, MAX_MEMORY))
        resource.setrlimit(resource.RLIMIT_CPU, (MAX_CPU_SECONDS, MAX_CPU_SECONDS))
    sys.path.insert(0, library)
    from pypdf import PdfReader, __version__
    if __version__ != PDF_VERSION:
        return 3
    for encoding in ("charmap", "cp1252", "utf-16-be", "utf-16-le"):
        codecs.lookup(encoding)
    logging.disable(logging.CRITICAL)
    warnings.simplefilter("ignore")
    # The PDF bytes become visible to pypdf after the process guard and interpreter audit hook.
    sys.addaudithook(restrict)
    try:
        extract(PdfReader(sys.stdin.buffer, strict=True), mode)
    except Exception as error:
        print(type(error).__name__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
