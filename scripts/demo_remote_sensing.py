"""Generate a tiny offline dual-date NDVI fixture for the GeoPilot CLI.

From the project root, set PYTHONPATH=src;. (PowerShell: $env:PYTHONPATH = 'src;.'),
then run: python -B scripts/demo_remote_sensing.py build/ndvi-input --qgis-root D:/software/QGIS

Use the generated context.json and intent.json with `python -m geopilot remote-sensing
plan` or `run`; always choose a separate output workspace for `run`. Point --qgis-root
to a local Windows QGIS installation, or omit it when the current Python has GDAL
and NumPy. The input directory must not already exist.

Synthetic 4x4 EPSG:32650 grid, 10 m pixels. Expected: 12 common valid pixels,
4 unknown, 3 decreases, 6 stable, 3 increases; QA details are in expected.json.
"""

import argparse
import json
import os
from pathlib import Path
import subprocess


CRS = "EPSG:32650"
NODATA = -9999
SIZE = 4
THRESHOLD = 0.25


def _write_json(path: Path, payload: dict) -> None:
    with path.open("x", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, allow_nan=False)
        handle.write("\n")


def _generate(directory: Path) -> None:
    os.environ["PROJ_NETWORK"] = "OFF"
    try:
        import numpy as np
        from osgeo import gdal, osr
    except ImportError as error:
        raise RuntimeError("GDAL and NumPy are required; provide --qgis-root for local QGIS Python") from error

    gdal.UseExceptions()
    gdal.SetConfigOption("GDAL_PAM_ENABLED", "NO")
    gdal.SetConfigOption("GDAL_TIFF_INTERNAL_MASK", "YES")
    crs = osr.SpatialReference()
    crs.ImportFromEPSG(32650)

    directory.mkdir(parents=True, exist_ok=False)

    def write_scene(filename, bands, scale, offset, masked):
        raster = gdal.GetDriverByName("GTiff").Create(
            str(directory / filename), SIZE, SIZE, 2, gdal.GDT_Int16,
        )
        raster.SetProjection(crs.ExportToWkt())
        raster.SetGeoTransform((500000, 10, 0, 3400000, 0, -10))
        for band_no, (label, values) in enumerate(bands, 1):
            band = raster.GetRasterBand(band_no)
            band.SetDescription(label)
            band.SetNoDataValue(NODATA)
            band.SetScale(scale)
            band.SetOffset(offset)
            band.WriteArray(np.asarray(values, dtype=np.int16).reshape((SIZE, SIZE)))
        del band
        raster.CreateMaskBand(gdal.GMF_PER_DATASET)
        mask = np.full(SIZE * SIZE, 255, dtype=np.uint8)
        mask[masked] = 0
        raster.GetRasterBand(1).GetMaskBand().WriteArray(mask.reshape((SIZE, SIZE)))
        raster.FlushCache()
        raster = None

    # A uses Red,NIR with decoded reflectances 0.5,0.5 (NDVI 0).
    red_a, nir_a = [4] * (SIZE * SIZE), [4] * (SIZE * SIZE)
    red_a[1] = NODATA
    write_scene("scene_a.tif", (("Red", red_a), ("NIR", nir_a)), 0.125, 0.0, masked=0)

    # B stores NIR,Red, with different scale and offset. The three changes of
    # each sign include exact +/-0.25 ties to show the inclusive thresholds.
    red_b, nir_b = [10] * (SIZE * SIZE), [10] * (SIZE * SIZE)
    nir_b[7] = NODATA
    for pixel, red, nir in ((8, 8, 12), (9, 6, 14), (10, 12, 8),
                            (11, 14, 6), (12, 8, 12), (15, 14, 6)):
        red_b[pixel], nir_b[pixel] = red, nir
    write_scene("scene_b.tif", (("NIR", nir_b), ("Red", red_b)), 0.0625, -0.125, masked=6)

    _write_json(directory / "context.json", {
        "working_crs": CRS,
        "datasets": [
            {"id": "early", "geometry": "raster", "role": "scene_a", "version": "ndvi-demo-1",
             "path": "scene_a.tif", "crs": CRS},
            {"id": "late", "geometry": "raster", "role": "scene_b", "version": "ndvi-demo-1",
             "path": "scene_b.tif", "crs": CRS},
        ],
    })
    _write_json(directory / "intent.json", {
        "task": "ndvi_change",
        "scene_a": {"dataset_id": "early", "red_band": 1, "nir_band": 2},
        "scene_b": {"dataset_id": "late", "red_band": 2, "nir_band": 1},
        "threshold": THRESHOLD,
    })
    _write_json(directory / "expected.json", {
        "scene_a": {"valid_pixels": 14, "mask_or_nodata_pixels": 2},
        "scene_b": {"valid_pixels": 14, "mask_or_nodata_pixels": 2},
        "common_valid_pixels": 12,
        "common_valid_fraction": 0.75,
        "unknown_pixels": 4,
        "class_counts": {"decrease": 3, "stable": 6, "increase": 3},
        "projected_grid_area_m2": {
            "per_pixel": 100, "total": 1600, "common_valid": 1200, "unknown": 400,
            "by_class": {"decrease": 300, "stable": 600, "increase": 300},
        },
        "qa": {"passed": True},
    })


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("directory", type=Path, help="a new directory for the synthetic GeoTIFFs and JSON")
    runtime = parser.add_mutually_exclusive_group()
    runtime.add_argument("--qgis-root", type=Path, help="local Windows QGIS installation root")
    runtime.add_argument("--_qgis-bin", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    directory = args.directory.absolute()
    if directory.exists() or directory.is_symlink():
        parser.exit(1, f"NDVI fixture not generated: directory already exists: {directory}\n")
    try:
        if args.qgis_root:
            from geopilot.remote_sensing._runtime import qgis_python

            executable, bin_dir, env = qgis_python(args.qgis_root)
            subprocess.run(
                [str(executable), "-B", str(Path(__file__).resolve()), str(directory),
                 "--_qgis-bin", str(bin_dir)],
                env=env, check=True, timeout=60,
            )
            return
        if args._qgis_bin is not None and os.name == "nt":
            with os.add_dll_directory(str(args._qgis_bin)):
                _generate(directory)
        else:
            _generate(directory)
    except (ImportError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"NDVI fixture not generated: {error}\n")
    print(directory / "context.json")


if __name__ == "__main__":
    main()

