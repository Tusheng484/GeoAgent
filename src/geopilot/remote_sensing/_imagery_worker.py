"""GDAL AOI preparation and PyQGIS project assembly in the installed runtime."""

from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import sys


def _grid(bbox, epsg, resolution):
    from osgeo import ogr, osr
    from geopilot.tools.imagery import MAX_PIXELS

    geographic = osr.SpatialReference()
    geographic.ImportFromEPSG(4326)
    geographic.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    projected = osr.SpatialReference()
    projected.ImportFromEPSG(epsg)
    xmin, ymin, xmax, ymax = bbox
    ring = ogr.Geometry(ogr.wkbLinearRing)
    corners = [(xmin, ymin), (xmax, ymin), (xmax, ymax), (xmin, ymax)]
    for (x1, y1), (x2, y2) in zip(corners, corners[1:] + corners[:1]):
        for step in range(20):
            ring.AddPoint_2D(x1 + (x2 - x1) * step / 20, y1 + (y2 - y1) * step / 20)
    ring.CloseRings()
    polygon = ogr.Geometry(ogr.wkbPolygon)
    polygon.AddGeometry(ring)
    if polygon.Transform(osr.CoordinateTransformation(geographic, projected)) != 0:
        raise ValueError("无法把研究区转换到影像投影。")
    left, right, bottom, top = polygon.GetEnvelope()
    if not all(map(math.isfinite, (left, right, bottom, top))):
        raise ValueError("研究区超出目标投影范围。")
    x, y = math.floor(left / resolution) * resolution, math.ceil(top / resolution) * resolution
    w, h = math.ceil((right - x) / resolution), math.ceil((y - bottom) / resolution)
    if not 0 < w * h <= MAX_PIXELS:
        raise ValueError(f"研究区在目标分辨率上超过 {MAX_PIXELS:,} 像元，请缩小范围或改用 20 米。")
    return (w, h, (x, resolution, 0, y, 0, -resolution), projected), polygon


def _read(asset, grid, *, expected_epsg):
    import numpy as np
    from osgeo import gdal
    from ._worker import FLOAT_NODATA, _grid as source_grid, _open

    width, height, (x, dx, _, y, _, dy), crs = grid
    path = asset.get("local") or "/vsicurl/" + asset["href"]
    with _open(path) as source:
        _, _, affine, source_crs = source_grid(source)
        resolution = asset["resolution"]
        if (source.RasterCount != 1 or affine[1:3] != (resolution, 0) or affine[4:] != (0, -resolution)
                or source_crs.GetAuthorityName(None) != "EPSG"
                or source_crs.GetAuthorityCode(None) != str(expected_epsg)):
            raise ValueError("COG 的波段数、分辨率或 CRS 与 STAC 不一致。")
        band = source.GetRasterBand(1)
        for stored, expected in ((band.GetNoDataValue(), asset["nodata"]), (band.GetScale(), asset["scale"]),
                                 (band.GetOffset(), asset["offset"])):
            if stored is not None and not math.isclose(stored, expected, rel_tol=1e-7, abs_tol=1e-9):
                raise ValueError("GeoTIFF 标定或 NoData 与 STAC 不一致。")
        band = None
        with gdal.Warp("", source, format="MEM", dstSRS=crs.ExportToWkt(),
                       outputBounds=(x, y + height * dy, x + width * dx, y), width=width, height=height,
                       outputType=gdal.GDT_Float32, srcNodata=asset["nodata"], dstNodata=FLOAT_NODATA,
                       overviewLevel="NONE", resampleAlg="near", errorThreshold=0) as patch:
            pixels = patch.ReadAsArray()
    return pixels, np.isfinite(pixels) & (pixels != FLOAT_NODATA)


def _write(path, grid, arrays, labels, *, metadata=None, rgb=False, encoding=None):
    from osgeo import gdal
    from ._worker import FLOAT_NODATA

    width, height, transform, crs = grid
    kind, nodata = (gdal.GDT_Byte, 0) if rgb else (gdal.GDT_Float32, FLOAT_NODATA)
    options = ["TILED=YES", "COMPRESS=DEFLATE"] + (["PHOTOMETRIC=RGB"] if rgb else [])
    with gdal.GetDriverByName("GTiff").Create(str(path), width, height, len(arrays), kind, options=options) as ds:
        ds.SetGeoTransform(transform)
        ds.SetSpatialRef(crs)
        if metadata:
            ds.SetMetadata(metadata)
        for n, (values, label) in enumerate(zip(arrays, labels, strict=True), 1):
            band = ds.GetRasterBand(n)
            band.SetDescription(label)
            band.SetNoDataValue(nodata)
            if encoding is not None:
                band.SetScale(encoding["scale"])
                band.SetOffset(encoding["offset"])
            band.WriteArray(values)
            band = None


def _ratio(first, second):
    import numpy as np
    from ._worker import EPSILON, FLOAT_NODATA

    denominator = first + second
    valid = (first >= 0) & (second >= 0) & (denominator > EPSILON)
    result = np.full(first.shape, FLOAT_NODATA, dtype=np.float32)
    np.divide(first - second, denominator, out=result, where=valid)
    return result, valid


def _prepare(request):
    import numpy as np
    from ._sentinel_worker import _polygon_mask
    from ._worker import FLOAT_NODATA
    from geopilot.tools.imagery import COLLECTION, INDEX_BANDS

    scenes, output = request["scenes"], Path(request["output"])
    grid, polygon = _grid(request["bbox"], scenes[0]["epsg"], request["resolution"])
    inside = _polygon_mask([polygon], grid)
    total = int(inside.sum())
    if not total:
        raise ValueError("研究区内没有目标网格像元中心。")
    files, dates, results = [], [], []

    def write(name, arrays, labels, **kwargs):
        files.append(name + ".tif")
        _write(output / files[-1], grid, arrays, labels, **kwargs)

    for period, scene in zip(("a", "b"), scenes):
        bands = scene["bands"]
        scl, valid = _read(bands["SCL"], grid, expected_epsg=scene["epsg"])
        observed = inside & valid
        clear = observed & np.isin(scl, (4, 5, 6))
        if not observed.any():
            raise ValueError(f"场景 {scene['id']} 在研究区内没有 SCL 覆盖，请选择其他场景。")
        metadata = {"ACQUISITION_UTC": scene["datetime"], "PRODUCT_ID": scene["id"]}
        write(f"{period}_scl", [np.where(observed, scl, FLOAT_NODATA)], ["SCL"], metadata=metadata)
        spectral = {}
        for label, asset in bands.items():
            if label == "SCL":
                continue
            dn, present = _read(asset, grid, expected_epsg=scene["epsg"])
            reflectance = dn * asset["scale"] + asset["offset"]
            spectral[label] = np.where(clear & present & np.isfinite(reflectance), reflectance, FLOAT_NODATA)
        write(f"{period}_reflectance", list(spectral.values()), list(spectral), metadata=metadata)
        for name, rgb_bands in (("true_color", ("B04", "B03", "B02")), ("false_color", ("B08", "B04", "B03"))):
            valid = np.logical_and.reduce([spectral[band] != FLOAT_NODATA for band in rgb_bands])
            rgb = [np.where(valid, 1 + np.rint(np.clip(spectral[band] / 0.3, 0, 1) * 254), 0)
                   .astype(np.uint8) for band in rgb_bands]
            write(f"{period}_{name}", rgb, rgb_bands, rgb=True, metadata=metadata)
        indices = {name: _ratio(spectral[first], spectral[second]) for name, (first, second) in INDEX_BANDS.items()}
        for name, (values, _) in indices.items():
            write(f"{period}_{name}", [values], [name.upper()], metadata=metadata)
        results.append(indices)
        dates.append({"scene": scene["id"], "datetime": scene["datetime"], "tile_cloud_percent": scene["cloud"],
                      "covered_scl_pixels": int(observed.sum()), "clear_scl_pixels": int(clear.sum()),
                      "valid_index_pixels": {name: int(valid.sum()) for name, (_, valid) in indices.items()},
                      "bands": bands})
    changes = {}
    if len(results) == 2:
        for name in INDEX_BANDS:
            (a, valid_a), (b, valid_b) = (date[name] for date in results)
            common = valid_a & valid_b
            delta = np.full(a.shape, FLOAT_NODATA, dtype=np.float32)
            np.subtract(b, a, out=delta, where=common)
            write(f"delta_{name}", [delta], [f"{name.upper()} B-A"], metadata={"DIFFERENCE": "B_minus_A"})
            count = int(common.sum())
            changes[name] = {"status": "ok" if count else "no_valid_overlap", "paired_pixels": count,
                             "paired_fraction": count / total, "unknown_pixels": total - count,
                             "mean_b_minus_a": float(delta[common].mean(dtype=np.float64)) if count else None}
    return {"schema_version": 1, "collection": COLLECTION, "bbox_wgs84": request["bbox"], "aoi_pixels": total,
            "grid": {"epsg": scenes[0]["epsg"], "width": grid[0], "height": grid[1], "affine": grid[2]},
            "clear_scl_classes": [4, 5, 6], "resampling": "nearest", "reflectance": "DN * scale + offset",
            "index_validity": "nonnegative reflectance and denominator greater than 1e-8",
            "scenes": dates, "changes": changes, "files": files}


def _raster(request):
    import numpy as np
    from osgeo import gdal, ogr
    from ._sentinel_worker import _polygon_mask
    from ._worker import FLOAT_NODATA

    with gdal.ExceptionMgr(), ogr.ExceptionMgr(), gdal.config_options({
        "PROJ_NETWORK": "OFF", "GDAL_PAM_ENABLED": "NO", "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
        "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif", "GDAL_HTTP_TIMEOUT": "20", "GDAL_HTTP_MAX_RETRY": "2",
        "GDAL_HTTP_RETRY_DELAY": "1", "GDAL_HTTP_USE_CAPI_STORE": "YES",
    }):
        if request["operation"] == "prepare":
            return _prepare(request)
        band, asset = next(iter(request["assets"].items()))
        grid, polygon = _grid(request["bbox"], request["epsg"], asset["resolution"])
        data, valid = _read(asset, grid, expected_epsg=request["epsg"])
        valid &= _polygon_mask([polygon], grid)
        if not valid.any():
            raise ValueError("该波段在研究区内没有有效数据。")
        _write(request["output"], grid, [np.where(valid, data, FLOAT_NODATA)], [band], encoding=asset)
        return {}


def _project(request):
    from qgis.core import Qgis, QgsApplication, QgsCoordinateReferenceSystem, QgsProject, QgsRasterLayer, QgsVectorLayer

    if prefix := os.environ.get("QGIS_PREFIX_PATH"):
        QgsApplication.setPrefixPath(prefix, True)
    app = QgsApplication([], False)
    app.initQgis()
    project = QgsProject.instance()
    try:
        for entry in request["layers"]:
            path = Path(entry if isinstance(entry, str) else entry["path"])
            label = path.stem if isinstance(entry, str) else entry["label"]
            if request.get("uploaded"):
                from osgeo import gdal

                driver, mode = {".gpkg": ("GPKG", gdal.OF_VECTOR), ".geojson": ("GeoJSON", gdal.OF_VECTOR),
                                ".tif": ("GTiff", gdal.OF_RASTER), ".tiff": ("GTiff", gdal.OF_RASTER)}[path.suffix.lower()]
                with gdal.ExceptionMgr(), gdal.config_options({"GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR"}), \
                        gdal.OpenEx(str(path), mode | gdal.OF_READONLY, allowed_drivers=[driver]) as source:
                    if mode == gdal.OF_VECTOR and source.GetLayerCount() != 1:
                        raise ValueError(f"请将 {label} 导出为单图层空间数据。")
            if path.suffix.lower() in {".tif", ".tiff"}:
                layers = [QgsRasterLayer(str(path), label, "gdal")]
            elif path.suffix.lower() == ".gpkg":
                layers = [QgsVectorLayer(str(path) + "|layerid=0", label, "ogr")]
            else:
                layers = [QgsVectorLayer(str(path), label, "ogr")]
            for layer in layers:
                if not layer.isValid() or not layer.crs().isValid():
                    raise ValueError(f"无法识别 {label} 的数据格式或 CRS。")
                project.addMapLayer(layer)
                if request.get("uploaded") is not True:
                    project.layerTreeRoot().findLayer(layer.id()).setItemVisibilityChecked(path.stem == "a_true_color")
            if project.count() > 30:
                raise ValueError("一次最多导入 30 个图层。")
        layers = list(project.mapLayers().values())
        if not layers:
            raise ValueError("没有可加载的空间图层。")
        first = next((layer for layer in layers if layer.crs().mapUnits() == Qgis.DistanceUnit.Meters
                      and layer.crs().authid().startswith("EPSG:")), layers[0])
        crs = first.crs()
        if crs.mapUnits() != Qgis.DistanceUnit.Meters or not crs.authid().startswith("EPSG:"):
            from qgis.core import QgsCoordinateTransform

            point = QgsCoordinateTransform(crs, QgsCoordinateReferenceSystem("EPSG:4326"), project).transform(first.extent().center())
            if not -80 <= point.y() <= 84:
                raise ValueError("图层位于 UTM 覆盖范围外，请使用已配置米制工程。")
            zone = min(60, max(1, int((point.x() + 180) // 6) + 1))
            crs = QgsCoordinateReferenceSystem(f"EPSG:{(32600 if point.y() >= 0 else 32700) + zone}")
        project.setCrs(crs)
        project.setTitle("GeoPilot · 导入数据" if request.get("uploaded") else "GeoPilot · Sentinel-2 L2A")
        if not project.write(request["output"]):
            raise ValueError("QGIS 工程保存失败。")
        return {"layers": project.count(), "crs": crs.authid()}
    finally:
        project.clear()


def main():
    with ExitStack() as stack:
        if os.name == "nt":
            for directory in sys.argv[1:]:
                stack.enter_context(os.add_dll_directory(directory))
        try:
            request = json.load(sys.stdin)
            result = _project(request) if request["operation"] == "project" else _raster(request)
            response = {"success": True, "result": result}
        except (OSError, RuntimeError, ValueError, ImportError) as exc:
            response = {"success": False, "error": str(exc)}
        print(json.dumps(response, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
