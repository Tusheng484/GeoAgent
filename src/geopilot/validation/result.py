"""Read-only, metric vector checks for suitability outputs.

This module verifies the candidate footprint against vetted polygon masks.
It does not establish how the masks were produced, check source coverage,
or independently sample the DEM. All areas are planar square metres in
the declared working CRS; upstream processing must choose a suitable CRS.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import NamedTemporaryFile
from typing import Mapping, Protocol


@dataclass(frozen=True, slots=True)
class AreaTolerance:
    """Absolute aggregate violation budget per spatial check, in square metres."""

    square_metres: float
    source: str

    def __post_init__(self) -> None:
        if (
            isinstance(self.square_metres, bool)
            or not isinstance(self.square_metres, (int, float))
            or not math.isfinite(self.square_metres)
            or self.square_metres < 0
        ):
            raise ValueError("Area tolerance must be a finite nonnegative number of square metres")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("Area tolerance must record its source")


@dataclass(frozen=True, slots=True)
class VectorLayer:
    path: Path
    layer_name: str | None = None


@dataclass(frozen=True, slots=True)
class SuitabilityLayers:
    candidate: Path | VectorLayer
    aoi: Path | VectorLayer
    road_buffer: Path | VectorLayer
    built_land: Path | VectorLayer
    slope_mask: Path | VectorLayer | None = None
    river_buffer: Path | VectorLayer | None = None
    parent_candidate: Path | VectorLayer | None = None


@dataclass(frozen=True, slots=True)
class SpatialCheck:
    code: str
    passed: bool
    detail: str
    area_m2: float | None = None


@dataclass(frozen=True, slots=True)
class ValidationReport:
    working_epsg: int
    tolerance: AreaTolerance
    candidate_area_m2: float | None
    checks: tuple[SpatialCheck, ...]

    @property
    def passed(self) -> bool:
        return bool(self.checks) and all(check.passed for check in self.checks)

    @property
    def empty_result(self) -> bool | None:
        return None if self.candidate_area_m2 is None else self.candidate_area_m2 == 0

    def to_dict(self) -> dict:
        return {**asdict(self), "passed": self.passed, "empty_result": self.empty_result}


class SpatialValidationError(RuntimeError):
    """Raised by the scheduler adapter if an output cannot pass validation."""


def _reference(value: Path | VectorLayer) -> VectorLayer:
    return value if isinstance(value, VectorLayer) else VectorLayer(value)


def _polygon_area(geometry, ogr) -> float:
    if geometry is None or geometry.IsEmpty():
        return 0.0
    kind = ogr.GT_Flatten(geometry.GetGeometryType())
    if kind in (ogr.wkbPolygon, ogr.wkbMultiPolygon):
        area = geometry.GetArea()
    elif kind == ogr.wkbGeometryCollection:
        area = sum(
            _polygon_area(geometry.GetGeometryRef(i), ogr)
            for i in range(geometry.GetGeometryCount())
        )
    else:
        return 0.0  # line or point contact does not consume area
    if not math.isfinite(area) or area < 0:
        raise ValueError("Geometry returned a nonfinite or negative area")
    return area


def _read_footprint(reference: VectorLayer, expected, gdal, ogr, osr):
    path = Path(reference.path)
    if not path.is_file():
        raise ValueError(f"Vector file does not exist: {path}")
    # Restrict OGR to local file-backed sources used by the standalone workflow.
    data = gdal.OpenEx(
        str(path), gdal.OF_VECTOR | gdal.OF_READONLY,
        allowed_drivers=["GPKG", "GeoJSON", "ESRI Shapefile"],
    )
    if data is None:
        raise ValueError(f"Cannot read vector file: {path}")
    if reference.layer_name is None and data.GetLayerCount() != 1:
        raise ValueError("Vector source must contain one layer or specify a layer name")
    layer = (
        data.GetLayerByName(reference.layer_name)
        if reference.layer_name is not None else data.GetLayer(0)
    )
    if layer is None:
        raise ValueError(f"Cannot find vector layer {reference.layer_name!r}")
    actual = layer.GetSpatialRef()
    if actual is None:
        raise ValueError("Layer CRS is missing")
    actual = actual.Clone()
    actual.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    if not actual.IsProjected() or not actual.IsSame(expected):
        raise ValueError(f"Layer CRS is not the working CRS: {actual.GetName() or 'unknown'}")
    layer_kind = ogr.GT_Flatten(layer.GetGeomType())
    if layer_kind not in (ogr.wkbPolygon, ogr.wkbMultiPolygon, ogr.wkbUnknown):
        raise ValueError(f"Expected a polygon layer, found {layer.GetGeomType()}")
    parts = ogr.Geometry(ogr.wkbMultiPolygon)
    for feature in layer:
        geometry = feature.GetGeometryRef()
        kind = ogr.GT_Flatten(geometry.GetGeometryType()) if geometry is not None else None
        if (
            kind not in (ogr.wkbPolygon, ogr.wkbMultiPolygon)
            or geometry.IsEmpty()
            or not geometry.IsValid()
            or _polygon_area(geometry, ogr) <= 0
        ):
            raise ValueError(f"Feature {feature.GetFID()} lacks a valid positive-area polygon")
        if kind == ogr.wkbPolygon:
            parts.AddGeometry(geometry)
        else:
            for index in range(geometry.GetGeometryCount()):
                parts.AddGeometry(geometry.GetGeometryRef(index))
    if parts.GetGeometryCount() == 0:
        return parts
    footprint = parts.UnionCascaded()
    if footprint is None or footprint.IsEmpty() or not footprint.IsValid():
        raise ValueError("Could not dissolve a valid polygon footprint")
    return footprint


def validate_suitability(
    layers: SuitabilityLayers, *, working_epsg: int, tolerance: AreaTolerance,
) -> ValidationReport:
    """Validate polygon snapshots using read-only GDAL + GEOS bindings.

    Intersection and difference areas are measured on unions, so overlapping
    rows never double-count area. Optional inputs are checked only when present.
    A zero-row candidate with a valid CRS is legal; a null feature is not.
    """
    try:
        from osgeo import gdal, ogr, osr
    except ImportError:
        return _failed(working_epsg, tolerance, "spatial_runtime", "GDAL Python bindings are unavailable")
    if not ogr.GetGEOSVersionMajor():
        return _failed(working_epsg, tolerance, "spatial_runtime", "GDAL was built without GEOS")
    with gdal.quiet_errors(), gdal.ExceptionMgr(), ogr.ExceptionMgr(), osr.ExceptionMgr():
        expected = osr.SpatialReference()
        try:
            if type(working_epsg) is not int or working_epsg <= 0 or expected.ImportFromEPSG(working_epsg):
                raise ValueError("Expected a known positive EPSG code")
            if not expected.IsProjected() or not math.isclose(
                expected.GetLinearUnits(), 1.0, abs_tol=1e-12, rel_tol=0,
            ):
                raise ValueError("Working CRS must use a projected coordinate system with metre units")
            expected.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        except (RuntimeError, ValueError, OverflowError) as exc:
            return _failed(working_epsg, tolerance, "analysis_crs", str(exc))

        checks = [SpatialCheck("analysis_crs", True, "Working CRS is projected in metres")]
        footprints = {}
        for field in fields(layers):
            role = field.name
            value = getattr(layers, role)
            if value is None:
                if role in ("candidate", "aoi", "road_buffer", "built_land"):
                    checks.append(SpatialCheck(f"layer_{role}", False, "Required vector layer is missing"))
                continue
            try:
                footprints[role] = _read_footprint(_reference(value), expected, gdal, ogr, osr)
                checks.append(SpatialCheck(f"layer_{role}", True, "Readable polygon layer in the working CRS"))
            except (RuntimeError, ValueError, OSError) as exc:
                checks.append(SpatialCheck(f"layer_{role}", False, str(exc)))
        candidate = footprints.get("candidate")
        if candidate is None:
            return ValidationReport(working_epsg, tolerance, None, tuple(checks))
        try:
            area = _polygon_area(candidate, ogr)
        except (RuntimeError, ValueError) as exc:
            checks.append(SpatialCheck("candidate_area", False, str(exc)))
            return ValidationReport(working_epsg, tolerance, None, tuple(checks))

        for role, code, inclusion in (
            ("aoi", "within_aoi", True),
            ("road_buffer", "within_road_buffer", True),
            ("built_land", "outside_built_land", False),
            ("slope_mask", "within_slope_mask", True),
            ("river_buffer", "outside_river_buffer", False),
            ("parent_candidate", "within_parent_candidate", True),
        ):
            mask = footprints.get(role)
            if mask is None:
                continue
            try:
                if area == 0:
                    bad_area = 0.0
                elif mask.IsEmpty():
                    bad_area = area if inclusion else 0.0
                else:
                    violation = candidate.Difference(mask) if inclusion else candidate.Intersection(mask)
                    if violation is None:
                        raise ValueError("Geometry overlay failed")
                    bad_area = _polygon_area(violation, ogr)
                checks.append(SpatialCheck(
                    code, bad_area <= tolerance.square_metres,
                    "Candidate area outside the allowed mask" if inclusion
                    else "Positive candidate area overlapping the exclusion mask",
                    bad_area,
                ))
            except (RuntimeError, ValueError) as exc:
                checks.append(SpatialCheck(code, False, str(exc)))
        return ValidationReport(working_epsg, tolerance, area, tuple(checks))


def _failed(working_epsg, tolerance, code, detail) -> ValidationReport:
    return ValidationReport(working_epsg, tolerance, None, (SpatialCheck(code, False, detail),))


class ValidationNode(Protocol):
    operation: str


class SchedulerValidator(Protocol):
    def __call__(
        self, node: ValidationNode, sources: Mapping[str, Path], output: Path, /,
    ) -> None: ...


def make_suitability_validator(
    *, working_epsg: int, tolerance: AreaTolerance, qgis_root: Path | None = None,
    timeout_seconds: float = 120,
) -> SchedulerValidator:
    """Create the scheduler callback; emit a JSON report before accepting the node.

    Pass the Windows QGIS root to use its bundled GDAL from a standard Python
    runtime. Otherwise use GDAL bindings installed in the scheduler process.
    The scheduler remains responsible for copying/committing the candidate.
    """
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("Spatial validation timeout must be positive and finite")
    required = {
        "candidate": "candidate", "aoi": "study_area", "road_buffer": "roads",
        "built_land": "built_up", "slope_mask": "slope_mask",
    }

    def validate(node: ValidationNode, sources: Mapping[str, Path], output: Path) -> None:
        if node.operation != "validate_suitability":
            raise SpatialValidationError(f"Unexpected validation operation: {node.operation}")
        missing = [port for port in required.values() if port not in sources]
        if missing:
            report = ValidationReport(working_epsg, tolerance, None, tuple(
                SpatialCheck(f"missing_{port}", False, f"Missing validator input {port}")
                for port in missing
            ))
        else:
            layers = SuitabilityLayers(
                **{role: sources[port] for role, port in required.items()},
                river_buffer=sources.get("river_exclusion"), parent_candidate=sources.get("base"),
            )
            report = (
                validate_suitability(layers, working_epsg=working_epsg, tolerance=tolerance)
                if qgis_root is None else
                _run_qgis_python(layers, working_epsg, tolerance, qgis_root, timeout_seconds)
            )
        _write_report(output.with_suffix(".validation.json"), report)
        if not report.passed:
            reasons = "; ".join(
                f"{check.code}: {check.detail}"
                + (f" ({check.area_m2:g} m² > {tolerance.square_metres:g} m²)"
                   if check.area_m2 is not None else "")
                for check in report.checks if not check.passed
            )
            raise SpatialValidationError(reasons or "Spatial validation did not run")

    return validate


def _write_report(path: Path, report: ValidationReport) -> None:
    staged: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".tmp", prefix=f".{path.name}.",
            dir=path.parent, delete=False,
        ) as handle:
            staged = Path(handle.name)
            json.dump(report.to_dict(), handle, ensure_ascii=False, allow_nan=False, indent=2)
            handle.write("\n")
        staged.replace(path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def _run_qgis_python(
    layers: SuitabilityLayers, working_epsg: int, tolerance: AreaTolerance,
    root: Path, timeout_seconds: float,
) -> ValidationReport:
    root = root.resolve()
    interpreters = [
        path for path in (root / "apps").glob("Python3*/python.exe")
        if (path.parent / "Lib" / "site-packages" / "osgeo").is_dir()
    ]
    if len(interpreters) != 1:
        return _failed(
            working_epsg, tolerance, "spatial_runtime",
            f"Expected one QGIS Python with GDAL bindings under {root / 'apps'}",
        )
    bin_dir = root / "bin"
    env = {
        **os.environ,
        "PATH": os.pathsep.join((str(bin_dir), os.environ.get("PATH", ""))),
        "PROJ_DATA": str(root / "share" / "proj"),
        "GDAL_DATA": str(root / "apps" / "gdal" / "share" / "gdal"),
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.pop("PYTHONHOME", None)
    sources = {}
    for field in fields(layers):
        value = getattr(layers, field.name)
        if value is not None:
            ref = _reference(value)
            sources[field.name] = {"path": str(Path(ref.path).resolve()), "layer_name": ref.layer_name}
    request = {"layers": sources, "working_epsg": working_epsg, "tolerance": asdict(tolerance)}
    try:
        proc = subprocess.run(
            [str(interpreters[0]), "-m", "geopilot.validation.result", str(bin_dir)],
            input=json.dumps(request, allow_nan=False), capture_output=True, encoding="utf-8",
            errors="replace", env=env, timeout=timeout_seconds, check=False,
        )
        if proc.returncode:
            raise ValueError(f"QGIS Python exited {proc.returncode}: {proc.stderr[-1000:].strip()}")
        raw = json.loads(proc.stdout)
        return ValidationReport(
            raw["working_epsg"], AreaTolerance(**raw["tolerance"]), raw["candidate_area_m2"],
            tuple(SpatialCheck(**check) for check in raw["checks"]),
        )
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, KeyError) as exc:
        return _failed(working_epsg, tolerance, "spatial_runtime", str(exc))


def _worker() -> None:
    runtime_dll_dir = os.add_dll_directory(sys.argv[1]) if os.name == "nt" else None
    try:
        request = json.load(sys.stdin)
        layers = SuitabilityLayers(**{
            name: VectorLayer(Path(raw["path"]), raw["layer_name"])
            for name, raw in request["layers"].items()
        })
        report = validate_suitability(
            layers, working_epsg=request["working_epsg"],
            tolerance=AreaTolerance(**request["tolerance"]),
        )
        json.dump(report.to_dict(), sys.stdout, ensure_ascii=False, allow_nan=False)
    finally:
        if runtime_dll_dir is not None:
            runtime_dll_dir.close()


if __name__ == "__main__":
    _worker()

