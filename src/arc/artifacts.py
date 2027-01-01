from dataclasses import dataclass
import os
from pathlib import Path
import tempfile

from .common import ArcError, digest, is_digest, read_limited, safe_entry


@dataclass(frozen=True)
class Artifact:
    sha256: str
    size: int

    @property
    def path(self):
        return f"blobs/{self.sha256}"


def load(root, sha256, size, relative):
    if not is_digest(sha256) or relative != f"blobs/{sha256}":
        raise ArcError("INVALID_ARTIFACT_PATH", f"Noncanonical blob reference: {relative}")
    directory = root / "blobs"
    path = directory / sha256
    try:
        safe_entry(directory, "directory")
        safe_entry(path, "file")
        if path.stat().st_size != size:
            raise ArcError("ARTIFACT_HASH_MISMATCH", f"Blob size does not match: {sha256}")
        data = read_limited(path, "ARTIFACT_HASH_MISMATCH")
    except FileNotFoundError as error:
        raise ArcError("ARTIFACT_MISSING", f"Referenced blob is absent: {sha256}") from error
    if len(data) != size or digest(data) != sha256:
        raise ArcError("ARTIFACT_HASH_MISMATCH", f"Blob bytes do not match: {sha256}")
    return data


def publish(root, data):
    artifact = Artifact(digest(data), len(data))
    directory = root / "blobs"
    directory.mkdir(exist_ok=True)
    safe_entry(directory, "directory")
    target = directory / artifact.sha256
    if safe_entry(target, "file", missing=True):
        load(root, artifact.sha256, artifact.size, artifact.path)
        return artifact

    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".staged-", delete=False) as file:
            temporary = Path(file.name)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        # Publish complete bytes without replacing an existing object, even across processes.
        try:
            os.link(temporary, target)
        except FileExistsError:
            pass
        load(root, artifact.sha256, artifact.size, artifact.path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return artifact

