"""Content-addressed reuse of completed node outputs.

Only standalone, closed artifacts should be stored. The caller snapshots live
data and includes all relevant input parts in the fingerprints.
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import BinaryIO


_CHUNK_SIZE = 1024 * 1024
_DIGEST = re.compile(r"[0-9a-f]{64}")
_FORMAT_VERSION = 1


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _blob_path(entry: Path, digest: str) -> Path:
    # Keep Windows workspaces below the legacy path limit when possible;
    # the full digest, rather than this filename prefix, verifies contents.
    return entry / f"{digest[:24]}.blob"


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _copy_and_hash(source: BinaryIO, destination: BinaryIO | None = None) -> tuple[str, int]:
    digest = sha256()
    size = 0
    while chunk := source.read(_CHUNK_SIZE):
        if destination is not None:
            destination.write(chunk)
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size


def sha256_file(path: Path) -> str:
    """Hash the actual bytes rather than filesystem timestamps or filenames."""
    with path.open("rb") as source:
        return _copy_and_hash(source)[0]


def fingerprint_files(parts: Mapping[str, Path]) -> str:
    """Fingerprint a snapshot's named components, including all sidecar files."""
    if not parts or any(not isinstance(name, str) or not name for name in parts):
        raise ValueError("Fingerprint requires one or more named file parts")
    return sha256(_json({name: sha256_file(path) for name, path in parts.items()}).encode("utf-8")).hexdigest()


def node_cache_key(
    operation: str,
    *,
    algorithm_version: str,
    registry_version: str,
    parameters: Mapping[str, object],
    inputs: Mapping[str, str],
    work_crs: str,
    environment: Mapping[str, str],
) -> str:
    """Key an operation by every declared factor that influences its result."""
    for label, value in (
        ("operation", operation), ("algorithm_version", algorithm_version),
        ("registry_version", registry_version), ("work_crs", work_crs),
    ):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{label} is required")
    if any(not isinstance(port, str) or not port or not _is_digest(digest) for port, digest in inputs.items()):
        raise ValueError("Inputs must map named ports to lowercase SHA-256 fingerprints")
    payload = {
        "format": _FORMAT_VERSION,
        "operation": operation,
        "algorithm_version": algorithm_version,
        "registry_version": registry_version,
        "parameters": dict(parameters),
        "inputs": dict(inputs),
        "work_crs": work_crs,
        "environment": dict(environment),
    }
    return sha256(_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CachedArtifact:
    path: Path
    sha256: str
    size: int
    kind: str
    run_id: str
    node_id: str


class NodeCache:
    def __init__(self, root: Path):
        self.root = root

    def _entry(self, key: str) -> Path:
        if not _is_digest(key):
            raise ValueError("Invalid node cache key; expected lowercase SHA-256")
        return self.root / key

    def store(
        self, key: str, source: Path, *, kind: str, run_id: str, node_id: str,
        expected_sha256: str | None = None,
    ) -> CachedArtifact:
        """Copy a finished output and publish its index only after the bytes land."""
        if any(not isinstance(value, str) or not value.strip() for value in (kind, run_id, node_id)):
            raise ValueError("Cache entries require artifact kind, origin run and origin node")
        entry = self._entry(key)
        entry.mkdir(parents=True, exist_ok=True)
        temp: Path | None = None
        try:
            with source.open("rb") as stream, NamedTemporaryFile(dir=entry, delete=False) as destination:
                temp = Path(destination.name)
                digest, size = _copy_and_hash(stream, destination)
                destination.flush()
                os.fsync(destination.fileno())
            if expected_sha256 is not None and expected_sha256 != digest:
                raise ValueError(f"Artifact checksum changed before caching: {source}")
            blob = _blob_path(entry, digest)
            os.replace(temp, blob)
            temp = None
            metadata = {
                "format": _FORMAT_VERSION, "key": key, "sha256": digest, "size": size,
                "kind": kind, "run_id": run_id, "node_id": node_id,
            }
            with NamedTemporaryFile(dir=entry, delete=False) as index:
                temp = Path(index.name)
                index.write(_json(metadata).encode("utf-8"))
                index.flush()
                os.fsync(index.fileno())
            os.replace(temp, entry / "entry.json")
            temp = None
            return CachedArtifact(blob, digest, size, kind, run_id, node_id)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def restore(self, key: str, destination: Path, *, expected_kind: str | None = None) -> CachedArtifact | None:
        """Restore independently writable bytes; missing or corrupt entries are misses."""
        entry = self._entry(key)
        try:
            data = json.loads((entry / "entry.json").read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("format") != _FORMAT_VERSION or data.get("key") != key:
                return None
            digest, size = data.get("sha256"), data.get("size")
            kind, run_id, node_id = (data.get(field) for field in ("kind", "run_id", "node_id"))
            if not _is_digest(digest) or type(size) is not int or size < 0:
                return None
            if any(not isinstance(value, str) or not value.strip() for value in (kind, run_id, node_id)):
                return None
            if expected_kind is not None and expected_kind != kind:
                return None
            artifact = CachedArtifact(_blob_path(entry, digest), digest, size, kind, run_id, node_id)
            source = artifact.path.open("rb")
        except (OSError, ValueError, RecursionError):
            return None

        created = False
        verified = False
        try:
            with source:
                destination.parent.mkdir(parents=True, exist_ok=True)
                with destination.open("xb") as output:
                    created = True
                    checksum = sha256()
                    copied = 0
                    while True:
                        try:
                            chunk = source.read(_CHUNK_SIZE)
                        except OSError:
                            return None
                        if not chunk:
                            break
                        copied += len(chunk)
                        if copied > artifact.size:
                            return None
                        checksum.update(chunk)
                        output.write(chunk)
                    if (checksum.hexdigest(), copied) != (artifact.sha256, artifact.size):
                        return None
                verified = True
            return replace(artifact, path=destination)
        finally:
            if created and not verified:
                destination.unlink(missing_ok=True)
