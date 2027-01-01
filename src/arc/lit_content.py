"""Bounded literature bytes and explicit selected-file access."""
import codecs
from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import re
import stat

from .common import ArcError, is_digest, safe_entry


CHUNK = 64 * 1024
MAX_DOCUMENT = 32 * 1024 * 1024
MAX_RESPONSE = 512 * 1024
MAX_REQUEST = 16 * 1024
MAX_PASSAGE = 4 * 1024
MAX_CORPUS = 128 * 1024 * 1024
MAX_DATABASE = 160 * 1024 * 1024
MAX_BLOBS = 512
MAX_ROWS = 4096
DOS_NAME = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", re.IGNORECASE)


def require(condition, reason, message):
    if not condition:
        raise ArcError(reason, message)


def portable_segments(relative):
    require(isinstance(relative, str), "UNSAFE_INPUT_PATH", "Expected an operator-selected relative file")
    segments = relative.split("/")
    require(len(relative) <= 1024 and all(
        part not in ("", ".", "..") and not part.endswith((".", " "))
        and not DOS_NAME.fullmatch(part) and not re.search(r'[\\:*?"<>|\x00-\x1f]', part) for part in segments
    ), "UNSAFE_INPUT_PATH", "Select a relative portable file beneath the import root")
    return segments


@contextmanager
def selected_file(root, relative):
    """Open one operator-selected file, never a reference embedded in a source."""
    root = Path(root).absolute()
    segments = portable_segments(relative)
    require(".." not in root.parts, "UNSAFE_INPUT_PATH", "Import root contains parent traversal")
    path = root.joinpath(*segments)
    try:
        for parent in reversed(path.parents):
            safe_entry(parent, "directory")
        safe_entry(path, "file")
        metadata = path.stat(follow_symlinks=False)
        handle = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    except (ArcError, OSError) as error:
        raise ArcError("UNSAFE_INPUT_PATH", "Import file is missing, redirected, or outside the selected scope") from error
    with os.fdopen(handle, "rb") as file:
        opened = os.fstat(file.fileno())
        require(stat.S_ISREG(opened.st_mode) and (opened.st_dev, opened.st_ino) == (metadata.st_dev, metadata.st_ino),
                "UNSAFE_INPUT_PATH", "Selected file identity changed on open")
        yield file, opened.st_size


def selected_small(root, relative, limit):
    with selected_file(root, relative) as (file, size):
        require(size <= limit, "RESOURCE_LIMIT", "Selected input exceeds its byte limit")
        data = file.read(limit + 1)
        require(len(data) <= limit, "RESOURCE_LIMIT", "Selected input exceeds its byte limit")
        require(len(data) == size, "INPUT_CHANGED", "Selected input size changed while reading")
        return data


def stream(file, limit, consume=None, *, text=False, pdf=False):
    """Hash a bounded stream and optionally copy each chunk verbatim."""
    digest, size = sha256(), 0
    decoder = codecs.getincrementaldecoder("utf-8")() if text else None
    while block := file.read(min(CHUNK, limit - size + 1)):
        if pdf and size == 0:
            require(block.startswith(b"%PDF-"), "INVALID_DOCUMENT", "PDF header is missing")
        size += len(block)
        require(size <= limit, "RESOURCE_LIMIT", "Byte budget exceeded")
        if decoder is not None:
            try:
                plain = decoder.decode(block)
            except UnicodeDecodeError as error:
                raise ArcError("INVALID_DOCUMENT", "Text document needs valid UTF-8 bytes") from error
            require(not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", plain),
                    "INVALID_DOCUMENT", "Plain text contains an unsupported control character")
        digest.update(block)
        if consume is not None:
            consume(block)
    if decoder is not None:
        try:
            decoder.decode(b"", final=True)
        except UnicodeDecodeError as error:
            raise ArcError("INVALID_DOCUMENT", "Text document ends inside a UTF-8 code point") from error
    return digest.hexdigest(), size


def blob_stats(db):
    row = db.execute("SELECT COUNT(*) AS blobs, COALESCE(SUM(size),0) AS bytes FROM lit_blobs").fetchone()
    return dict(row)


def blob_row(db, digest):
    require(is_digest(digest), "INVALID_REFERENCE", "Expected a SHA-256 reference")
    row = db.execute("SELECT id, size, sha256 FROM lit_blobs WHERE sha256=?", (digest,)).fetchone()
    require(row is not None, "ARTIFACT_MISSING", "Literature artifact is absent")
    return row


def verify_blob(db, row):
    with db.blobopen("lit_blobs", "content", row["id"], readonly=True) as blob:
        require(len(blob) == row["size"] <= MAX_DOCUMENT, "ARTIFACT_HASH_MISMATCH", "Literature artifact size differs")
        require(stream(blob, row["size"]) == (row["sha256"], row["size"]),
                "ARTIFACT_HASH_MISMATCH", "Literature artifact digest differs")


def save_stream(db, file, size, *, limit, media=None):
    require(0 <= size <= limit, "RESOURCE_LIMIT", "Selected file exceeds the byte limit")
    checksum, measured = stream(file, limit, text=media == "text/plain", pdf=media == "application/pdf")
    require(measured == size, "INPUT_CHANGED", "Selected file size changed while reading")
    row = db.execute("SELECT id, size, sha256 FROM lit_blobs WHERE sha256=?", (checksum,)).fetchone()
    if row:
        verify_blob(db, row)
        return checksum
    stats = blob_stats(db)
    require(stats["blobs"] < MAX_BLOBS and stats["bytes"] + size <= MAX_CORPUS,
            "RESOURCE_LIMIT", "Literature corpus quota exceeded")
    row = db.execute("INSERT INTO lit_blobs(sha256,size,content) VALUES (?,?,zeroblob(?))",
                     (checksum, size, size))
    file.seek(0)
    with db.blobopen("lit_blobs", "content", row.lastrowid) as blob:
        require(stream(file, size, blob.write) == (checksum, size),
                "INPUT_CHANGED", "Selected bytes changed between validation and commit")
    return checksum


def save_small(db, data, limit):
    return save_stream(db, BytesIO(data), len(data), limit=limit)


def read_extent(db, checksum, start, length, *, limit=MAX_PASSAGE):
    row = blob_row(db, checksum)
    require(type(start) is int and type(length) is int and 0 <= start <= row["size"]
            and 0 <= length <= limit and start + length <= row["size"],
            "LOCATOR_OUT_OF_RANGE", "Requested extent is outside the permitted byte range")
    with db.blobopen("lit_blobs", "content", row["id"], readonly=True) as blob:
        blob.seek(start)
        return blob.read(length)


def read_small(db, checksum, limit):
    return read_extent(db, checksum, 0, blob_row(db, checksum)["size"], limit=limit)
