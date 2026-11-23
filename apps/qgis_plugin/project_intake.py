"""Inspect explicitly selected native QGIS inputs and export a local context.

Call inspect_project/write_context on the QGIS GUI thread. The selected-file
probe accepts immutable snapshots, so preview_binding can run in a QgsTask.
It never copies, edits, or exports the map sources or QGIS project.
"""

from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re
import sqlite3
from typing import Callable, Mapping
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile

from qgis.core import Qgis, QgsRasterLayer, QgsVectorLayer, QgsWkbTypes


class IntakeError(ValueError):
    """A project, role binding, source, or export is not a supported snapshot."""


ROLE_GEOMETRIES = {
    "study_area": ("polygon",),
    "roads": ("line",),
    "dem": ("raster",),
    "built_up": ("polygon",),
    "rivers": ("line", "polygon"),
}
REQUIRED_ROLES = tuple(role for role in ROLE_GEOMETRIES if role != "rivers")
_PROVIDER_SUFFIXES = {"ogr": {".geojson", ".gpkg"}, "gdal": {".tif", ".tiff"}}
_EPSG = re.compile(r"EPSG:[1-9][0-9]{3,5}")
_METRES = {"m", "metre", "meter", "metres", "meters"}


@dataclass(frozen=True, slots=True)
class LayerEvidence:
    layer_id: str
    label: str
    provider: str
    crs: str
    geometry: str | None = None
    fields: tuple[str, ...] = ()
    band_count: int | None = None
    nodata: float | None = None
    path: Path | None = None
    stamp: tuple[int, int, int, int] | None = None
    table: str | None = None
    problem: str | None = None


@dataclass(frozen=True, slots=True)
class ProjectInventory:
    project_path: Path
    project_stamp: tuple[int, int, int, int]
    working_crs: str
    layers: tuple[LayerEvidence, ...]


@dataclass(frozen=True, slots=True)
class RoleBinding:
    role: str
    evidence: LayerEvidence
    source_fields: tuple[str, ...]
    vertical_unit: str | None = None
    nodata: float | None = None


@dataclass(frozen=True, slots=True)
class BindingPreview:
    project_path: Path
    project_stamp: tuple[int, int, int, int]
    working_crs: str
    bindings: tuple[RoleBinding, ...]


def _stamp(path):
    info = path.stat()
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino


def _safe_path(path: Path) -> Path:
    if not path.is_absolute() or path.drive.startswith("\\\\"):
        raise IntakeError("Only canonical local paths are supported")
    if set(str(path.relative_to(path.anchor))) & {"|", ":", "\x00"}:
        raise IntakeError("Provider URIs, archive members and alternate streams are unsupported")
    if path.resolve() != path or path.is_symlink():
        raise IntakeError("Linked or noncanonical paths are unsupported")
    return path


def _companions(path, raster):
    listed = [path.with_name(path.name + suffix) for suffix in (
        "-wal", "-shm", "-journal", ".aux.xml", ".ovr", ".msk",
    )]
    if raster:
        listed.extend(path.with_suffix(suffix) for suffix in (".tfw", ".tifw", ".tiffw", ".wld", ".tab", ".prj", ".aux"))
    return listed


def _source_snapshot(path, raster=False):
    _safe_path(path)
    if not path.is_file():
        raise IntakeError("The underlying local source file is missing")
    if any(item.exists() or item.is_symlink() for item in _companions(path, raster)):
        raise IntakeError("Export a standalone snapshot without sidecars or live database edits")
    return _stamp(path)


def _direct_source(source, provider, registry):
    """Permit only the file and a single-table selector, never URI options."""
    if provider == "ogr":
        raw, *parts = source.split("|")
        if len(parts) > 1:
            raise IntakeError("Layer selectors, filters or provider options are not supported")
        selector = parts[0] if parts else None
        table = None
        if selector is not None:
            if selector.startswith("layername=") and 0 < len(selector[10:]) <= 256:
                table = selector[10:]
            elif selector != "layerid=0":
                raise IntakeError("Use a single-layer file without additional provider options")
        decoded = registry.decodeUri("ogr", source)
        if not isinstance(decoded, dict) or decoded.get("path") != raw:
            raise IntakeError("OGR source is not a direct local file")
    else:
        raw, table = source, None
    path = _safe_path(Path(raw))
    if path.suffix.lower() not in _PROVIDER_SUFFIXES[provider]:
        raise IntakeError("Use standalone GeoJSON, one-layer GeoPackage, or GeoTIFF")
    return path, table


def _describe(layer, registry, working_crs):
    params = dict(layer_id=layer.id(), label=layer.name(), provider=layer.providerType(), crs=layer.crs().authid())
    try:
        if not layer.isValid():
            raise IntakeError("The layer is invalid")
        provider = params["provider"]
        is_vector, is_raster = isinstance(layer, QgsVectorLayer), isinstance(layer, QgsRasterLayer)
        if (not is_vector or provider != "ogr") and (not is_raster or provider != "gdal"):
            raise IntakeError("Unsupported provider; use a local file snapshot rather than memory, remote or live data")
        if is_vector:
            geometry = {
                QgsWkbTypes.LineGeometry: "line",
                QgsWkbTypes.PolygonGeometry: "polygon",
            }.get(layer.geometryType())
            fields = tuple(layer.dataProvider().fields().names())
            params.update(geometry=geometry, fields=fields)
            if (
                layer.isEditable() or layer.subsetString() or layer.vectorJoins()
                or tuple(layer.fields().names()) != fields
            ):
                raise IntakeError("Save edits and export filters, joins, or virtual fields to a standalone snapshot")
            if geometry is None:
                raise IntakeError("Only line and polygon vectors are supported")
        else:
            count = layer.bandCount()
            data = layer.dataProvider()
            nodata = data.sourceNoDataValue(1) if count and data.sourceHasNoDataValue(1) else None
            params.update(geometry="raster", band_count=count, nodata=nodata)
            if count != 1 or nodata is None or not isfinite(nodata):
                raise IntakeError("DEM needs one band and a finite source NoData value")
            if data.userNoDataValues(1) or not data.useSourceNoDataValue(1):
                raise IntakeError("Export a DEM without QGIS-only NoData overrides")
            if params["crs"] != working_crs:
                raise IntakeError("Align the DEM to the project's working CRS before binding")
        if not _EPSG.fullmatch(params["crs"]):
            raise IntakeError("Source CRS must have a known EPSG definition")
        path, table = _direct_source(layer.source(), provider, registry)
        params.update(path=path, table=table, stamp=_source_snapshot(path, is_raster))
    except (OSError, RuntimeError, ValueError, TypeError) as problem:
        params["problem"] = str(problem)
    return LayerEvidence(**params)


def _saved_map(path: Path):
    # QGIS can leave isDirty() false for programmatic changes. Read the saved
    # layer IDs and original paths without opening any provider from that file.
    limit = 16 * 1024 * 1024
    try:
        if path.suffix.lower() == ".qgz":
            with ZipFile(path) as archive:
                members = [item for item in archive.infolist()
                           if item.filename.lower().endswith(".qgs") and not item.is_dir()]
                if len(members) != 1 or members[0].file_size > limit:
                    raise IntakeError("Saved QGZ must contain one QGS document within the preview size limit")
                with archive.open(members[0]) as stream:
                    content = stream.read(limit + 1)
        else:
            with path.open("rb") as stream:
                content = stream.read(limit + 1)
        if len(content) > limit:
            raise IntakeError("Saved project exceeds the 16 MiB preview size limit")
        tree = ET.fromstring(content)
        return tree.findtext("./projectCrs/spatialrefsys/authid"), {
            node.findtext("id"): (node.findtext("provider"), node.findtext("datasource", ""))
            for node in tree.findall("./projectlayers/maplayer") if node.findtext("id")
        }
    except (OSError, ET.ParseError, BadZipFile) as exc:
        raise IntakeError("Cannot read the currently saved QGIS project") from exc


def inspect_project(project) -> ProjectInventory:
    """Snapshot loaded QGIS metadata, locally and without editing the project."""
    from qgis.core import QgsProviderRegistry

    name = project.fileName()
    if not name or project.isDirty():
        raise IntakeError("Save the current QGIS project before binding layers")
    project_path = _safe_path(Path(name))
    if project_path.suffix.lower() not in (".qgs", ".qgz") or not project_path.is_file():
        raise IntakeError("Save the project as a local QGS or QGZ file first")
    crs = project.crs()
    if (
        not crs.isValid() or not _EPSG.fullmatch(crs.authid())
        or crs.type() != Qgis.CrsType.Projected or crs.mapUnits() != Qgis.DistanceUnit.Meters
    ):
        raise IntakeError("Set a suitable projected EPSG CRS in metres for the QGIS project")
    stamp = _stamp(project_path)
    saved_crs, saved = _saved_map(project_path)
    live = project.mapLayers()
    if saved_crs != crs.authid() or saved.keys() != live.keys():
        raise IntakeError("Save current QGIS layer membership and project CRS before binding")
    registry = QgsProviderRegistry.instance()
    rows = []
    for layer in sorted(live.values(), key=lambda item: (item.name().casefold(), item.id())):
        if not isinstance(layer, (QgsVectorLayer, QgsRasterLayer)):
            continue
        row = _describe(layer, registry, crs.authid())
        if row.problem is None:
            provider, source = saved[row.layer_id]
            stored_path, *stored_options = source.split("|")
            active_path, *active_options = layer.source().split("|")
            if (
                provider != row.provider or stored_options != active_options
                or Path(project.pathResolver().readPath(stored_path)) != Path(active_path)
            ):
                raise IntakeError("Save current QGIS layer source changes before binding")
        rows.append(row)
    if _stamp(project_path) != stamp:
        raise IntakeError("The saved QGIS project changed; reopen the binding preview")
    return ProjectInventory(project_path, stamp, crs.authid(), tuple(rows))


def _projection_matches(srs, crs, osr):
    if srs is None:
        return False
    actual = srs.Clone()
    expected = osr.SpatialReference()
    expected.ImportFromEPSG(int(crs.split(":")[1]))
    actual.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    expected.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return bool(actual.IsSame(expected))


def _gpkg_features_only(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=2)) as db:
        rows = db.execute("SELECT data_type FROM gpkg_contents LIMIT 2").fetchall()
    if rows != [("features",)]:
        raise IntakeError("Export one vector layer per standalone GeoPackage; mixed storage is unsupported")


def _probe(role, row, gdal, ogr, osr):
    path = row.path
    raster = role == "dem"
    if _source_snapshot(path, raster) != row.stamp:
        raise IntakeError("Source changed during review; reopen the binding preview")
    driver = {"ogr": ("GPKG" if path.suffix.lower() == ".gpkg" else "GeoJSON"), "gdal": "GTiff"}[row.provider]
    if driver == "GPKG":
        _gpkg_features_only(path)
    flags = gdal.OF_RASTER if raster else gdal.OF_VECTOR
    data = gdal.OpenEx(str(path), gdal.OF_READONLY | flags, allowed_drivers=[driver])
    if data is None:
        raise IntakeError("Cannot read the declared standalone format")
    if raster:
        if data.RasterCount != 1:
            raise IntakeError("DEM must have exactly one band")
        band = data.GetRasterBand(1)
        nodata = band.GetNoDataValue()
        unit = band.GetUnitType().strip().lower()
        transform = data.GetGeoTransform(can_return_null=True)
        if (
            transform is None or not all(isfinite(value) for value in transform)
            or transform[1] <= 0 or transform[5] >= 0 or transform[2] or transform[4]
        ):
            raise IntakeError("DEM must be a georeferenced north-up grid")
        if nodata is None or not isfinite(nodata) or nodata != row.nodata:
            raise IntakeError("Stored DEM NoData conflicts with the project")
        if unit and unit not in _METRES:
            raise IntakeError("Stored DEM elevation units must be metres")
        if band.GetScale() not in (None, 1) or band.GetOffset() not in (None, 0):
            raise IntakeError("DEM cannot use a vertical scale or offset")
        actual_crs = data.GetSpatialRef()
        binding = RoleBinding(role, row, (), "m", nodata)
    else:
        if data.GetLayerCount() != 1:
            raise IntakeError("Export one vector layer per standalone file")
        vector = data.GetLayer(0)
        if vector is None or (row.table is not None and row.table != vector.GetName()):
            raise IntakeError("QGIS selector does not match the sole layer in the file")
        definition = vector.GetLayerDefn()
        if definition.GetGeomFieldCount() != 1:
            raise IntakeError("Expected exactly one stored vector geometry column")
        kind = ogr.GT_Flatten(definition.GetGeomType())
        geometry = {
            ogr.wkbLineString: "line", ogr.wkbMultiLineString: "line",
            ogr.wkbPolygon: "polygon", ogr.wkbMultiPolygon: "polygon",
        }.get(kind)
        if geometry != row.geometry:
            raise IntakeError("Stored geometry conflicts with the QGIS layer")
        raw_fields = tuple(definition.GetFieldDefn(index).GetName() for index in range(definition.GetFieldCount()))
        extras = set(row.fields) - set(raw_fields)
        if not set(raw_fields) <= set(row.fields) or extras - {vector.GetFIDColumn()}:
            raise IntakeError("Stored fields conflict with the QGIS layer")
        actual_crs = vector.GetSpatialRef()
        binding = RoleBinding(role, row, raw_fields)
    if not _projection_matches(actual_crs, row.crs, osr):
        raise IntakeError("Stored CRS conflicts with the QGIS layer; export the intended CRS")
    data = None
    if _source_snapshot(path, raster) != row.stamp:
        raise IntakeError("Source changed during review; reopen the binding preview")
    return binding


def preview_binding(
    inventory: ProjectInventory, selections: Mapping[str, str], *, dem_metres: bool,
    cancelled: Callable[[], bool] = lambda: False,
) -> BindingPreview:
    """Check an explicit role-to-layer-ID mapping; source probes are read-only."""
    missing = [role for role in REQUIRED_ROLES if not selections.get(role)]
    if missing:
        raise IntakeError(f"Select an explicit layer for: {', '.join(missing)}")
    if set(selections) - ROLE_GEOMETRIES.keys():
        raise IntakeError("Unexpected binding role")
    if dem_metres is not True:
        raise IntakeError("Confirm that DEM elevations are in metres")
    if any(not isinstance(value, str) or not value for value in selections.values()):
        raise IntakeError("Every supplied role needs an explicit layer ID")
    if len(set(selections.values())) != len(selections):
        raise IntakeError("Each analytical role needs a distinct layer")
    rows = {row.layer_id: row for row in inventory.layers}
    selected, paths = [], set()
    for role, geometries in ROLE_GEOMETRIES.items():
        if role not in selections:
            continue
        row = rows.get(selections[role])
        if row is None or row.problem or row.path is None:
            raise IntakeError(f"{role}: {row.problem if row is not None and row.problem else 'layer is unavailable'}")
        if row.geometry not in geometries:
            raise IntakeError(f"{role}: choose a {' or '.join(geometries)} layer")
        if row.path in paths:
            raise IntakeError("Each analytical role needs a distinct source file")
        paths.add(row.path)
        selected.append((role, row))
    try:
        from osgeo import gdal, ogr, osr
    except ImportError as exc:
        raise IntakeError("The QGIS Python runtime does not provide GDAL bindings") from exc
    bindings = []
    with gdal.quiet_errors(), gdal.ExceptionMgr(), ogr.ExceptionMgr(), osr.ExceptionMgr():
        for role, row in selected:
            if cancelled():
                raise IntakeError("Binding preview cancelled")
            try:
                bindings.append(_probe(role, row, gdal, ogr, osr))
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                raise IntakeError(f"{role}: {exc}") from exc
    return BindingPreview(inventory.project_path, inventory.project_stamp, inventory.working_crs, tuple(bindings))


def write_context(project, preview: BindingPreview, destination: Path, *, confirmed: bool) -> Path:
    """Write only an explicitly confirmed, fresh context, without overwriting."""
    if confirmed is not True:
        raise IntakeError("Confirm the reviewed role binding before writing the context")
    destination = _safe_path(destination)
    root = destination.parent
    if destination.suffix.lower() != ".json" or not root.is_dir():
        raise IntakeError("Choose a new .json file in an existing local folder")
    if destination.exists() or destination.is_symlink():
        raise IntakeError("The context file already exists; choose a new filename")
    current = inspect_project(project)
    by_id = {row.layer_id: row for row in current.layers}
    if (
        current.project_path != preview.project_path or current.project_stamp != preview.project_stamp
        or current.working_crs != preview.working_crs
        or any(by_id.get(item.evidence.layer_id) != item.evidence for item in preview.bindings)
    ):
        raise IntakeError("The project or a selected source changed; review the binding again")
    layers = []
    for item in preview.bindings:
        row = item.evidence
        if row.path is None or not row.path.is_relative_to(root):
            raise IntakeError("Choose a manifest folder that contains all selected sources")
        version = sha256(f"{row.path}:{row.stamp}".encode("utf-8")).hexdigest()[:16]
        dataset = {
            "id": item.role, "role": item.role, "path": row.path.relative_to(root).as_posix(),
            "geometry": row.geometry, "crs": row.crs, "version": f"qgis-{version}",
        }
        if item.source_fields:
            dataset["fields"] = list(item.source_fields)
        if item.vertical_unit is not None:
            dataset.update(vertical_unit=item.vertical_unit, nodata=item.nodata)
        layers.append(dataset)
    payload = json.dumps({"working_crs": preview.working_crs, "datasets": layers},
                         indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    if len(payload) > 65536:
        raise IntakeError("The selected source metadata exceeds the current context format limit")
    try:
        with destination.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
    except FileExistsError as exc:
        raise IntakeError("The context file already exists; choose a new filename") from exc
    return destination

