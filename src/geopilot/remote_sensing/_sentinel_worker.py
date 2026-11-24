"""Isolated GDAL worker for the prepared local Sentinel parcel core."""

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sys

_DLL = os.add_dll_directory(sys.argv[1]) if __name__ == "__main__" and os.name == "nt" and sys.argv[1:] and sys.argv[1] else None

import numpy as np
from osgeo import gdal, ogr

from ._runtime import RasterProcessingError
from ._worker import EPSILON, FLOAT_NODATA, _band_settings, _class_values, _grid, _open, _output, _read_band, _same_grid, _windows

SCL_EXCLUDED = (0, 1, 3, 8, 9, 10)


def _require(condition, message):
    if not condition:
        raise RasterProcessingError(message)


def _valid_pair_date(dataset, label):
    date = dataset.GetMetadataItem("ACQUISITION_UTC")
    product = dataset.GetMetadataItem("PRODUCT_ID")
    _require(isinstance(date, str) and len(date) <= 50 and "T" in date,
             f"{label} needs ACQUISITION_UTC from the local product metadata")
    try:
        parsed = datetime.fromisoformat(date.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RasterProcessingError(f"{label} ACQUISITION_UTC is not a valid acquisition timestamp") from exc
    _require(parsed.utcoffset() is not None, f"{label} acquisition timestamp needs a timezone")
    _require(isinstance(product, str) and 0 < len(product.strip()) <= 128
             and product.strip() == product and all(ord(c) >= 32 for c in product),
             f"{label} needs a stable PRODUCT_ID from the local product metadata")
    return parsed.astimezone(timezone.utc), product


def _reference_grid(grid):
    _, _, transform, crs = grid
    _require(crs.IsProjected() and abs(crs.GetLinearUnits() - 1.0) < 1e-12,
             "NDVI parcel analysis requires a projected metre CRS")
    _require(transform[1] > 0 and transform[5] < 0 and transform[2] == transform[4] == 0,
             "NDVI parcel analysis requires a north-up unrotated raster grid")


def _same_crs(one, other):
    return (one is not None and other is not None and one.IsSame(other)
            and one.GetDataAxisToSRSAxisMapping() == other.GetDataAxisToSRSAxisMapping())


def _band(dataset, index, label):
    handle, values = _band_settings(dataset, index)
    _require(handle.GetDescription().strip().upper() == label,
             f"Band {index} is not verified as {label}; export its band description")
    _require(gdal.GetDataTypeName(handle.DataType).startswith("Float") or handle.GetScale() is not None,
             f"Integer band {index} ({label}) lacks a declared reflectance scale")
    nodata = handle.GetNoDataValue()
    if isinstance(nodata, float) and not math.isfinite(nodata):
        nodata = str(nodata)
    return handle, {**values, "label": label, "nodata": nodata, "data_type": gdal.GetDataTypeName(handle.DataType)}


def _scl_ratio(scl, grid):
    sw, sh, st, scrs = _grid(scl)
    w, h, t, crs = grid
    _require(_same_crs(scrs, crs), "SCL and reflectance CRS must match")
    for ratio in (1, 2):
        expected = (t[0], t[1] * ratio, 0.0, t[3], 0.0, t[5] * ratio)
        if (sw * ratio, sh * ratio) == (w, h) and st == expected:
            return ratio
    raise RasterProcessingError(
        "SCL grid must match the reflectance grid or be an exactly aligned 2x coarser grid covering the same extent"
    )


def _scene(dataset, scl, grid, indices, role):
    date, product = _valid_pair_date(dataset, f"{role} reflectance")
    _require((date, product) == _valid_pair_date(scl, f"{role} SCL"),
             f"{role} SCL acquisition date or product ID does not match its reflectance image")
    _require(scl.RasterCount == 1, f"{role} SCL must have one categorical band")
    qa = scl.GetRasterBand(1)
    _require(qa.DataType == gdal.GDT_Byte and qa.GetDescription().strip().upper() == "SCL",
             f"{role} SCL must be a Byte band with the SCL band description")
    ratio = _scl_ratio(scl, grid)
    red, red_info = _band(dataset, indices[0], "B04")
    nir, nir_info = _band(dataset, indices[1], "B08")
    return (red, red_info, nir, nir_info, qa, ratio), date, {
        "product_id": product, "acquired_at": date.isoformat().replace("+00:00", "Z"),
        "date_provenance": "GeoTIFF:ACQUISITION_UTC",
        "red": red_info, "nir": nir_info,
        "scl": {"band": 1, "ratio_to_reflectance": ratio, "resampling": "nearest" if ratio == 2 else "none",
                "width": scl.RasterXSize, "height": scl.RasterYSize, "affine": list(scl.GetGeoTransform()),
                "nodata": qa.GetNoDataValue()},
    }


@contextmanager
def _polygons(path, label, crs, id_field=None):
    dataset = gdal.OpenEx(path, gdal.OF_VECTOR | gdal.OF_READONLY, allowed_drivers=["GPKG"])
    _require(dataset is not None, f"{label} must be a readable local GeoPackage")
    try:
        _require(dataset.GetLayerCount() == 1, f"{label} GeoPackage must contain exactly one feature layer")
        layer = dataset.GetLayer()
        _require(ogr.GT_Flatten(layer.GetGeomType()) in (ogr.wkbPolygon, ogr.wkbMultiPolygon)
                 and _same_crs(layer.GetSpatialRef(), crs), f"{label} needs polygon geometry on the reflectance CRS")
        if id_field is not None:
            definition = layer.GetLayerDefn()
            index = definition.GetFieldIndex(id_field)
            field = definition.GetFieldDefn(index) if index >= 0 else None
            _require(field is not None and field.GetName() == id_field
                     and field.GetType() in (ogr.OFTString, ogr.OFTInteger, ogr.OFTInteger64),
                     f"Parcels need an existing string or integer ID field: {id_field!r}")
        yield layer
    finally:
        layer = None
        dataset.Close()


def _bounds(grid):
    w, h, (x, px, _, y, _, py), _ = grid
    return x, x + w * px, y + h * py, y


def _inside(bounds, outer):
    return outer[0] <= bounds[0] and bounds[1] <= outer[1] and outer[2] <= bounds[2] and bounds[3] <= outer[3]


def _review(stack, sources, config):
    a, b, scl_a, scl_b = (stack.enter_context(_open(sources[role]))
                         for role in ("a_reflectance", "b_reflectance", "a_scl", "b_scl"))
    grid = _same_grid(a, b)
    _reference_grid(grid)
    w, h, transform, crs = grid
    first, date_a, a_info = _scene(a, scl_a, grid, config["bands"]["a"], "Scene A")
    second, date_b, b_info = _scene(b, scl_b, grid, config["bands"]["b"], "Scene B")
    _require(date_a < date_b and a_info["product_id"] != b_info["product_id"],
             "Scene A must be older than scene B and the two products must be distinct")
    study = stack.enter_context(_polygons(sources["study_area"], "Study area", crs))
    parcels = stack.enter_context(_polygons(sources["parcels"], "Parcels", crs, config["parcel_id_field"]))
    _require(study.GetFeatureCount() > 0 and parcels.GetFeatureCount() > 0, "Study area and parcels must not be empty")
    extent = study.GetExtent()
    _require(extent and _inside(extent, _bounds(grid)), "Study area must be fully covered by the shared reflectance grid")
    auth, code = crs.GetAuthorityName(None), crs.GetAuthorityCode(None)
    metadata = {
        "schema_version": 1,
        "grid": {"width": w, "height": h, "affine": list(transform), "crs": f"{auth}:{code}" if auth and code else None},
        "scenes": {"a": a_info, "b": b_info},
        "parcel_id_field": config["parcel_id_field"], "parcel_features": parcels.GetFeatureCount(),
        "study_area_extent": [extent[0], extent[2], extent[1], extent[3]],
        "threshold": config["threshold"], "low_coverage_below": config["low_coverage_below"],
        "mask_policy": {"excluded_scl": list(SCL_EXCLUDED), "spectral_nodata": True,
                        "exclude_negative_reflectance": True, "denominator_epsilon": EPSILON},
        "pixel_selection": "centers in parcel intersected with study area",
        "difference": "B_minus_A",
    }
    return grid, (first, second), (study, parcels), metadata


def _window_scl(band, ratio, window):
    x, y, w, h = window
    x0, y0 = x // ratio, y // ratio
    x1, y1 = (x + w - 1) // ratio + 1, (y + h - 1) // ratio + 1
    raw, valid = _read_band(band, (x0, y0, x1 - x0, y1 - y0))
    _require(not np.any(valid & (raw > 11)), "SCL contains unsupported valid class codes")
    usable = valid & ~np.isin(raw, SCL_EXCLUDED)
    if ratio == 1:
        return usable
    return usable[np.ix_(np.arange(y, y + h) // ratio - y0, np.arange(x, x + w) // ratio - x0)]


def _ndvi(scene, window):
    red, r_settings, nir, n_settings, scl, ratio = scene
    raw_r, valid_r = _read_band(red, window)
    raw_n, valid_n = _read_band(nir, window)
    with np.errstate(over="ignore", invalid="ignore", divide="ignore", under="ignore"):
        rv = raw_r.astype(np.float64) * r_settings["scale"] + r_settings["offset"]
        nv = raw_n.astype(np.float64) * n_settings["scale"] + n_settings["offset"]
        denominator = rv + nv
        valid = (valid_r & valid_n & _window_scl(scl, ratio, window) & np.isfinite(rv) & np.isfinite(nv)
                 & np.isfinite(denominator) & (rv >= 0) & (nv >= 0) & (denominator > EPSILON))
        data = np.zeros(rv.shape, dtype=np.float64)
        np.divide(nv - rv, denominator, out=data, where=valid)
    return data, valid


def _features(layer, label, id_field=None):
    result = {}
    layer.ResetReading()
    for row in layer:
        geom = row.GetGeometryRef()
        _require(geom is not None and not geom.IsEmpty() and geom.IsValid() and geom.Area() > 0,
                 f"{label} contains an invalid or empty polygon")
        raw = row.GetField(id_field) if id_field is not None else row.GetFID()
        key = str(raw) if raw is not None else ""
        _require(bool(key.strip()) and key not in result, f"{label} must have unique, nonempty feature IDs")
        result[key] = (geom.GetEnvelope(), geom.Clone())
    return result


def _overlaps(a, b):
    return (a[0] < b[1] and b[0] < a[1] and a[2] < b[3] and b[2] < a[3])


def _window_grid(grid, window):
    _, _, (x, px, _, y, _, py), crs = grid
    col, row, w, h = window
    return w, h, (x + col * px, px, 0, y + row * py, 0, py), crs


def _polygon_mask(polygons, grid):
    w, h, t, crs = grid
    if not polygons:
        return np.zeros((h, w), dtype=bool)
    vectors = ogr.GetDriverByName("Memory").CreateDataSource("")
    layer = vectors.CreateLayer("geometry", crs, geom_type=ogr.wkbUnknown)
    for geom in polygons:
        feature = ogr.Feature(layer.GetLayerDefn())
        feature.SetGeometry(geom)
        layer.CreateFeature(feature)
    raster = gdal.GetDriverByName("MEM").Create("", w, h, 1, gdal.GDT_Byte)
    raster.SetSpatialRef(crs)
    raster.SetGeoTransform(t)
    gdal.RasterizeLayer(raster, [1], layer, burn_values=[1])
    return raster.ReadAsArray() != 0


class _Totals:
    def __init__(self):
        self.total = self.a_valid = self.b_valid = self.joint = 0
        self.a_sum = self.b_sum = self.delta_sum = 0.0
        self.decrease = self.stable = self.increase = 0

    def add(self, zone, data_a, valid_a, data_b, valid_b, delta, classes):
        common = zone & valid_a & valid_b
        self.total += int(np.count_nonzero(zone))
        self.a_valid += int(np.count_nonzero(zone & valid_a))
        self.b_valid += int(np.count_nonzero(zone & valid_b))
        self.joint += int(np.count_nonzero(common))
        self.a_sum += float(data_a[common].sum())
        self.b_sum += float(data_b[common].sum())
        self.delta_sum += float(delta[common].sum())
        self.decrease += int(np.count_nonzero(common & (classes == -1)))
        self.stable += int(np.count_nonzero(common & (classes == 0)))
        self.increase += int(np.count_nonzero(common & (classes == 1)))

    def report(self, cutoff=None):
        _require(self.decrease + self.stable + self.increase == self.joint
                 and self.joint <= min(self.a_valid, self.b_valid) <= max(self.a_valid, self.b_valid) <= self.total,
                 "Zonal NDVI counts failed reconciliation")
        coverage = self.joint / self.total if self.total else None
        if self.joint:
            means = (self.a_sum / self.joint, self.b_sum / self.joint, self.delta_sum / self.joint)
        else:
            means = (None, None, None)
        output = {
            "status": "ok" if self.joint else ("no_valid_overlap" if self.total else "no_grid_support"),
            "total": self.total, "a_valid": self.a_valid, "b_valid": self.b_valid,
            "joint_valid": self.joint, "unknown": self.total - self.joint, "coverage": coverage,
            "mean_a_paired": means[0], "mean_b_paired": means[1], "mean_delta": means[2],
            "class_counts": {"decrease": self.decrease, "stable": self.stable, "increase": self.increase},
        }
        if cutoff is not None:
            output["low_coverage"] = (coverage < cutoff) if coverage is not None else None
        return output


def _run(grid, scenes, layers, config, output):
    study, parcels = layers
    aoi_rows = _features(study, "Study area")
    parcel_rows = _features(parcels, "Parcels", config["parcel_id_field"])
    totals = {key: _Totals() for key in sorted(parcel_rows)}
    aoi_totals = _Totals()
    with _output(str(output / "ndvi_delta.tif"), grid, "sentinel_parcel_ndvi_difference") as raster:
        band = raster.GetRasterBand(1)
        band.Fill(FLOAT_NODATA)
        raster.SetMetadataItem("GEOPILOT_DIFFERENCE", "B_minus_A")
        for window in _windows(grid):
            patch = _window_grid(grid, window)
            bounds = _bounds(patch)
            relevant = [geom for envelope, geom in aoi_rows.values() if _overlaps(envelope, bounds)]
            if not relevant:
                continue
            mask = _polygon_mask(relevant, patch)
            if not mask.any():
                continue
            data_a, valid_a = _ndvi(scenes[0], window)
            data_b, valid_b = _ndvi(scenes[1], window)
            common = mask & valid_a & valid_b
            delta = np.full(mask.shape, FLOAT_NODATA, dtype=np.float64)
            np.subtract(data_b, data_a, out=delta, where=common)
            classes = _class_values(delta, common, config["threshold"])
            band.WriteArray(delta, *window[:2])
            aoi_totals.add(mask, data_a, valid_a, data_b, valid_b, delta, classes)
            for key, (envelope, geom) in parcel_rows.items():
                if _overlaps(envelope, bounds):
                    zone = mask & _polygon_mask([geom], patch)
                    totals[key].add(zone, data_a, valid_a, data_b, valid_b, delta, classes)
        band = None
    _require(aoi_totals.total > 0, "No shared-grid pixel centers fall in the study area")
    report = {
        "schema_version": 1, "aoi": aoi_totals.report(),
        "parcels": {key: total.report(config["low_coverage_below"]) for key, total in totals.items()},
        "outside_aoi": grid[0] * grid[1] - aoi_totals.total,
        "warnings": [
            "Low or absent paired coverage limits interpretation. Unknown pixels do not represent zero change.",
            "NDVI difference does not establish land-use change.",
            "Overlapping parcels are summarized independently and their counts need not sum to the study area.",
        ],
    }
    with (output / "parcel_statistics.json").open("x", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")


def _main():
    gdal.UseExceptions()
    ogr.UseExceptions()
    try:
        request = json.load(sys.stdin)
        with ExitStack() as stack:
            grid, scenes, layers, metadata = _review(stack, request["sources"], request["config"])
            if request["mode"] == "run":
                _run(grid, scenes, layers, request["config"], Path(request["output"]))
        response = {"success": True, "review": metadata}
    except (OSError, ValueError, RuntimeError) as exc:
        response = {"success": False, "error": str(exc)}
    print(json.dumps(response, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    _main()
