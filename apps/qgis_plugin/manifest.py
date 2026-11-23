"""Inspect local scheduler manifests without depending on runtime imports."""

from dataclasses import dataclass
from hashlib import sha256
import json
import math
from pathlib import Path
import re
from typing import Callable


class ArtifactError(ValueError):
    """A local result cannot safely be offered for map loading."""


_MAX_JSON = 2 * 1024 * 1024
_NODE = "validate_candidates"


@dataclass(frozen=True)
class Artifact:
    path: Path
    digest: str
    size: int


@dataclass(frozen=True)
class RunPreview:
    manifest: Path
    run_id: str
    run_status: str
    working_crs: str
    quality_status: str
    area_m2: float | None
    candidate: Artifact | None
    detail: str
    feature_count: int | None = None

    @property
    def can_load(self) -> bool:
        return self.run_status == "succeeded" and self.quality_status == "passed" and self.candidate is not None


@dataclass(frozen=True)
class RunComparison:
    area_delta_m2: float
    feature_delta: int | None


def compare_runs(baseline: RunPreview, comparison: RunPreview) -> RunComparison:
    """Compare B minus A using areas measured in the same working CRS."""
    if not baseline.can_load or not comparison.can_load:
        raise ArtifactError("Both runs must have validated candidates")
    if baseline.manifest == comparison.manifest or baseline.run_id == comparison.run_id:
        raise ArtifactError("Choose two different runs")
    if baseline.working_crs != comparison.working_crs:
        raise ArtifactError("Choose runs with the same working CRS")
    if baseline.area_m2 is None or comparison.area_m2 is None:
        raise ArtifactError("Both runs must have validated candidate areas")
    count_delta = (
        comparison.feature_count - baseline.feature_count
        if baseline.feature_count is not None and comparison.feature_count is not None else None
    )
    return RunComparison(comparison.area_m2 - baseline.area_m2, count_delta)


@dataclass(frozen=True)
class VerifiedCandidate:
    path: Path
    signature: tuple[int, int, int, int]
    working_crs: str

    def still_matches(self) -> bool:
        try:
            return self.signature == _signature(self.path)
        except (ArtifactError, OSError):
            return False


def _local_file(path: Path) -> Path:
    if not path.is_absolute() or path.drive.startswith("\\\\") or not path.is_file():
        raise ArtifactError("Select an existing local file")
    resolved = path.resolve(strict=True)
    if resolved != path or path.is_symlink():
        raise ArtifactError("Linked or noncanonical files are not accepted")
    return resolved


def _unique_pairs(items):
    result = {}
    for name, value in items:
        if name in result:
            raise ArtifactError("Run or quality report contains duplicate keys")
        result[name] = value
    return result


def _read_json(path: Path, expected: Artifact | None = None) -> dict:
    with path.open("rb") as stream:
        data = stream.read(_MAX_JSON + 1)
    if len(data) > _MAX_JSON:
        raise ArtifactError("Run or quality report exceeds 2 MiB")
    if expected is not None and (len(data) != expected.size or sha256(data).hexdigest() != expected.digest):
        raise ArtifactError("Quality report failed integrity verification")
    value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_pairs)
    if not isinstance(value, dict):
        raise ArtifactError("Run and quality reports must be JSON objects")
    return value


def _artifact(raw: object, root: Path, kind: str, filename: str) -> Artifact:
    if not isinstance(raw, dict) or raw.get("kind") != kind or not isinstance(raw.get("path"), str):
        raise ArtifactError(f"No {kind} artifact is recorded")
    path = Path(raw["path"])
    if not path.is_absolute():
        path = root / path
    # The scheduler writes these exact filenames into its own run directory.
    if path != root / filename:
        raise ArtifactError("Artifact must be the expected file next to this run manifest")
    _local_file(path)
    digest, size = raw.get("sha256"), raw.get("size")
    if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
        raise ArtifactError("Artifact SHA-256 is unavailable")
    if type(size) is not int or size <= 0:
        raise ArtifactError("Artifact size is unavailable")
    return Artifact(path, digest, size)


def _feature_count(data: dict, root: Path) -> int | None:
    """A missing or broken optional summary does not invalidate spatial QA."""
    try:
        summary_record = data["outputs"].get("area_summary")
        node_records = [
            item for item in data["nodes"] if isinstance(item, dict) and item.get("node_id") == "area_summary"
        ]
        if (
            len(node_records) != 1 or node_records[0].get("status") not in ("succeeded", "reused")
            or summary_record != node_records[0].get("artifact")
        ):
            return None
        summary = _artifact(summary_record, root, "json", "area_summary.json")
        content = _read_json(summary.path, summary)
        count = content.get("feature_count")
        if type(content.get("schema_version")) is int and content["schema_version"] == 1 and (
            content.get("unit") == "m²" and type(count) is int and count >= 0
        ):
            return count
    except (OSError, ValueError, RecursionError):
        pass
    return None


def inspect_run(path: Path) -> RunPreview:
    """Show run metadata; missing or unverified QA cannot enable load."""
    path = _local_file(path.absolute())
    data = _read_json(path)
    run_id, status, crs = data.get("run_id"), data.get("status"), data.get("working_crs")
    if (
        type(data.get("schema_version")) is not int or data["schema_version"] != 1
        or not isinstance(run_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", run_id)
        or status not in ("running", "succeeded", "failed", "cancelled")
        or not isinstance(crs, str) or not re.fullmatch(r"EPSG:[1-9][0-9]{0,8}", crs)
    ):
        raise ArtifactError("This file is not a supported GeoPilot run manifest")
    quality_status, area, candidate, detail = "unavailable", None, None, ""
    try:
        if not isinstance(data.get("nodes"), list):
            raise ArtifactError("Run has no recorded nodes")
        matching = [item for item in data["nodes"] if isinstance(item, dict) and item.get("node_id") == _NODE]
        if len(matching) != 1:
            raise ArtifactError("Run has no unique candidate validation node")
        validation = matching[0]
        report_artifact = _artifact(
            validation.get("validation_report"), path.parent, "validation_report", f"{_NODE}.validation.json",
        )
        report = _read_json(report_artifact.path, report_artifact)
        if report.get("passed") is False:
            quality_status = "failed"
            failures = report.get("checks")
            if isinstance(failures, list):
                detail = ", ".join(
                    check["code"][:80] for check in failures if isinstance(check, dict)
                    and check.get("passed") is False and isinstance(check.get("code"), str)
                )[:500]
        else:
            checks, reported_area = report.get("checks"), report.get("candidate_area_m2")
            if (
                report.get("passed") is not True
                or f'EPSG:{report.get("working_epsg")}' != crs
                or not isinstance(checks, list) or not checks
                or any(not isinstance(check, dict) or check.get("passed") is not True for check in checks)
                or type(reported_area) not in (int, float)
                or not math.isfinite(reported_area) or reported_area < 0
            ):
                raise ArtifactError("Quality report does not establish a validated candidate")
            quality_status, area = "passed", float(reported_area)
        if status == "succeeded" and quality_status == "passed":
            outputs = data.get("outputs")
            if not isinstance(outputs, dict) or outputs.get(_NODE) != validation.get("artifact"):
                raise ArtifactError("Output does not match the validation node artifact")
            if validation.get("status") != "succeeded":
                raise ArtifactError("Candidate validation node did not succeed")
            candidate = _artifact(outputs.get(_NODE), path.parent, "polygon", f"{_NODE}.gpkg")
    except (ArtifactError, OSError, ValueError, OverflowError, RecursionError) as exc:
        detail = str(exc)[:500]
    feature_count = _feature_count(data, path.parent) if candidate is not None else None
    return RunPreview(path, run_id, status, crs, quality_status, area, candidate, detail, feature_count)


def _signature(path: Path) -> tuple[int, int, int, int]:
    for sidecar in ("-wal", "-journal", "-shm"):
        if path.with_name(path.name + sidecar).exists():
            raise ArtifactError("GeoPackage has an untracked SQLite sidecar")
    info = _local_file(path).stat()
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino


def verify_candidate(
    preview: RunPreview, cancelled: Callable[[], bool] = lambda: False,
) -> VerifiedCandidate:
    """Recheck the selected manifest and hash the candidate; no QGIS calls."""
    current = inspect_run(preview.manifest)
    if current != preview or not current.can_load or current.candidate is None:
        raise ArtifactError("Selected run changed or is not eligible for loading")
    candidate = current.candidate
    before = _signature(candidate.path)
    if before[0] != candidate.size:
        raise ArtifactError("Candidate artifact failed integrity verification")
    digest = sha256()
    with candidate.path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            if cancelled():
                raise ArtifactError("Candidate verification cancelled")
            digest.update(chunk)
    if _signature(candidate.path) != before or digest.hexdigest() != candidate.digest:
        raise ArtifactError("Candidate artifact failed integrity verification")
    return VerifiedCandidate(candidate.path, before, preview.working_crs)

