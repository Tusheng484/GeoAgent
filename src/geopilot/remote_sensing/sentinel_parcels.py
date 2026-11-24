"""Read-only review and approved local NDVI analysis for explicit B04/B08 and SCL assets.

This narrow core accepts prepared local GeoTIFFs and one-layer polygon GeoPackages.
It does not discover scenes, parse SAFE/JP2, or use a model or network service.
"""

from dataclasses import dataclass
from hashlib import sha256
import hmac
import json
import math
import os
from pathlib import Path
import re
from shutil import copyfile
import subprocess
import sys
from tempfile import TemporaryDirectory

from geopilot.agent.project_source import SourceError, _safe_path, _snapshot
from ._runtime import RasterProcessingError, qgis_python


_ASSET_KINDS = {"a_reflectance": True, "a_scl": True, "b_reflectance": True, "b_scl": True,
                "study_area": False, "parcels": False}


@dataclass(frozen=True)
class SentinelScene:
    reflectance: Path
    scl: Path
    red_band: int
    nir_band: int


@dataclass(frozen=True)
class SentinelParcelResult:
    delta: Path
    statistics: Path
    statistics_sha256: str | None = None


def _local(value, label):
    if not isinstance(value, Path):
        raise RasterProcessingError(f"{label} must be a local pathlib.Path")
    try:
        return _safe_path(value.absolute())
    except (OSError, SourceError, ValueError) as exc:
        raise RasterProcessingError(f"{label}: {exc}") from exc


def _finite(value):
    return type(value) in (int, float) and (type(value) is int or math.isfinite(value))


def _request(a, b, study_area, parcels, parcel_id_field, threshold, cutoff, timeout_seconds):
    if not isinstance(a, SentinelScene) or not isinstance(b, SentinelScene):
        raise RasterProcessingError("Specify two explicit SentinelScene records")
    for scene in (a, b):
        red, nir = scene.red_band, scene.nir_band
        if (type(red) is not int or type(nir) is not int or min(red, nir) < 1
                or max(red, nir) > 65535 or red == nir):
            raise RasterProcessingError("Specify two distinct positive 1-based B04/B08 band indices")
    if (not isinstance(parcel_id_field, str) or not parcel_id_field.strip()
            or len(parcel_id_field) > 128 or any(ord(c) < 32 for c in parcel_id_field)):
        raise RasterProcessingError("Specify a parcel ID field")
    if not _finite(threshold) or not 0 < threshold <= 2:
        raise RasterProcessingError("Change threshold must be finite and in (0, 2]")
    if not _finite(cutoff) or not 0 <= cutoff <= 1:
        raise RasterProcessingError("Coverage cutoff must be finite and in [0, 1]")
    if not _finite(timeout_seconds) or not 0 < timeout_seconds <= 86400:
        raise RasterProcessingError("Timeout must be finite and in (0, 86400]")
    paths = {role: _local(path, role) for role, path in zip(
        _ASSET_KINDS, (a.reflectance, a.scl, b.reflectance, b.scl, study_area, parcels), strict=True,
    )}
    if len(set(paths.values())) != len(paths):
        raise RasterProcessingError("Bind each spectral stack, SCL and polygon input to a distinct file")
    for role, path in paths.items():
        if path.suffix.lower() not in ({".tif", ".tiff"} if _ASSET_KINDS[role] else {".gpkg"}):
            raise RasterProcessingError(f"{role} must be a standalone local {'GeoTIFF' if _ASSET_KINDS[role] else 'GeoPackage'}")
    config = {"bands": {"a": [a.red_band, a.nir_band], "b": [b.red_band, b.nir_band]},
              "parcel_id_field": parcel_id_field,
              "threshold": float(threshold), "low_coverage_below": float(cutoff)}
    return paths, config


def _source_stamp(path, role):
    try:
        return _snapshot(path, raster=_ASSET_KINDS[role])
    except (OSError, SourceError, ValueError) as exc:
        raise RasterProcessingError(f"{role}: {exc}") from exc


def _hash(path):
    with path.open("rb") as handle:
        return _stream_hash(handle)


def _stream_hash(handle):
    digest = sha256()
    while part := handle.read(1024 * 1024):
        digest.update(part)
    return digest.hexdigest()


def _fingerprints(paths):
    evidence = {}
    for role, path in paths.items():
        before = _source_stamp(path, role)
        try:
            fingerprint = _hash(path)
        except OSError as exc:
            raise RasterProcessingError(f"Cannot read {role} for fingerprinting") from exc
        if before != _source_stamp(path, role):
            raise RasterProcessingError(f"{role} changed while fingerprinting; review the inputs again")
        evidence[role] = fingerprint
    return evidence


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _token(config, fingerprints):
    return sha256(_canonical({"schema": 1, "config": config, "sources": fingerprints}).encode("utf-8")).hexdigest()


def _dispatch(mode, paths, config, qgis_root, timeout_seconds, output=None):
    env = dict(os.environ)
    root = str(Path(__file__).resolve().parents[2])
    dll = ""
    if qgis_root is not None:
        executable, bin_dir, env = qgis_python(_local(qgis_root, "QGIS installation"))
        dll = str(bin_dir)
    else:
        executable = sys.executable
    env.update(PYTHONPATH=root, PYTHONNOUSERSITE="1", PYTHONIOENCODING="utf-8",
               PROJ_NETWORK="OFF", GDAL_PAM_ENABLED="NO", GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR")
    env.pop("PYTHONHOME", None)
    for name in tuple(env):
        if name.startswith("GEOPILOT_MODEL_"):
            env.pop(name)
    request = {"mode": mode, "sources": {role: str(path) for role, path in paths.items()}, "config": config}
    if output is not None:
        request["output"] = str(output)
    try:
        reply = subprocess.run(
            [str(executable), "-B", "-m", "geopilot.remote_sensing._sentinel_worker", dll],
            env=env, input=_canonical(request), capture_output=True, encoding="utf-8", errors="replace",
            timeout=timeout_seconds, shell=False, check=False, cwd=root,
        )
    except subprocess.TimeoutExpired as exc:
        raise RasterProcessingError(f"Sentinel parcel {mode} timed out after {timeout_seconds:g} seconds") from exc
    except OSError as exc:
        raise RasterProcessingError("Unable to start the local GDAL Python runtime") from exc
    if reply.returncode:
        raise RasterProcessingError(reply.stderr.strip()[-1500:] or f"GDAL Python exited {reply.returncode}")
    try:
        result = json.loads(reply.stdout)
    except json.JSONDecodeError as exc:
        raise RasterProcessingError("Sentinel parcel worker did not return a valid response") from exc
    if result.get("success") is not True:
        raise RasterProcessingError(str(result.get("error", "Sentinel parcel worker failed")))
    return result["review"]


def inspect_sentinel_parcels(scene_a: SentinelScene, scene_b: SentinelScene, study_area: Path, parcels: Path, *,
                             parcel_id_field: str, threshold: float = 0.25, low_coverage_below: float = 0.70,
                             qgis_root: Path | None = None, timeout_seconds: float = 120) -> dict:
    """Return reviewed metadata and a token; hashes inputs but does not decode pixel values or write files."""
    paths, config = _request(scene_a, scene_b, study_area, parcels, parcel_id_field, threshold,
                             low_coverage_below, timeout_seconds)
    stamps = {role: _source_stamp(path, role) for role, path in paths.items()}
    fingerprints = _fingerprints(paths)
    metadata = _dispatch("inspect", paths, config, qgis_root, timeout_seconds)
    if any(stamps[role] != _source_stamp(path, role) for role, path in paths.items()):
        raise RasterProcessingError("An input changed during review; review the inputs again")
    return {**metadata, "source_sha256": fingerprints, "review_token": _token(config, fingerprints)}


class SentinelReuseUnavailable(RasterProcessingError):
    """The new approval is valid, but the retained server-owned baseline cannot be safely reused."""


def _approved_inputs(paths, config, output_dir, review_token):
    if not isinstance(review_token, str) or not re.fullmatch(r"[0-9a-f]{64}", review_token):
        raise RasterProcessingError("A valid Sentinel parcel review token is required")
    output_dir = _local(output_dir, "output directory")
    if output_dir.exists() or not output_dir.parent.is_dir():
        raise RasterProcessingError("Use a new output directory inside an existing local parent")
    fingerprints = _fingerprints(paths)
    if not hmac.compare_digest(review_token, _token(config, fingerprints)):
        raise RasterProcessingError("Inputs or options changed after review; inspect again")
    return output_dir, fingerprints


def _publish(result_dir, output_dir):
    if output_dir.exists() or output_dir.is_symlink():
        raise RasterProcessingError("The output directory appeared during execution; nothing was replaced")
    statistics_hash = _hash(result_dir / "parcel_statistics.json")
    try:
        result_dir.rename(output_dir)
    except OSError as exc:
        raise RasterProcessingError("Could not publish Sentinel parcel outputs to the requested new directory") from exc
    return SentinelParcelResult(output_dir / "ndvi_delta.tif", output_dir / "parcel_statistics.json", statistics_hash)


def run_sentinel_parcels(scene_a: SentinelScene, scene_b: SentinelScene, study_area: Path, parcels: Path,
                         output_dir: Path, *, review_token: str, parcel_id_field: str, threshold: float = 0.25,
                         low_coverage_below: float = 0.70, qgis_root: Path | None = None,
                         timeout_seconds: float = 120) -> SentinelParcelResult:
    """Verify the approved inputs, then publish a delta TIFF and independently auditable statistics JSON."""
    paths, config = _request(scene_a, scene_b, study_area, parcels, parcel_id_field, threshold,
                             low_coverage_below, timeout_seconds)
    output_dir, fingerprints = _approved_inputs(paths, config, output_dir, review_token)
    with TemporaryDirectory(prefix=".sentinel-", dir=output_dir.parent) as temporary:
        staging = Path(temporary)
        result_dir = staging / "result"
        result_dir.mkdir()
        snapshots = {}
        for role, source in paths.items():
            target = staging / (role + source.suffix.lower())
            try:
                before = _source_stamp(source, role)
                copyfile(source, target)
                consistent = _hash(target) == fingerprints[role] and before == _source_stamp(source, role)
            except OSError as exc:
                raise RasterProcessingError(f"Cannot snapshot {role}") from exc
            if not consistent:
                raise RasterProcessingError(f"{role} changed during snapshot; inspect again")
            snapshots[role] = target
        metadata = _dispatch("run", snapshots, config, qgis_root, timeout_seconds, result_dir)
        if _fingerprints(paths) != fingerprints:
            raise RasterProcessingError("An input changed during processing; inspect again")
        delta, report = result_dir / "ndvi_delta.tif", result_dir / "parcel_statistics.json"
        if not delta.is_file() or not report.is_file():
            raise RasterProcessingError("Expected both delta and parcel statistics outputs")
        parsed = json.loads(report.read_text(encoding="utf-8"))
        parsed["review"] = metadata
        parsed["source_sha256"] = fingerprints
        parsed["review_token"] = review_token
        parsed["delta_sha256"] = _hash(delta)
        report.write_text(json.dumps(parsed, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        return _publish(result_dir, output_dir)


def _reuse_baseline(baseline, trusted_hash, config, fingerprints):
    if not isinstance(baseline, SentinelParcelResult) or not isinstance(trusted_hash, str) or not re.fullmatch(
        r"[0-9a-f]{64}", trusted_hash,
    ):
        raise SentinelReuseUnavailable("A retained result and its recorded statistics SHA-256 are required")
    try:
        previous_report = _local(baseline.statistics, "baseline report")
        previous_delta = _local(baseline.delta, "baseline delta")
        if previous_report.parent != previous_delta.parent or (
            previous_report.name, previous_delta.name,
        ) != ("parcel_statistics.json", "ndvi_delta.tif"):
            raise SentinelReuseUnavailable("Baseline artifacts must belong to the same Sentinel parcel result")
        with previous_report.open("rb") as handle:
            raw = handle.read(64 * 1024 * 1024 + 1)
        if len(raw) > 64 * 1024 * 1024 or not hmac.compare_digest(sha256(raw).hexdigest(), trusted_hash):
            raise SentinelReuseUnavailable("Retained Sentinel parcel statistics changed")
        report = json.loads(raw)
        previous = report["review"]
        prior_cutoff = previous["low_coverage_below"]
        prior_token = report["review_token"]
        delta_hash = report["delta_sha256"]
        if (report["schema_version"] != 1 or report["source_sha256"] != fingerprints
                or not _finite(prior_cutoff) or not 0 <= prior_cutoff <= 1
                or not isinstance(delta_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", delta_hash)):
            raise SentinelReuseUnavailable("Retained result does not match the approved source fingerprints")
        if prior_cutoff == config["low_coverage_below"] or prior_token != _token(
            {**config, "low_coverage_below": prior_cutoff}, fingerprints,
        ):
            raise SentinelReuseUnavailable("Only a change to the parcel coverage cutoff can reuse the prior delta")
        for row in report["parcels"].values():
            total, joint, reported_coverage = row["total"], row["joint_valid"], row["coverage"]
            if type(total) is not int or type(joint) is not int or not 0 <= joint <= total:
                raise SentinelReuseUnavailable("Retained parcel coverage evidence is invalid")
            coverage = joint / total if total else None
            if reported_coverage != coverage:
                raise SentinelReuseUnavailable("Retained parcel coverage does not match its counts")
            row["low_coverage"] = coverage < config["low_coverage_below"] if coverage is not None else None
        report["reuse"] = {"kind": "coverage_cutoff_only", "previous_review_token": prior_token,
                           "previous_statistics_sha256": trusted_hash, "previous_low_coverage_below": prior_cutoff}
        previous["low_coverage_below"] = config["low_coverage_below"]
        return previous_delta, report
    except SentinelReuseUnavailable:
        raise
    except (RasterProcessingError, AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
        raise SentinelReuseUnavailable("Could not validate retained Sentinel parcel results") from exc


def reuse_sentinel_cutoff(scene_a: SentinelScene, scene_b: SentinelScene, study_area: Path, parcels: Path,
                          output_dir: Path, *, baseline: SentinelParcelResult, baseline_statistics_sha256: str,
                          review_token: str, parcel_id_field: str, threshold: float = 0.25,
                          low_coverage_below: float = 0.70) -> SentinelParcelResult:
    """Publish a fresh approved cutoff-only result using a hash-pinned, server-owned prior run.

    The caller must have captured the trusted statistics SHA-256 when the prior
    run completed. Do not obtain the trust hash from a request or the artifact
    currently on disk. This path never launches the raster worker.
    """
    paths, config = _request(scene_a, scene_b, study_area, parcels, parcel_id_field, threshold,
                             low_coverage_below, 120)
    stamps = {role: _source_stamp(path, role) for role, path in paths.items()}
    output_dir, fingerprints = _approved_inputs(paths, config, output_dir, review_token)
    previous_delta, report = _reuse_baseline(baseline, baseline_statistics_sha256, config, fingerprints)
    report["review_token"] = review_token
    with TemporaryDirectory(prefix=".sentinel-cutoff-", dir=output_dir.parent) as temporary:
        result_dir = Path(temporary) / "result"
        result_dir.mkdir()
        delta = result_dir / "ndvi_delta.tif"
        try:
            copyfile(previous_delta, delta)
            matching_delta = hmac.compare_digest(_hash(delta), report["delta_sha256"])
        except OSError as exc:
            raise SentinelReuseUnavailable("Could not copy the retained Sentinel NDVI delta") from exc
        if not matching_delta:
            raise SentinelReuseUnavailable("Retained Sentinel NDVI delta changed")
        if any(stamp != _source_stamp(paths[role], role) for role, stamp in stamps.items()):
            raise RasterProcessingError("An input changed during cutoff revision; inspect again")
        (result_dir / "parcel_statistics.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8",
        )
        return _publish(result_dir, output_dir)
