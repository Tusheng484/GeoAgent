"""Local, mask-aware NDVI analysis for explicitly aligned spectral GeoTIFFs."""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from ._runtime import RasterProcessingError, dispatch

_PORTS = {
    "ndvi": ({"scene"}, {"red_band", "nir_band"}, ".tif"),
    "ndvi_difference": ({"a", "b"}, set(), ".tif"),
    "ndvi_threshold": ({"delta"}, {"threshold"}, ".tif"),
    "ndvi_statistics": ({"a", "b", "delta", "classes"}, {"threshold"}, ".json"),
}


@dataclass(frozen=True)
class SpectralScene:
    path: Path
    red_band: int
    nir_band: int


@dataclass(frozen=True)
class NdviChangeResult:
    ndvi_a: Path
    ndvi_b: Path
    delta: Path
    classes: Path
    statistics: Path


def _threshold(value: object) -> None:
    if type(value) not in (float, int) or not 0 < value <= 2:
        raise RasterProcessingError("threshold must be a finite number in (0, 2]")


def _local_path(value: Path, label: str) -> Path:
    if not isinstance(value, Path):
        raise RasterProcessingError(f"{label} must be a local pathlib.Path")
    path = value.resolve()
    if path.drive.startswith("\\\\") or "|" in str(path) or ":" in str(path.relative_to(path.anchor)):
        raise RasterProcessingError(f"{label} must be a local file or directory, not a provider URI")
    return path


def _input(path: Path, port: str) -> Path:
    path = _local_path(path, f"input {port}")
    if path.suffix.lower() not in {".tif", ".tiff"} or not path.is_file():
        raise RasterProcessingError(f"input {port} must be an existing standalone local GeoTIFF")
    sidecars = [path.with_name(path.name + suffix) for suffix in (".msk", ".aux.xml", ".ovr", ".msk.ovr")]
    sidecars += [path.with_suffix(suffix) for suffix in (".tfw", ".tifw", ".tiffw", ".wld", ".tab", ".prj")]
    if any(companion.exists() for companion in sidecars):
        raise RasterProcessingError(f"input {port} has sidecars; export a standalone GeoTIFF with an internal mask")
    return path


def run_raster_operation(
    operation: str, sources: Mapping[str, Path], output: Path, *,
    parameters: Mapping[str, object], qgis_root: Path | None = None, timeout_seconds: float = 120,
) -> Path:
    """Execute exactly one whitelisted operation and publish one local staged artifact."""
    if type(operation) is not str or operation not in _PORTS:
        raise RasterProcessingError(f"Unknown raster operation: {operation!r}")
    ports, parameter_keys, suffix = _PORTS[operation]
    if not isinstance(parameters, Mapping) or set(parameters) != parameter_keys:
        raise RasterProcessingError(f"{operation} expects parameters {sorted(parameter_keys)}")
    if not isinstance(sources, Mapping) or set(sources) != ports:
        raise RasterProcessingError(f"{operation} expects inputs {sorted(ports)}")
    if "threshold" in parameters:
        _threshold(parameters["threshold"])
    if operation == "ndvi":
        red, nir = parameters["red_band"], parameters["nir_band"]
        if type(red) is not int or type(nir) is not int or min(red, nir) < 1 or red == nir:
            raise RasterProcessingError("Red and NIR band indices must be distinct positive 1-based integers")
    if type(timeout_seconds) not in (float, int) or not 0 < timeout_seconds <= 86_400:
        raise RasterProcessingError("timeout_seconds must be finite and in (0, 86400]")
    inputs = {port: str(_input(path, port)) for port, path in sources.items()}
    if isinstance(output, Path) and output.is_symlink():
        raise RasterProcessingError("Raster output cannot be a symlink")
    output = _local_path(output, "output")
    if output.suffix.lower() != suffix or output.exists() or not output.parent.is_dir():
        raise RasterProcessingError(f"{operation} requires a new {suffix} file inside an existing output directory")
    with TemporaryDirectory(prefix=".raster-", dir=output.parent) as tmp:
        stage = Path(tmp) / ("artifact" + suffix)
        dispatch({"operation": operation, "sources": inputs, "output": str(stage), "parameters": dict(parameters)},
                 qgis_root, timeout_seconds)
        if not stage.is_file() or stage.is_symlink() or not stage.stat().st_size:
            raise RasterProcessingError(f"{operation} did not write a valid staged artifact")
        if output.exists() or output.is_symlink():
            raise RasterProcessingError("Output appeared during raster processing; no file was replaced")
        stage.rename(output)
    return output


def run_ndvi_change(
    scene_a: SpectralScene, scene_b: SpectralScene, output_dir: Path, *,
    threshold: float, qgis_root: Path | None = None, timeout_seconds: float = 120,
) -> NdviChangeResult:
    """Convenience entry for a stand-alone pair; the workflow engine uses primitives."""
    _threshold(threshold)
    if isinstance(output_dir, Path) and output_dir.is_symlink():
        raise RasterProcessingError("Output directory cannot be a symlink")
    output_dir = _local_path(output_dir, "output directory")
    if output_dir.exists() or not output_dir.parent.is_dir():
        raise RasterProcessingError("NDVI analysis requires a new directory inside an existing parent")
    options = {"qgis_root": qgis_root, "timeout_seconds": timeout_seconds}
    with TemporaryDirectory(prefix=".ndvi-", dir=output_dir.parent) as tmp:
        work = Path(tmp) / "result"
        work.mkdir()
        a = run_raster_operation("ndvi", {"scene": scene_a.path}, work / "ndvi_a.tif",
                                 parameters={"red_band": scene_a.red_band, "nir_band": scene_a.nir_band}, **options)
        b = run_raster_operation("ndvi", {"scene": scene_b.path}, work / "ndvi_b.tif",
                                 parameters={"red_band": scene_b.red_band, "nir_band": scene_b.nir_band}, **options)
        delta = run_raster_operation("ndvi_difference", {"a": a, "b": b}, work / "ndvi_delta.tif",
                                     parameters={}, **options)
        classes = run_raster_operation("ndvi_threshold", {"delta": delta}, work / "ndvi_classes.tif",
                                       parameters={"threshold": threshold}, **options)
        stats = run_raster_operation("ndvi_statistics", {"a": a, "b": b, "delta": delta, "classes": classes},
                                     work / "stats.json", parameters={"threshold": threshold}, **options)
        if output_dir.exists() or output_dir.is_symlink():
            raise RasterProcessingError("Output directory appeared during analysis; no directory was replaced")
        work.rename(output_dir)
    return NdviChangeResult(*(output_dir / item.name for item in (a, b, delta, classes, stats)))


__all__ = ["RasterProcessingError", "SpectralScene", "NdviChangeResult", "run_ndvi_change", "run_raster_operation"]

