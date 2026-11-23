"""Installed-GDAL numerical worker. No QGIS project or network access."""

from contextlib import ExitStack, contextmanager
import json
import math
import os
from pathlib import Path
import sys

_DLL_DIRECTORY = os.add_dll_directory(sys.argv[1]) if (
    __name__ == "__main__" and os.name == "nt" and len(sys.argv) == 2
) else None

import numpy as np
from osgeo import gdal

from ._runtime import RasterProcessingError

FLOAT_NODATA = -9999.0
CLASS_NODATA = -32768
EPSILON = 1e-8
BLOCK = 256
DIAGNOSTIC_FIELDS = (
    "mask_or_nodata_pixels", "nonfinite_pixels", "negative_reflectance_pixels", "near_zero_denominator_pixels",
)


@contextmanager
def _open(path: str):
    dataset = gdal.OpenEx(path, gdal.OF_RASTER | gdal.OF_READONLY, allowed_drivers=["GTiff"])
    if dataset is None:
        raise RasterProcessingError("Expected a readable GeoTIFF (other drivers are not accepted)")
    try:
        yield dataset
    finally:
        dataset.Close()


def _grid(dataset):
    crs = dataset.GetSpatialRef()
    transform = dataset.GetGeoTransform(can_return_null=True)
    if crs is None or crs.Validate() != 0:
        raise RasterProcessingError("GeoTIFF is missing a valid CRS")
    if transform is None or len(transform) != 6 or not all(math.isfinite(cell) for cell in transform):
        raise RasterProcessingError("GeoTIFF is missing a finite affine geotransform")
    determinant = transform[1] * transform[5] - transform[2] * transform[4]
    if not math.isfinite(determinant) or determinant == 0 or min(dataset.RasterXSize, dataset.RasterYSize) <= 0:
        raise RasterProcessingError("GeoTIFF has an invalid or degenerate affine grid")
    return dataset.RasterXSize, dataset.RasterYSize, tuple(transform), crs


def _same_grid(*datasets):
    width, height, transform, crs = first = _grid(datasets[0])
    for dataset in datasets[1:]:
        other_width, other_height, other_transform, other_crs = _grid(dataset)
        if ((width, height) != (other_width, other_height) or transform != other_transform
                or not crs.IsSame(other_crs)
                or crs.GetDataAxisToSRSAxisMapping() != other_crs.GetDataAxisToSRSAxisMapping()):
            raise RasterProcessingError(
                "All dates and products must use the same grid (dimensions, CRS and exact affine alignment); "
                "align inputs using a documented mask-aware workflow first"
            )
    return first


def _windows(grid):
    width, height, *_ = grid
    for y in range(0, height, BLOCK):
        for x in range(0, width, BLOCK):
            yield x, y, min(BLOCK, width - x), min(BLOCK, height - y)


@contextmanager
def _output(path, grid, product, kind=gdal.GDT_Float64, nodata=FLOAT_NODATA):
    width, height, transform, crs = grid
    dataset = gdal.GetDriverByName("GTiff").Create(
        path, width, height, 1, kind,
        options=["TILED=YES", "BLOCKXSIZE=256", "BLOCKYSIZE=256", "COMPRESS=DEFLATE", "BIGTIFF=IF_SAFER"],
    )
    try:
        dataset.SetGeoTransform(transform)
        dataset.SetSpatialRef(crs)
        dataset.SetMetadataItem("GEOPILOT_PRODUCT", product)
        dataset.GetRasterBand(1).SetNoDataValue(nodata)
        yield dataset
        dataset.FlushCache()
    finally:
        dataset.Close()


def _read_band(band, window):
    data = band.ReadAsArray(*window)
    if data is None or np.iscomplexobj(data):
        raise RasterProcessingError("Expected a real-valued raster band")
    mask = band.GetMaskBand().ReadAsArray(*window) != 0
    nodata = band.GetNoDataValue()
    if nodata is not None:
        mask &= (~np.isnan(data) if math.isnan(nodata) else data != nodata)
    return data, mask


def _band_settings(dataset, index):
    if type(index) is not int or index < 1 or index > dataset.RasterCount:
        raise RasterProcessingError(f"Spectral band {index!r} is not present in the source GeoTIFF")
    band = dataset.GetRasterBand(index)
    if gdal.DataTypeIsComplex(band.DataType) or band.GetColorInterpretation() == gdal.GCI_AlphaBand:
        raise RasterProcessingError(f"Spectral band {index} may not be complex or an alpha mask")
    scale = band.GetScale()
    offset = band.GetOffset()
    scale = 1.0 if scale is None else scale
    offset = 0.0 if offset is None else offset
    if not math.isfinite(scale) or scale <= 0 or not math.isfinite(offset):
        raise RasterProcessingError(f"Spectral band {index} requires finite positive scale and finite offset")
    return band, {"band": index, "scale": scale, "offset": offset}


def _count(mask):
    return int(np.count_nonzero(mask))


def _ndvi(scene, output, parameters):
    grid = _grid(scene)
    red, red_settings = _band_settings(scene, parameters["red_band"])
    nir, nir_settings = _band_settings(scene, parameters["nir_band"])
    counts = {field: 0 for field in ("valid_pixels", *DIAGNOSTIC_FIELDS)}
    with _output(output, grid, "ndvi") as result:
        raster = result.GetRasterBand(1)
        for window in _windows(grid):
            raw_red, mask_red = _read_band(red, window)
            raw_nir, mask_nir = _read_band(nir, window)
            raw_valid = mask_red & mask_nir
            finite = raw_valid & np.isfinite(raw_red) & np.isfinite(raw_nir)
            scaled_red = np.zeros(raw_red.shape, dtype=np.float64)
            scaled_nir = np.zeros(raw_nir.shape, dtype=np.float64)
            with np.errstate(over="ignore", invalid="ignore", under="ignore"):
                np.multiply(raw_red, red_settings["scale"], out=scaled_red, where=finite)
                np.multiply(raw_nir, nir_settings["scale"], out=scaled_nir, where=finite)
                np.add(scaled_red, red_settings["offset"], out=scaled_red, where=finite)
                np.add(scaled_nir, nir_settings["offset"], out=scaled_nir, where=finite)
                denominator = scaled_red + scaled_nir
            finite &= np.isfinite(scaled_red) & np.isfinite(scaled_nir) & np.isfinite(denominator)
            nonnegative = finite & (scaled_red >= 0) & (scaled_nir >= 0)
            usable = nonnegative & (denominator > EPSILON)
            data = np.full(raw_red.shape, FLOAT_NODATA, dtype=np.float64)
            with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
                np.divide(scaled_nir - scaled_red, denominator, out=data, where=usable)
            counts["mask_or_nodata_pixels"] += _count(~raw_valid)
            counts["nonfinite_pixels"] += _count(raw_valid & ~finite)
            counts["negative_reflectance_pixels"] += _count(finite & ~nonnegative)
            counts["near_zero_denominator_pixels"] += _count(nonnegative & ~usable)
            counts["valid_pixels"] += _count(usable)
            raster.WriteArray(data, *window[:2])
        metadata = {**counts, "total_pixels": grid[0] * grid[1], "red": red_settings, "nir": nir_settings,
                    "denominator_epsilon": EPSILON}
        result.SetMetadataItem("GEOPILOT_DIAGNOSTICS", json.dumps(metadata, allow_nan=False))
        del raster


def _product(dataset, expected, kind=gdal.GDT_Float64, nodata=FLOAT_NODATA):
    band = dataset.GetRasterBand(1) if dataset.RasterCount == 1 else None
    if (band is None or band.DataType != kind or band.GetNoDataValue() != nodata
            or dataset.GetMetadataItem("GEOPILOT_PRODUCT") != expected):
        raise RasterProcessingError(f"Expected the single-band GeoPilot {expected} artifact")
    return band


def _pixel_values(band, window, bound):
    data, valid = _read_band(band, window)
    if np.any(valid & (~np.isfinite(data) | (np.abs(data) > bound + 1e-12))):
        raise RasterProcessingError("Raster values are inconsistent with the declared NDVI product")
    return data, valid


def _difference(a, b, output):
    grid = _same_grid(a, b)
    band_a, band_b = _product(a, "ndvi"), _product(b, "ndvi")
    with _output(output, grid, "ndvi_difference") as result:
        band = result.GetRasterBand(1)
        for window in _windows(grid):
            data_a, valid_a = _pixel_values(band_a, window, 1.0)
            data_b, valid_b = _pixel_values(band_b, window, 1.0)
            common = valid_a & valid_b
            delta = np.full(data_a.shape, FLOAT_NODATA, dtype=np.float64)
            np.subtract(data_b, data_a, out=delta, where=common)
            band.WriteArray(delta, *window[:2])
        del band


def _class_values(delta, common, threshold):
    classes = np.full(delta.shape, CLASS_NODATA, dtype=np.int16)
    classes[common] = 0
    classes[common & (delta <= -threshold)] = -1
    classes[common & (delta >= threshold)] = 1
    return classes


def _classify(delta, output, threshold):
    grid = _grid(delta)
    input_band = _product(delta, "ndvi_difference")
    with _output(output, grid, "ndvi_threshold", gdal.GDT_Int16, CLASS_NODATA) as result:
        result.SetMetadataItem("GEOPILOT_CHANGE_THRESHOLD", repr(threshold))
        band = result.GetRasterBand(1)
        for window in _windows(grid):
            values, valid = _pixel_values(input_band, window, 2.0)
            band.WriteArray(_class_values(values, valid, threshold), *window[:2])
        del band


def _read_scene_diagnostics(dataset, valid, total):
    try:
        row = json.loads(dataset.GetMetadataItem("GEOPILOT_DIAGNOSTICS") or "")
        parts = [row[key] for key in DIAGNOSTIC_FIELDS]
        if (any(type(value) is not int or value < 0 for value in parts)
                or type(row["valid_pixels"]) is not int or type(row["total_pixels"]) is not int
                or row["valid_pixels"] != valid or row["total_pixels"] != total or sum(parts) + valid != total):
            raise ValueError("diagnostic counts do not sum to the source grid")
        return row
    except (ValueError, TypeError, KeyError) as exc:
        raise RasterProcessingError(f"Could not verify scene raster diagnostic metadata: {exc}") from exc


_LINEAR_UNITS_METRES = {
    "metre": 1.0,
    "meter": 1.0,
    "kilometre": 1000.0,
    "kilometer": 1000.0,
    "foot": 0.3048,
    "international foot": 0.3048,
    "us survey foot": 1200 / 3937,
}


def _metres_per_projected_axis_unit(crs):
    """Return a length conversion only for recognized two-axis Cartesian CRS units."""
    if not crs.IsProjected():
        return None
    try:
        projected = json.loads(crs.ExportToPROJJSON())
        system = projected["coordinate_system"]
        if projected["type"] != "ProjectedCRS" or system["subtype"] != "Cartesian" or len(system["axis"]) != 2:
            return None
        axes = []
        for axis in system["axis"]:
            raw = axis["unit"]
            name = raw if isinstance(raw, str) else raw["name"]
            factor = _LINEAR_UNITS_METRES.get(name.strip().casefold())
            if factor is None:
                return None
            if not isinstance(raw, str):
                stated = raw["conversion_factor"]
                if (raw["type"] != "LinearUnit" or type(stated) not in (int, float)
                        or not math.isclose(stated, factor, rel_tol=1e-12, abs_tol=0.0)):
                    return None
            axes.append((name, factor))
        if axes[0][1] != axes[1][1] or not math.isclose(crs.GetLinearUnits(), axes[0][1], rel_tol=1e-12):
            return None
        return axes[0]
    except (KeyError, TypeError, ValueError, AttributeError, RuntimeError):
        return None


def _projected_area(crs, affine, total, common, counts):
    projected_unit = _metres_per_projected_axis_unit(crs)
    if projected_unit is None:
        return None
    name, metres = projected_unit
    pixel = abs(affine[1] * affine[5] - affine[2] * affine[4]) * metres**2
    if pixel <= 0 or not math.isfinite(pixel * total):
        return None
    return {
        "meaning": "Projected map-grid footprint in square metres; not ground or terrain surface area.",
        "axis_unit": name, "metres_per_axis_unit": metres, "per_pixel": pixel,
        "total": pixel * total, "common_valid": pixel * common, "unknown": pixel * (total - common),
        "by_class": {key: pixel * count for key, count in counts.items()},
    }


def _stats(a, b, delta, classes, output, threshold):
    grid = _same_grid(a, b, delta, classes)
    width, height, transform, crs = grid
    band_a, band_b = _product(a, "ndvi"), _product(b, "ndvi")
    delta_band = _product(delta, "ndvi_difference")
    class_band = _product(classes, "ndvi_threshold", gdal.GDT_Int16, CLASS_NODATA)
    if classes.GetMetadataItem("GEOPILOT_CHANGE_THRESHOLD") != repr(threshold):
        raise RasterProcessingError("Statistics and class raster must use the same threshold")
    count_a = count_b = count_common = 0
    measured_classes = {name: 0 for name in ("decrease", "stable", "increase")}
    total_pixels = width * height
    for window in _windows(grid):
        values_a, is_valid_a = _pixel_values(band_a, window, 1.0)
        values_b, is_valid_b = _pixel_values(band_b, window, 1.0)
        values_delta, valid_delta = _pixel_values(delta_band, window, 2.0)
        values_class, valid_class = _read_band(class_band, window)
        common = is_valid_a & is_valid_b
        if not np.array_equal(valid_delta, common) or not np.array_equal(valid_class, common):
            raise RasterProcessingError("Delta/class masks must match the intersection of both per-date masks")
        if not np.array_equal(values_delta[common], values_b[common] - values_a[common]):
            raise RasterProcessingError("Delta raster does not match date B NDVI minus date A NDVI")
        if not np.array_equal(values_class, _class_values(values_delta, common, threshold)):
            raise RasterProcessingError("Class raster does not match the signed delta thresholds")
        count_a += _count(is_valid_a)
        count_b += _count(is_valid_b)
        count_common += _count(common)
        for value, name in ((-1, "decrease"), (0, "stable"), (1, "increase")):
            measured_classes[name] += _count(common & (values_class == value))
    if sum(measured_classes.values()) != count_common:
        raise RasterProcessingError("Class counts do not sum to the common valid coverage")
    warnings = [
        "Pixel counts are primary. No ground or terrain surface area is estimated.",
        "NDVI changes are not land-use change and can reflect sensor, seasonal, atmospheric or cloud differences.",
        "Use preprocessed, comparable reflectance and valid-pixel masks before running this analysis.",
    ]
    if count_common == 0:
        warnings.append("No overlap of valid pixels. No change estimate is possible.")
    payload = {
        "schema_version": 1, "status": "ok" if count_common else "no_valid_overlap",
        "method": "ndvi_b_minus_a", "threshold": threshold,
        "metric_unit": "grid_pixels",
        "class_values": {"decrease": -1, "stable": 0, "increase": 1, "unknown": CLASS_NODATA},
        "runtime": {"gdal": gdal.VersionInfo("RELEASE_NAME"), "numpy": np.__version__},
        "grid": {"width": width, "height": height, "affine": transform, "crs_wkt": crs.ExportToWkt()},
        "pixel_count": total_pixels,
        "scene_a": _read_scene_diagnostics(a, count_a, total_pixels),
        "scene_b": _read_scene_diagnostics(b, count_b, total_pixels),
        "common_valid_pixels": count_common, "common_valid_fraction": count_common / total_pixels,
        "unknown_pixels": total_pixels - count_common, "class_counts": measured_classes,
        "qa": {"passed": True, "same_grid": True, "masks_reconciled": True,
               "delta_reconciled": True, "classes_reconciled": True},
        "warnings": warnings,
    }
    area = _projected_area(crs, transform, total_pixels, count_common, measured_classes)
    if area is not None:
        payload["projected_grid_area_m2"] = area
    with Path(output).open("x", encoding="utf-8") as file:
        json.dump(payload, file, allow_nan=False, indent=2)
        file.write("\n")


def run(request):
    """Dispatch only the narrow raster ABI. Source and stage names were checked by the API."""
    operation, parameters, output = request["operation"], request["parameters"], request["output"]
    with gdal.ExceptionMgr(), gdal.config_options({
        "PROJ_NETWORK": "OFF", "GDAL_PAM_ENABLED": "NO", "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
    }), ExitStack() as stack:
        inputs = {key: stack.enter_context(_open(path)) for key, path in request["sources"].items()}
        if operation == "ndvi":
            _ndvi(inputs["scene"], output, parameters)
        elif operation == "ndvi_difference":
            _difference(inputs["a"], inputs["b"], output)
        elif operation == "ndvi_threshold":
            _classify(inputs["delta"], output, float(parameters["threshold"]))
        elif operation == "ndvi_statistics":
            _stats(inputs["a"], inputs["b"], inputs["delta"], inputs["classes"], output, float(parameters["threshold"]))
        else:
            raise RasterProcessingError(f"Unknown raster operation: {operation!r}")


def _main():
    request = json.load(sys.stdin)
    try:
        run(request)
        response = {"success": True}
    except (RasterProcessingError, OSError, ValueError, RuntimeError) as exc:
        response = {"success": False, "error": str(exc)}
    json.dump(response, sys.stdout, allow_nan=False)


if __name__ == "__main__":
    try:
        _main()
    finally:
        if _DLL_DIRECTORY is not None:
            _DLL_DIRECTORY.close()

