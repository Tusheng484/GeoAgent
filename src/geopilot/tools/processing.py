"""Run registered QGIS algorithms and GDAL operations."""

from contextlib import closing
from dataclasses import dataclass
from functools import cached_property
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
from typing import Mapping

from geopilot.domain.workflow import Dataset, Node, Workflow
from geopilot.tools.registry import ALGORITHMS, OPERATIONS, SPECTRAL_ROLES
from geopilot.validation.preflight import metric_crs_syntax


@dataclass(frozen=True)
class CommandResult:
    stdout: str
    stderr: str


class ProcessingError(RuntimeError):
    pass


class ProcessingBackend:
    def __init__(self, qgis_root: Path | None = None, *, timeout_seconds: float = 120):
        self.timeout_seconds = timeout_seconds
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("A finite positive subprocess timeout is required")
        self.env = {**os.environ, "QT_QPA_PLATFORM": "offscreen", "PROJ_NETWORK": "OFF",
                    "GDAL_PAM_ENABLED": "NO", "PYTHONNOUSERSITE": "1"}
        # The GIS subprocess never needs the optional dialogue provider's
        # settings or credential. Keep those in the local planning process.
        for name in tuple(self.env):
            if name.upper().startswith("GEOPILOT_MODEL_"):
                self.env.pop(name)
        self.qgis_root = qgis_root.resolve() if qgis_root else None
        self.executables = {app: app for app in ("qgis_process", "ogrinfo", "gdalsrsinfo", "gdalinfo", "gdal_translate", "gdal")}
        if self.qgis_root is not None:
            root = self.qgis_root
            qgis = root / "apps" / "qgis-ltr"
            self.executables = {app: str(root / "bin" / f"{app}.exe") for app in self.executables}
            self.executables["qgis_process"] = str(qgis / "bin" / "qgis_process.exe")
            self.env["QGIS_PREFIX_PATH"] = qgis.as_posix()
            self.env["QT_PLUGIN_PATH"] = os.pathsep.join(map(str, (qgis / "qtplugins", root / "apps" / "Qt5" / "plugins")))
            self.env["PATH"] = os.pathsep.join(map(str, (
                qgis / "bin", root / "apps" / "Qt5" / "bin", root / "bin", self.env.get("PATH", ""),
            )))

    def _app(self, app: str, args: list[str], *, directory: Path | None = None,
             stdin: str | None = None) -> CommandResult:
        executable = self.executables[app]
        env = self.env
        if directory is not None:
            env = {**env, "QGIS_CUSTOM_CONFIG_PATH": str(directory / "processing-profile")}
        try:
            result = subprocess.run([executable, *args], input=stdin, capture_output=True, encoding="utf-8",
                                    errors="replace", timeout=self.timeout_seconds, env=env,
                                    cwd=directory, shell=False, check=False)
        except FileNotFoundError as exc:
            raise ProcessingError(f"{app} not found; set the QGIS installation root or PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise ProcessingError(f"{app} timed out after {self.timeout_seconds:g} seconds") from exc
        if result.returncode:
            detail = "\n".join(filter(None, (result.stderr.strip(), result.stdout.strip())))[-1600:]
            raise ProcessingError(f"{app} exited with {result.returncode}: {detail}")
        return CommandResult(result.stdout, result.stderr)

    @staticmethod
    def _json(text: str, app: str) -> dict:
        try:
            value = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ProcessingError(f"{app} did not return JSON") from exc
        if type(value) is not dict:
            raise ProcessingError(f"{app} returned invalid metadata")
        return value

    def versions(self) -> dict[str, str]:
        qgis = self._app("qgis_process", ["--version"])
        gdal = self._app("ogrinfo", ["--version"])
        return {"qgis_processing": qgis.stdout.strip(), "gdal": gdal.stdout.strip()}

    @cached_property
    def _can_polygonize_regions(self) -> bool:
        if shutil.which(self.executables["gdal"], path=self.env.get("PATH")) is None:
            return False
        try:
            version = self._app("gdal", ["--version"]).stdout
        except ProcessingError:
            return False
        match = re.match(r"GDAL (\d+)\.(\d+)", version)
        return match is not None and (int(match[1]), int(match[2])) >= (3, 11)

    def algorithms_for(self, operation: str) -> tuple[str, ...]:
        algorithms = OPERATIONS[operation].algorithms
        if operation == "slope_mask_to_polygons":
            return algorithms[:3] + algorithms[5:] if self._can_polygonize_regions else algorithms[:5]
        return algorithms

    def _crs(self, value: str, directory: Path) -> dict:
        return self._json(self._app("gdalsrsinfo", ["-o", "projjson", value], directory=directory).stdout,
                          "gdalsrsinfo")

    @staticmethod
    def _epsg(crs: dict) -> str:
        authority = crs.get("id", {})
        return f"EPSG:{authority.get('code')}" if authority.get("authority") == "EPSG" else "unknown"

    def inspect_working_crs(self, crs: str, directory: Path) -> None:
        if not metric_crs_syntax(crs):
            raise ProcessingError("An EPSG identifier is required")
        identity = self._crs(crs, directory)
        axes = identity.get("coordinate_system", {}).get("axis", [])
        if identity.get("type") != "ProjectedCRS" or len(axes) != 2 or any(
            axis.get("unit") not in ("metre", "meter") for axis in axes
        ):
            raise ProcessingError(f"{crs} is not a projected CRS with metre axes")

    def inspect_dataset(self, dataset: Dataset, expected_crs: str, directory: Path) -> None:
        if dataset.path is None:
            raise ProcessingError("Missing source path")
        path = dataset.path.resolve(strict=True)
        if dataset.role in SPECTRAL_ROLES:
            self._spectral_info(path, directory)
            identity = self._crs(str(path), directory)
            if self._epsg(identity) != expected_crs:
                raise ProcessingError(f"Spectral scene CRS mismatch: expected {expected_crs}, found {self._epsg(identity)}")
            return
        identity = self._crs(str(path), directory)
        if self._epsg(identity) != expected_crs:
            raise ProcessingError(f"CRS mismatch: expected {expected_crs}, found {self._epsg(identity)}")
        if dataset.geometry == "raster":
            info = self._json(self._app("gdalinfo", ["-json", str(path)], directory=directory).stdout, "gdalinfo")
            bands = info.get("bands", [])
            grid = info.get("geoTransform", [])
            if len(bands) != 1 or not 6 == len(grid) or not all(
                type(v) in (int, float) and math.isfinite(v) for v in grid
            ) or grid[1] <= 0 or grid[5] >= 0 or grid[2] != 0 or grid[4] != 0:
                raise ProcessingError("DEM must be a georeferenced north-up single-band raster")
            band = bands[0]
            if band.get("noDataValue") != dataset.nodata:
                raise ProcessingError(f"DEM NoData mismatch: metadata={dataset.nodata}, raster={band.get('noDataValue')}")
            if band.get("unit") not in (None, "", "m", "metre", "meter"):
                raise ProcessingError("DEM band elevations are not in metres")
            if band.get("scale", 1) != 1 or band.get("offset", 0) != 0:
                raise ProcessingError("DEM band must have unit scale and no encoded vertical offset")
            return
        info = self._json(self._app("ogrinfo", ["-ro", "-json", "-so", str(path)], directory=directory).stdout,
                          "ogrinfo")
        layers = info.get("layers", [])
        if len(layers) != 1:
            raise ProcessingError("Vector sources must contain exactly one layer")
        layer = layers[0]
        fields = layer.get("geometryFields", [])
        name = fields[0].get("type", "").lower() if len(fields) == 1 else ""
        vocabulary = {"point": "point", "line": "linestring", "polygon": "polygon"}
        if vocabulary[dataset.geometry] not in name:
            raise ProcessingError(f"Geometry mismatch: expected {dataset.geometry}, found {name or 'unknown'}")
        if not set(dataset.fields) <= {field.get("name") for field in layer.get("fields", [])}:
            raise ProcessingError("One or more declared source fields do not exist")

    def _spectral_info(self, path: Path, directory: Path) -> dict:
        info = self._json(self._app("gdalinfo", ["-if", "GTiff", "-json", str(path)], directory=directory).stdout,
                          "gdalinfo")
        grid, size, bands = info.get("geoTransform", ()), info.get("size", ()), info.get("bands", ())
        if (
            info.get("driverShortName") != "GTiff"
            or len(bands) < 2 or len(size) != 2 or not all(type(v) is int and v > 0 for v in size)
            or len(grid) != 6 or not all(type(v) in (float, int) and math.isfinite(v) for v in grid)
            or grid[1] <= 0 or grid[5] >= 0 or grid[2] != 0 or grid[4] != 0
        ):
            raise ProcessingError("Spectral inputs must be georeferenced north-up multiband GeoTIFFs")
        return info

    def inspect_workflow_sources(self, workflow: Workflow, sources: Mapping[str, Path], directory: Path) -> None:
        """Check physical band indices and same-grid pairs on the frozen input copies."""
        nodes = {node.id: node for node in workflow.nodes}
        information = {}
        for node in workflow.nodes:
            if node.operation != "ndvi":
                continue
            asset = dict(node.inputs)["scene"].id
            if asset not in information:
                information[asset] = self._spectral_info(sources[asset], directory)
            bands = information[asset]["bands"]
            selected = dict(node.parameters)
            if max(selected["red_band"], selected["nir_band"]) > len(bands):
                raise ProcessingError(f"{node.id}: selected band is outside the {len(bands)}-band scene {asset!r}")
        for node in workflow.nodes:
            if node.operation != "ndvi_difference":
                continue
            pair = dict(node.inputs)
            a, b = (dict(nodes[pair[key].id].inputs)["scene"].id for key in ("a", "b"))
            if any(information[a][key] != information[b][key] for key in ("geoTransform", "size")):
                raise ProcessingError(f"{node.id}: scenes {a!r} and {b!r} must have exactly the same affine grid and dimensions")

    def _processing(self, algorithm: str, output: Path, **inputs: object) -> None:
        if algorithm not in ALGORITHMS or not algorithm.startswith("native:"):
            raise ProcessingError(f"Unregistered native algorithm: {algorithm}")
        if output.exists() or output.is_symlink() or not output.is_absolute():
            raise ProcessingError(f"Unsafe or already-existing output: {output.name}")
        self._app("qgis_process", ["--skip-loading-plugins", "--no-python", "run", algorithm, "-"],
                  directory=output.parent, stdin=json.dumps(
                      {"inputs": {**inputs, "OUTPUT": str(output)}}, ensure_ascii=True, allow_nan=False))
        if not output.is_file() or output.is_symlink():
            raise ProcessingError(f"{algorithm} did not create {output.name}")

    @staticmethod
    def _quoted(text: str) -> str:
        return '"' + text.replace('"', '""') + '"'

    def measure(self, path: Path) -> list[dict]:
        """Enumerate one GeoPackage layer by feature ID using planar GEOS areas."""
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            layers = db.execute("SELECT table_name,column_name FROM gpkg_geometry_columns").fetchall()
            if len(layers) != 1:
                raise ProcessingError("Expected one GeoPackage vector layer")
            layer, geom = map(self._quoted, layers[0])
        query = (f"SELECT FID AS feature_id, ST_Area({geom}) AS area_m2, "
                 f"ST_IsValid({geom}) AS valid FROM {layer} ORDER BY FID")
        reply = self._json(self._app("ogrinfo", [
            "-ro", "-json", "-features", "-dialect", "SQLite", "-sql", query, str(path),
        ], directory=path.parent).stdout, "ogrinfo")
        if len(reply.get("layers", [])) != 1:
            raise ProcessingError("Could not measure candidate GeoPackage")
        features = reply["layers"][0].get("features", [])
        results = []
        for feature in features:
            properties = feature["properties"]
            area = properties.get("area_m2")
            if not properties.get("valid") == 1 or type(area) not in (int, float) or not math.isfinite(area) or area <= 0:
                raise ProcessingError(f"Invalid candidate geometry (FID {feature.get('fid')})")
            results.append({"feature_id": feature["fid"], "area_m2": area})
        return results

    def execute(self, node: Node, sources: Mapping[str, Path], output: Path) -> tuple[str, ...]:
        # Registry preflight has already checked the exact ports, geometry types, and parameter domains.
        params = dict(node.parameters)
        args = {name.upper(): str(path) for name, path in sources.items()}
        algorithms = self.algorithms_for(node.operation)
        match node.operation:
            case "reproject":
                self._processing(algorithms[0], output, **args, TARGET_CRS=params["target_crs"])
            case "select_major_roads":
                quoted_values = ", ".join("'" + item + "'" for item in params["classes"])
                expression = f'{self._quoted(params["class_field"])} IN ({quoted_values})'
                self._processing(algorithms[0], output, **args, EXPRESSION=expression)
            case "buffer":
                self._processing(algorithms[0], output, **args, DISTANCE=params["distance_m"], DISSOLVE=True,
                                 SEGMENTS=64)
            case "slope":
                self._processing(algorithms[0], output, **args, Z_FACTOR=1)
            case "slope_mask_to_polygons":
                source = self._json(self._app("gdalinfo", ["-json", args["SOURCE_DEM"]],
                                               directory=output.parent).stdout, "gdalinfo")
                slope = self._json(self._app("gdalinfo", ["-json", args["INPUT"]],
                                              directory=output.parent).stdout, "gdalinfo")
                if any(source.get(key) != slope.get(key) for key in ("geoTransform", "size")):
                    raise ProcessingError("Slope raster does not exactly match the source DEM grid")
                slope_mask = output.with_name(output.stem + "_limit.tif")
                dem_valid = output.with_name(output.stem + "_valid.tif")
                mask = output.with_name(output.stem + "_mask.tif")
                classify = dict(RASTER_BAND=1, DATA_TYPE=0, NO_DATA=255,
                                NODATA_FOR_MISSING=True, RANGE_BOUNDARIES=1)
                self._processing(algorithms[0], slope_mask, INPUT_RASTER=args["INPUT"],
                                 TABLE=f"0,{params['max_degrees_exclusive']},1", **classify)
                # Native QGIS slope interpolates DEM holes. Reapply the original DEM footprint.
                self._processing(algorithms[1], dem_valid, INPUT_RASTER=args["SOURCE_DEM"],
                                 TABLE="-inf,inf,1", **classify)
                polygonize_regions = algorithms[3] == "gdal:raster_polygonize"
                # A Float32 mask retains the real-valued VALUE field from the QGIS path.
                self._processing(algorithms[2], mask, INPUT=[str(slope_mask), str(dem_valid)], REF_LAYER=str(slope_mask),
                                 NODATA_AS_FALSE=False, NO_DATA=255, DATA_TYPE=5 if polygonize_regions else 0)
                if polygonize_regions:
                    # GDAL groups adjacent valid pixels directly and respects the raster NoData mask.
                    regions = output.with_name(output.stem + "_regions.gpkg")
                    self._app("gdal", ["raster", "polygonize", "--format=GPKG", "--attribute-name=VALUE",
                                       str(mask), str(regions)], directory=output.parent)
                    self._processing(algorithms[4], output, INPUT=str(regions))
                else:
                    pixels = output.with_name(output.stem + "_cells.gpkg")
                    self._processing(algorithms[3], pixels, INPUT_RASTER=str(mask), RASTER_BAND=1)
                    self._processing(algorithms[4], output, INPUT=str(pixels), SEPARATE_DISJOINT=True)
            case "intersection" | "clip" | "difference":
                self._processing(algorithms[0], output, **args)
            case "validate_suitability":
                self._processing(algorithms[0], output, INPUT=str(sources["candidate"]))
                self.measure(output)
            case "summarize_area":
                features = self.measure(sources["input"])
                if params["descending"]:
                    features.sort(key=lambda item: (-item["area_m2"], item["feature_id"]))
                data = {"schema_version": 1, "unit": "m²", "measurement": "planar",
                        "area_m2": math.fsum(item["area_m2"] for item in features),
                        "feature_count": len(features), "features": features,
                        "status": "empty" if not features else "ok"}
                with output.open("x", encoding="utf-8") as stream:
                    json.dump(data, stream, indent=2, ensure_ascii=False, allow_nan=False)
                    stream.write("\n")
            case "ndvi" | "ndvi_difference" | "ndvi_threshold" | "ndvi_statistics":
                from geopilot.remote_sensing import run_raster_operation

                run_raster_operation(node.operation, sources, output, parameters=params, qgis_root=self.qgis_root,
                                     timeout_seconds=self.timeout_seconds)
            case _:
                raise ProcessingError(f"Unsupported operation: {node.operation!r}")
        return algorithms


