"""Native tools for public Sentinel-2 Collection 1 imagery."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import date, datetime
import json
import math
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from geopilot.remote_sensing._runtime import imagery_request


CATALOG = "https://earth-search.aws.element84.com/v1"
COLLECTION = "sentinel-2-c1-l2a"
ASSET_HOST = "e84-earth-search-sentinel-data.s3.us-west-2.amazonaws.com"
BANDS = {"B02": ("blue", 10), "B03": ("green", 10), "B04": ("red", 10), "B08": ("nir", 10),
         "B11": ("swir16", 20), "B12": ("swir22", 20), "SCL": ("scl", 20)}
INDEX_BANDS = {"ndvi": ("B08", "B04"), "ndwi": ("B03", "B08"),
               "mndwi": ("B03", "B11"), "ndbi": ("B11", "B08")}
EAST_LAKE = (114.34, 30.52, 114.44, 30.59)
MAX_PIXELS = 2_000_000
_SCENE_ID = re.compile(r"S2[A-Z]_T\d{2}[A-Z]{3}_\d{8}T\d{6}_L2A\Z")
_TIFF_PATH = re.compile(r"/sentinel-2-c1-l2a/[A-Za-z0-9_/]+\.tif\Z")


@dataclass(frozen=True)
class Asset:
    href: str
    resolution: int
    nodata: float
    scale: float
    offset: float


@dataclass(frozen=True)
class Scene:
    id: str
    datetime: str
    cloud: float
    epsg: int
    bands: dict[str, Asset]
    catalog_bbox: tuple[float, float, float, float] | None = None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _open(url):
    return build_opener(_NoRedirect()).open(Request(url, headers={"User-Agent": "GeoPilot/imagery"}), timeout=20)


def _json(url):
    try:
        with _open(url) as response:
            raw = response.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("公开数据服务响应过大。")
        result = json.loads(raw)
        if type(result) is not dict:
            raise ValueError("公开数据服务响应格式异常。")
        return result
    except OSError as exc:
        raise RuntimeError(f"公开数据服务请求失败（{urlsplit(url).hostname}）。") from exc


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def bounds(value):
    if (not isinstance(value, (list, tuple)) or len(value) != 4 or not all(map(_finite, value))
            or not (-180 <= value[0] < value[2] <= 180 and -80 <= value[1] < value[3] <= 84)):
        raise ValueError("研究区需为 WGS84 西、南、东、北四个坐标，且位于 UTM 覆盖范围内。")
    return tuple(value)


def _period(start, end):
    try:
        a, b = date.fromisoformat(start), date.fromisoformat(end)
    except (TypeError, ValueError) as exc:
        raise ValueError("日期请使用 YYYY-MM-DD。") from exc
    if not date(2017, 1, 1) <= a <= b or (b - a).days > 366:
        raise ValueError("每期检索需从 2017 年起，且最长一年。")
    return a.isoformat(), b.isoformat()


def _valid_href(href):
    if type(href) is not str or not href.startswith(f"https://{ASSET_HOST}/") or not _TIFF_PATH.fullmatch(urlsplit(href).path):
        return False
    parsed = urlsplit(href)
    return not (parsed.query or parsed.fragment or re.search(r"[\x00-\x20\\]", href))


def _scene(item):
    try:
        ident, props = item["id"], item["properties"]
        if item["collection"] != COLLECTION or not _SCENE_ID.fullmatch(ident):
            raise ValueError
        timestamp, cloud = props["datetime"], props["eo:cloud_cover"]
        if datetime.fromisoformat(timestamp).utcoffset() is None or not _finite(cloud) or not 0 <= cloud <= 100:
            raise ValueError
        epsg = props.get("proj:epsg") or int(props.get("proj:code", "").removeprefix("EPSG:"))
        if epsg not in range(32601, 32661) and epsg not in range(32701, 32761):
            raise ValueError
        result = {}
        for band, (key, resolution) in BANDS.items():
            row = item["assets"][key]
            href, raster = row["href"], row["raster:bands"][0]
            if not _valid_href(href) or f"/{ident}/" not in href or not href.endswith(f"/{band}.tif"):
                raise ValueError
            nodata = raster["nodata"]
            scale, offset = (1, 0) if band == "SCL" else (raster["scale"], raster["offset"])
            if (raster["spatial_resolution"] != resolution or not all(map(_finite, (nodata, scale, offset)))
                    or scale <= 0):
                raise ValueError
            result[band] = Asset(href, resolution, nodata, scale, offset)
        try:
            box = bounds(item.get("bbox"))
        except ValueError:
            box = None  # Optional display evidence; never substitutes for the analysis grid.
        return Scene(ident, timestamp, cloud, epsg, result, box)
    except (KeyError, TypeError, ValueError, IndexError, AttributeError) as exc:
        raise ValueError("STAC 场景缺少受支持的 COG、投影或标定元数据。") from exc


def search_imagery(bbox, start, end, max_cloud=30, *, limit=8):
    """Return matching Sentinel-2 scenes, ordered by catalog tile cloud cover."""
    bbox = bounds(bbox)
    start, end = _period(start, end)
    if not _finite(max_cloud) or not 0 <= max_cloud <= 100 or type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("云量上限需为 0–100，候选数需为 1–20。")
    endpoint = CATALOG + "/search"
    url = endpoint + "?" + urlencode({"collections": COLLECTION, "bbox": ",".join(map(str, bbox)),
                                      "datetime": f"{start}T00:00:00Z/{end}T23:59:59.999Z", "limit": 20,
                                      "query": json.dumps({"eo:cloud_cover": {"lte": max_cloud}}),
                                      "sortby": "+properties.eo:cloud_cover"})
    found, seen = {}, set()
    for _ in range(4):
        if not url.startswith(endpoint + "?") or url in seen:
            break
        seen.add(url)
        page = _json(url)
        for item in page.get("features", []):
            try:
                scene = _scene(item)
            except ValueError:
                continue
            if scene.cloud <= max_cloud and start <= scene.datetime[:10] <= end:
                found[scene.id] = scene
        if len(found) >= limit:
            break
        url = next((row["href"] for row in page.get("links", ())
                    if row.get("rel") == "next" and row.get("method", "GET") == "GET"), "")
    return sorted(found.values(), key=lambda row: (row.cloud, row.datetime, row.id))[:limit]


def inspect_imagery(scene_id):
    """Inspect the STAC item without reading the imagery pixels."""
    if type(scene_id) is not str or not _SCENE_ID.fullmatch(scene_id):
        raise ValueError("请提供 Earth Search Sentinel-2 Collection 1 场景编号。")
    scene = _scene(_json(f"{CATALOG}/collections/{COLLECTION}/items/{scene_id}"))
    if scene.id != scene_id:
        raise ValueError("公开目录返回了其他场景。")
    return scene


def _assets(scene, names, source_dir=None):
    if not names or len(names) != len(set(names)) or set(names) - BANDS.keys():
        raise ValueError("请指定受支持且互不重复的 Sentinel-2 波段。")
    assets = {}
    for name in names:
        asset = scene.bands[name]
        if not _valid_href(asset.href):
            raise ValueError("COG 资产地址无效。")
        row = asdict(asset)
        if source_dir is not None:
            path = (Path(source_dir) / scene.id / f"{name}.tif").resolve(strict=True)
            if not path.is_file():
                raise ValueError(f"本机下载目录缺少 {scene.id}/{name}.tif。")
            row["local"] = str(path)
        assets[name] = row
    return assets


@contextmanager
def _staged(output):
    output = Path(output).absolute()
    if output.exists() or output.is_symlink():
        raise ValueError("输出位置已存在，请选择新位置。")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".imagery-", dir=output.parent) as temporary:
        stage = Path(temporary) / output.name
        yield stage
        if output.exists() or output.is_symlink():
            raise ValueError("输出位置已被占用。")
        stage.rename(output)


def download_bands(scene, bands, output):
    """Retrieve only named full-scene COGs. Publish the set after all transfers succeed."""
    assets = _assets(scene, bands)
    with _staged(output) as stage:
        stage.mkdir()
        for name, asset in assets.items():
            with _open(asset["href"]) as response, (stage / f"{name}.tif").open("xb") as target:
                size = int(response.headers.get("Content-Length", "0"))
                if not 0 < size <= 512 * 1024 * 1024:
                    raise ValueError("完整波段资产的大小不可用或超出限制。")
                remaining = size
                while remaining:
                    block = response.read(min(remaining, 1024 * 1024))
                    if not block:
                        raise OSError("波段下载中断。")
                    target.write(block)
                    remaining -= len(block)
    return [str(Path(output).absolute() / f"{name}.tif") for name in assets]


def read_cog_subset(scene, band, bbox, output, *, qgis_root=None, source_dir=None):
    """Read a single raw band over an AOI, retaining its radiometric metadata."""
    assets = _assets(scene, (band,), source_dir)
    with _staged(output) as stage:
        imagery_request({"operation": "subset", "assets": assets, "bbox": bounds(bbox), "epsg": scene.epsg,
                         "output": str(stage)}, qgis_root, timeout=120)
    return str(Path(output).absolute())


def prepare_imagery(scenes, bbox, output, *, resolution=10, qgis_root=None, source_dir=None, qgis_project=False):
    """Prepare one or two scenes as reflectance, RGB, quality masks, indices and paired differences."""
    if len(scenes) not in (1, 2) or len({row.id for row in scenes}) != len(scenes):
        raise ValueError("请选择一个场景或两个不同日期的场景。")
    scenes = sorted(scenes, key=lambda row: row.datetime)
    if len(scenes) == 2 and scenes[0].datetime[:10] == scenes[1].datetime[:10]:
        raise ValueError("变化比较需要两个不同日期的场景。")
    if type(resolution) is not int or resolution not in (10, 20):
        raise ValueError("目标分辨率支持 10 米或 20 米。")
    bbox = bounds(bbox)
    sources = [{**asdict(scene), "bands": _assets(scene, tuple(BANDS), source_dir)} for scene in scenes]
    with _staged(output) as stage:
        stage.mkdir()
        report = imagery_request({"operation": "prepare", "scenes": sources, "bbox": bbox, "resolution": resolution,
                                  "output": str(stage)}, qgis_root, timeout=360)
        if qgis_project:
            load_to_qgis(stage, stage / "imagery.qgz", qgis_root=qgis_root)
        (stage / "imagery.json").write_text(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
                                            encoding="utf-8")
    return report


def load_to_qgis(directory, output, *, qgis_root=None):
    """Load prepared GeoTIFFs with PyQGIS and save a new project."""
    directory, output = Path(directory).resolve(strict=True), Path(output).absolute()
    paths = sorted(path for path in directory.glob("*.tif") if path.is_file() and path.resolve() == path)
    if not 1 <= len(paths) <= 32 or output.suffix.lower() != ".qgz" or output.exists():
        raise ValueError("请选择包含影像成果的本机目录和一个新的 .qgz 工程位置。")
    imagery_request({"operation": "project", "layers": [str(path) for path in paths], "output": str(output)},
                    qgis_root, timeout=60, pyqgis=True)
    return str(output)
