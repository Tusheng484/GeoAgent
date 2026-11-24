"""Inspect a saved QGIS project for the local browser agent without loading its providers."""

from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
from math import isfinite
from os.path import commonpath
from pathlib import Path
import os
import re
import sqlite3
import stat
from tempfile import TemporaryDirectory
import unicodedata
from uuid import uuid4
import xml.etree.ElementTree as ET
from zipfile import BadZipFile, ZipFile

from geopilot.tools.processing import ProcessingBackend, ProcessingError

ROLE_GEOMETRIES = {
    "study_area": ("polygon",), "roads": ("line",), "dem": ("raster",),
    "built_up": ("polygon",), "rivers": ("line", "polygon"),
}
REQUIRED_ROLES = tuple(role for role in ROLE_GEOMETRIES if role != "rivers")
_EPSG = re.compile(r"EPSG:[1-9][0-9]{3,5}")
_METRES = {"m", "metre", "meter", "metres", "meters"}
_XML_LIMIT = 16 * 1024 * 1024
_DRIVERS = {"ogr": {".geojson": "GeoJSON", ".gpkg": "GPKG"}, "gdal": {".tif": "GTiff", ".tiff": "GTiff"}}


class SourceError(ValueError):
    """A saved project or a selected layer does not meet the local snapshot contract."""


def _name_key(value):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value).casefold())


_NAMES = {
    "study_area": ("study", "study_area", "study_boundary", "analysis_area", "aoi", "roi",
                   "region_of_interest", "project_boundary", "研究区", "研究区域", "研究范围", "分析范围", "分析区"),
    "roads": ("road", "roads", "road_network", "road_centerline", "highways", "streets",
              "道路", "道路网", "道路网络", "公路", "主干道", "道路中心线", "路网"),
    "dem": ("dem", "dtm", "digital_elevation_model", "elevation", "elevation_model",
            "数字高程", "数字高程模型", "高程", "高程栅格", "地形高程"),
    "built_up": ("built_up", "builtup_areas", "existing_development", "existing_buildings",
                 "built_up_area", "urban", "urban_area", "urban_footprint", "buildings",
                 "建成区", "建成区域", "现有建设区", "现状建成区", "建设用地", "现状建设用地", "现有建筑", "建筑物"),
    "rivers": ("river", "rivers", "river_network", "river_line", "river_centerline", "river_centreline",
               "river_surface", "river_polygon", "river_polygons", "stream", "streams", "watercourse",
               "watercourses", "hydrography", "河流", "河网", "河道", "河流中心线", "河道中心线", "河流面", "河道面"),
}
_ALIASES = {role: frozenset(map(_name_key, names)) for role, names in _NAMES.items()}
_ROAD_FIELDS = frozenset(map(_name_key, ("road_class", "road_type", "road_grade", "道路等级", "道路类型")))



def _suggest(rows):
    candidates = {role: [] for role in ROLE_GEOMETRIES}
    for row in rows:
        if row["problem"] is not None:
            continue
        names = {_name_key(row["label"]), _name_key(Path(row["path"]).stem)}
        possible = {
            role for role, geometries in ROLE_GEOMETRIES.items()
            if row["geometry"] in geometries and names & _ALIASES[role]
            and (role != "dem" or not row.get("dem_problem"))
        }
        if row["geometry"] == "line" and any(_name_key(field) in _ROAD_FIELDS for field in row["fields"]):
            possible.add("roads")
        if len(possible) == 1:
            role = possible.pop()
            if role != "roads" or row["fields"]:
                candidates[role].append(row)
    unique = {role: rows[0] for role, rows in candidates.items() if len(rows) == 1}
    counts = Counter(Path(row["path"]) for row in unique.values())
    return {role: row["id"] for role, row in unique.items() if counts[Path(row["path"])] == 1}


def _safe_path(path):
    path = Path(path)
    if not path.is_absolute() or str(path).startswith(("//", "\\\\")):
        raise SourceError("Use an absolute local path")
    if set(str(path.relative_to(path.anchor))) & {"|", ":", "\x00"}:
        raise SourceError("Provider URIs and alternate streams are unsupported")
    if ".." in path.parts:
        raise SourceError("Linked or noncanonical paths are unsupported")
    if os.name == "nt":
        import ctypes

        if ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) == 4:
            raise SourceError("Network drives are unsupported")
    # Walk outwards without following symlinks/junctions. resolve() by itself
    # can touch a remote target before we know the apparent local path is linked.
    for part in (*reversed(path.parents), path):
        try:
            status = part.lstat()
        except FileNotFoundError:
            break
        if stat.S_ISLNK(status.st_mode) or (
            getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise SourceError("Linked or noncanonical paths are unsupported")
    if path.resolve() != path:
        raise SourceError("Linked or noncanonical paths are unsupported")
    return path


def _stamp(path):
    info = path.stat()
    return info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino


def _snapshot(path, *, raster):
    if not _safe_path(path).is_file():
        raise SourceError("Stored source file is missing")
    companions = [path.with_name(path.name + ext) for ext in (
        "-wal", "-shm", "-journal", ".aux.xml", ".ovr", ".msk",
    )]
    if raster:
        companions.extend(path.with_suffix(ext) for ext in (".tfw", ".tifw", ".tiffw", ".wld", ".tab", ".prj", ".aux"))
    if any(item.exists() or item.is_symlink() for item in companions):
        raise SourceError("Export a standalone snapshot without sidecars or live database edits")
    return _stamp(path)


def _read_project(path):
    before = _stamp(path)
    try:
        if path.suffix.lower() == ".qgz":
            if before[0] > 4 * _XML_LIMIT:
                raise SourceError("Compressed QGIS project exceeds the local review limit")
            with ZipFile(path) as stream:
                members = [item for item in stream.infolist()
                           if item.filename.lower().endswith(".qgs") and not item.is_dir()]
                if len(members) != 1 or members[0].file_size > _XML_LIMIT:
                    raise SourceError("Saved QGZ must contain exactly one bounded QGS document")
                with stream.open(members[0]) as inner:
                    raw = inner.read(_XML_LIMIT + 1)
        else:
            with path.open("rb") as stream:
                raw = stream.read(_XML_LIMIT + 1)
        if len(raw) > _XML_LIMIT:
            raise SourceError("Saved QGS exceeds the local review limit")
        # QGIS's DTD declaration is harmless; reject user-defined entities.
        if b"<!ENTITY" in raw.upper() or b"\x00" in raw:
            raise SourceError("Unsupported QGS XML encoding or entity declaration")
        xml = ET.fromstring(raw)
    except (OSError, ET.ParseError, BadZipFile, RuntimeError) as exc:
        raise SourceError("Cannot read the saved QGIS project") from exc
    if xml.tag != "qgis" or _stamp(path) != before:
        raise SourceError("Invalid or changed saved QGIS project")
    return xml, before, sha256(raw).hexdigest()


def _local_source(project, entry, provider):
    raw, *options = entry.findtext("datasource", "").split("|")
    if not raw or len(raw) > 2048 or any(char in raw for char in ("\x00", "\n", "\r", "?")):
        raise SourceError("Only direct local snapshot paths are supported")
    if raw.startswith(("//", "\\\\", "/vsi")) or "://" in raw or ("\\" in raw and os.name != "nt"):
        raise SourceError("External or special provider paths are unsupported")
    source = Path(raw)
    if ":" in str(source.relative_to(source.anchor)) or (source.anchor and not source.is_absolute()):
        raise SourceError("Only direct local snapshot paths are supported")
    path = _safe_path(Path(os.path.abspath(project.parent / source)))
    driver = _DRIVERS[provider].get(path.suffix.lower())
    if driver is None:
        raise SourceError("Use standalone GeoJSON, one-layer GeoPackage, or GeoTIFF")
    table = None
    if options:
        if len(options) != 1 or provider != "ogr":
            raise SourceError("Source options and filters are unsupported")
        opt = options[0]
        if opt.startswith("layername=") and 0 < len(opt[10:]) <= 256:
            table = opt[10:]
        elif opt != "layerid=0":
            raise SourceError("Only a single local table selector is supported")
    return path, driver, table


def _validate_geopackage(path):
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=2)) as db:
            rows = db.execute("SELECT data_type FROM gpkg_contents LIMIT 2").fetchall()
    except sqlite3.Error as exc:
        raise SourceError("Invalid standalone GeoPackage") from exc
    if rows != [("features",)]:
        raise SourceError("Export one vector layer per standalone GeoPackage; mixed storage is unsupported")


def _actual_crs(system, backend, scratch):
    identity = system.get("projjson")
    if not isinstance(identity, dict):
        wkt = system.get("wkt")
        if not isinstance(wkt, str) or len(wkt) > 8192:
            raise SourceError("The stored source has no supported CRS")
        identity = backend._crs(wkt, scratch)
    return backend._epsg(identity)


def _probe_vector(path, driver, table, backend, scratch):
    if driver == "GPKG":
        _validate_geopackage(path)
    report = backend._json(backend._app("ogrinfo", [
        "-ro", "-json", "-so", "-nocount", "-noextent", "-if", driver, str(path),
    ], directory=scratch).stdout, "ogrinfo")
    layers = report.get("layers", [])
    if len(layers) != 1 or (table is not None and table != layers[0].get("name")):
        raise SourceError("The source must contain exactly the selected stored vector layer")
    layer = layers[0]
    geom = layer.get("geometryFields", [])
    geometry = {
        "point": "point", "multipoint": "point",
        "linestring": "line", "multilinestring": "line",
        "polygon": "polygon", "multipolygon": "polygon",
    }.get(geom[0].get("type", "").casefold()) if len(geom) == 1 else None
    if geometry is None:
        raise SourceError("Only stored point, line or polygon geometries are supported")
    fields = [field["name"] for field in layer.get("fields", [])]
    return {
        "geometry": geometry, "fields": fields, "crs": _actual_crs(geom[0].get("coordinateSystem") or {}, backend, scratch)
    }


def _probe_raster(path, backend, scratch):
    report = backend._json(backend._app("gdalinfo", [
        "-json", "-if", "GTiff", "-noct", "-norat", "-nofl", str(path),
    ], directory=scratch).stdout, "gdalinfo")
    bands, grid = report.get("bands", []), report.get("geoTransform", [])
    if not bands:
        raise SourceError("GeoTIFF has no readable bands")
    north_up = (len(grid) == 6 and all(type(value) in (float, int) and isfinite(value) for value in grid)
                and grid[1] > 0 and grid[5] < 0 and not grid[2] and not grid[4])
    descriptions = [str(band.get("description", "")).strip().upper() for band in bands]
    spectral = {name: descriptions.index(name) + 1 for name in ("B04", "B08", "SCL") if descriptions.count(name) == 1}
    acquisition = report.get("metadata", {}).get("", {}).get("ACQUISITION_UTC", "")
    date = acquisition[:10] if isinstance(acquisition, str) and re.match(r"\d{4}-\d{2}-\d{2}T", acquisition) else None
    band = bands[0]
    nodata = band.get("noDataValue")
    dem_problem = None
    if len(bands) != 1 or not north_up or spectral:
        dem_problem = "坡度需要北向、单波段高程栅格。"
    elif type(nodata) not in (int, float) or not isfinite(nodata):
        dem_problem = "高程栅格需要有限的源 NoData 值。"
    elif str(band.get("unit", "")).strip().casefold() not in {"", *_METRES}:
        dem_problem = "高程单位需要为米。"
    elif band.get("scale", 1) != 1 or band.get("offset", 0) != 0:
        dem_problem = "高程波段带有比例因子或偏移。"
    return {"geometry": "raster", "nodata": nodata if dem_problem is None else None,
            "band_count": len(bands), "size": tuple(report.get("size", ())),
            "pixel_size": (grid[1], -grid[5]) if north_up else None,
            "spectral_bands": spectral, "acquisition_date": date, "dem_problem": dem_problem,
            "crs": _actual_crs(report.get("coordinateSystem") or {}, backend, scratch)}


def _row(project, entry, backend, scratch, working_crs):
    identifier = entry.findtext("id", "")
    label = entry.findtext("layername", identifier)
    provider = entry.findtext("provider", "")
    result = {"id": identifier, "label": label[:512], "provider": provider[:32],
              "path": None, "geometry": None, "crs": None, "fields": [], "problem": None}
    stamp = None
    try:
        raster = provider == "gdal" and entry.get("type") == "raster"
        if not raster and not (provider == "ogr" and entry.get("type") == "vector"):
            raise SourceError("Unsupported provider; choose a standalone local snapshot")
        if any(entry.findtext(path, "").strip() for path in ("subsetString", "subsetstring", "provider/subset")) or any(
            len(entry.findall(path)) for path in ("vectorjoins/join", "expressionfields/field")
        ):
            raise SourceError("Save the visible data without filtered or virtual project fields")
        path, driver, table = _local_source(project, entry, provider)
        stamp = _snapshot(path, raster=raster)
        result["path"] = str(path)
        stored = _probe_raster(path, backend, scratch) if raster else _probe_vector(path, driver, table, backend, scratch)
        declared_crs = entry.findtext("srs/spatialrefsys/authid", "")
        if not _EPSG.fullmatch(declared_crs) or stored["crs"] != declared_crs:
            raise SourceError("Stored CRS conflicts with the saved QGIS layer CRS")
        if raster and not stored["dem_problem"]:
            if stored["crs"] != working_crs:
                stored["dem_problem"] = "请将高程栅格对齐到工程工作坐标系。"
            elif any(len(tag) or tag.get("useSrcNoData") == "0" for tag in entry.findall(".//noDataList")):
                stored["dem_problem"] = "高程栅格含仅在 QGIS 项目中生效的 NoData 覆盖。"
        declared_geom = entry.get("geometry", "").casefold()
        if not raster and declared_geom and declared_geom != stored["geometry"]:
            raise SourceError("Stored geometry conflicts with the saved QGIS layer")
        if _snapshot(path, raster=raster) != stamp:
            raise SourceError("Source changed during review; inspect the project again")
        result.update(stored)
    except (OSError, ValueError, ProcessingError, KeyError, TypeError) as exc:
        result["problem"] = str(exc)[:600]
    return result, stamp


def _review(project_path, qgis_root):
    project = _safe_path(project_path)
    if project.suffix.lower() not in (".qgs", ".qgz") or not project.is_file():
        raise SourceError("Choose an existing local saved QGS or QGZ project")
    xml, project_stamp, project_hash = _read_project(project)
    working_crs = xml.findtext("./projectCrs/spatialrefsys/authid", "")
    if not _EPSG.fullmatch(working_crs):
        raise SourceError("Set a suitable projected EPSG CRS in metres and save the project")
    entries = xml.findall("./projectlayers/maplayer")
    ids = [entry.findtext("id", "") for entry in entries]
    if not entries or len(entries) > 128 or any(not ident or len(ident) > 256 for ident in ids) or len(set(ids)) != len(ids):
        raise SourceError("Project must contain 1–128 unique, locally reviewable saved layer entries")
    backend = ProcessingBackend(Path(qgis_root) if qgis_root else None, timeout_seconds=15)
    with TemporaryDirectory(prefix="gp-project-review-") as scratch:
        scratch = Path(scratch)
        try:
            backend.inspect_working_crs(working_crs, scratch)
        except ProcessingError as exc:
            raise SourceError(str(exc)) from exc
        items = [_row(project, entry, backend, scratch, working_crs) for entry in entries]
    if _stamp(project) != project_stamp:
        raise SourceError("Project changed during review; inspect it again")
    rows, stamps = [row for row, _ in items], {row["id"]: stamp for row, stamp in items}
    token = sha256(json.dumps([project_hash, project_stamp, rows, stamps], sort_keys=True,
                              ensure_ascii=True, allow_nan=False).encode("ascii")).hexdigest()
    return {"project_path": str(project), "working_crs": working_crs, "layers": rows,
            "suggestions": _suggest(rows), "review_token": token, "source_stamps": stamps}, stamps, project_stamp


def inspect_source(project_path, qgis_root=None) -> dict:
    """Return plain, unconfirmed role suggestions and metadata for a saved project."""
    return _review(project_path, qgis_root)[0]


def _choose(review, bindings):
    if not isinstance(bindings, dict) or set(bindings) - ROLE_GEOMETRIES.keys():
        raise SourceError("Expected exact project layer IDs keyed by supported roles")
    missing = [role for role in REQUIRED_ROLES if not bindings.get(role)]
    if missing:
        raise SourceError(f"Choose an explicit layer for: {', '.join(missing)}")
    if any(type(value) is not str or not value for value in bindings.values()):
        raise SourceError("Every role needs an exact layer ID")
    rows = {row["id"]: row for row in review["layers"]}
    selected = {}
    used = set()
    for role, layer_id in bindings.items():
        row = rows.get(layer_id)
        if row is None or row["problem"] or not row["path"] or (role == "dem" and row.get("dem_problem")):
            raise SourceError(f"{role}: the selected layer is unavailable")
        if row["geometry"] not in ROLE_GEOMETRIES[role]:
            raise SourceError(f"{role}: select {' or '.join(ROLE_GEOMETRIES[role])} geometry")
        if Path(row["path"]) in used:
            raise SourceError("Every role needs a distinct source file")
        if role == "roads" and not row["fields"]:
            raise SourceError("The road source needs a classification field")
        used.add(Path(row["path"]))
        selected[role] = row
    return selected


def prepare_source(project_path, bindings, qgis_root=None, *, dem_metres: bool, confirmed: bool,
                   review_token: str, destination=None) -> Path:
    """Write a fresh existing-schema manifest after explicit, current review."""
    if confirmed is not True or not isinstance(review_token, str) or not re.fullmatch("[0-9a-f]{64}", review_token):
        raise SourceError("Review and confirm the role bindings and projected working CRS")
    if dem_metres is not True:
        raise SourceError("Confirm that DEM elevations are in metres")
    review, stamps, project_stamp = _review(project_path, qgis_root)
    if review["review_token"] != review_token:
        raise SourceError("The project or source metadata changed; review the layers again")
    selected = _choose(review, bindings)
    project = Path(review["project_path"])
    if destination is None:
        try:
            root = Path(commonpath([project.parent, *(Path(row["path"]).parent for row in selected.values())]))
        except ValueError as exc:
            raise SourceError("Place the project and chosen source files on the same local drive") from exc
        if root == Path(root.anchor):
            raise SourceError("Place the project and source files in a common folder below the drive root")
        destination = root / f"geopilot-context-{uuid4().hex}.json"
    destination = _safe_path(destination)
    root = destination.parent
    if destination.suffix.lower() != ".json" or not root.is_dir():
        raise SourceError("Choose a new JSON file in an existing local folder")
    datasets = []
    for role, row in selected.items():
        path = Path(row["path"])
        if not path.is_relative_to(root):
            raise SourceError("Choose a manifest folder that contains all selected sources")
        stamp = stamps[row["id"]]
        if _snapshot(path, raster=role == "dem") != stamp:
            raise SourceError(f"{role}: The source changed; review the layers again")
        version = sha256(f"{path}:{stamp}".encode("utf-8")).hexdigest()[:16]
        dataset = {"id": role, "role": role, "path": path.relative_to(root).as_posix(),
                   "geometry": row["geometry"], "crs": row["crs"], "version": f"qgis-{version}"}
        if row["fields"]:
            dataset["fields"] = row["fields"]
        if role == "dem":
            dataset.update(vertical_unit="m", nodata=row["nodata"])
        datasets.append(dataset)
    payload = json.dumps({"working_crs": review["working_crs"], "datasets": datasets}, indent=2,
                         ensure_ascii=False, allow_nan=False) + "\n"
    if len(payload) > 65536:
        raise SourceError("The reviewed metadata exceeds the context format limit")
    if _stamp(project) != project_stamp:
        raise SourceError("The project changed; review the layers again")
    try:
        with destination.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
    except FileExistsError as exc:
        raise SourceError("The context already exists; choose a new path") from exc
    return destination
