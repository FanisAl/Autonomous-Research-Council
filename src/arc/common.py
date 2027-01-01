from hashlib import sha256
import json
from pathlib import Path
import re
import stat


MAX_BYTES = 64 * 1024
DIGEST_PATTERN = re.compile(r"[0-9a-f]{64}")
ACTOR = "local-fixture-operator"
AUTHORITY = "FIXTURE_POLICY"


class ArcError(Exception):
    def __init__(self, reason, message, *, exit_code=1, **details):
        super().__init__(message)
        self.reason = reason
        self.exit_code = exit_code
        self.details = details


def digest(data):
    return sha256(data).hexdigest()


def encode(record):
    return (json.dumps(record, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode()


def decode(data, reason):
    def object_pairs(pairs):
        record = {}
        for key, value in pairs:
            if key in record:
                raise ValueError(f"Duplicate key {key}")
            record[key] = value
        return record

    def reject_constant(value):
        raise ValueError(f"Nonfinite JSON value {value}")

    try:
        record = json.loads(data.decode("utf-8"), object_pairs_hook=object_pairs, parse_constant=reject_constant)
        if not isinstance(record, dict):
            raise ValueError("Expected a JSON object")
        return record
    except (ValueError, RecursionError) as error:
        raise ArcError(reason, f"Invalid JSON object: {error}") from error


def is_digest(value):
    return isinstance(value, str) and DIGEST_PATTERN.fullmatch(value) is not None


def safe_entry(path, kind, *, missing=False):
    """Refuse redirections and wrong file types at an ARC-controlled entry."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing:
            return False
        raise
    redirected = stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )
    correct_kind = stat.S_ISREG(info.st_mode) if kind == "file" else stat.S_ISDIR(info.st_mode)
    if redirected or not correct_kind:
        raise ArcError("INVALID_ARTIFACT_PATH", f"Unsafe {kind} entry: {path}")
    return True


def read_limited(path: Path, reason, *, limit=MAX_BYTES):
    with path.open("rb") as file:
        data = file.read(limit + 1)
    if len(data) > limit:
        raise ArcError(reason, f"File exceeds the {limit}-byte limit: {path.name}")
    return data

