"""Generate a synthetic local Sentinel-2-style NDVI/parcel acceptance fixture.

This is offline test data, not native Sentinel SAFE/JP2 or real observations.
With GDAL and NumPy available:
    python -B scripts/demo_sentinel_parcels.py NEW_OUTPUT_DIRECTORY
With the Windows QGIS Python runtime:
    python -B scripts/demo_sentinel_parcels.py NEW_OUTPUT_DIRECTORY --qgis-root D:/software/QGIS
"""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET


CRS = "EPSG:32650"
GRID = (500000, 10, 0, 3400000, 0, -10)
SPECTRAL_NODATA = -9999
EARLY_ID, LATE_ID = "synthetic_early", "synthetic_late"
DATES = {EARLY_ID: "2024-06-01T03:00:00Z", LATE_ID: "2024-07-01T03:00:00Z"}
PARCELS = (("N", (500000, 3399980, 500040, 3400000)),
           ("S", (500000, 3399960, 500040, 3399980)))
AOI = (500000, 3399960, 500030, 3400000)
LAYER_DEFS = (
    ("study_area_fixture", "Study area", "ogr", "study_area.gpkg"),
    ("parcels_fixture", "Parcels", "ogr", "parcels.gpkg"),
    (EARLY_ID, "Synthetic early B04/B08", "gdal", "scene_a.tif"),
    ("scl_early_fixture", "Synthetic early SCL", "gdal", "scl_a.tif"),
    (LATE_ID, "Synthetic late B08/B04", "gdal", "scene_b.tif"),
    ("scl_late_fixture", "Synthetic late SCL", "gdal", "scl_b.tif"),
)


def _json(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, indent=2, allow_nan=False)
        handle.write("\n")


def _generate(root):
    import numpy as np
    from osgeo import gdal, ogr, osr

    gdal.UseExceptions()
    ogr.UseExceptions()
    gdal.SetConfigOption("GDAL_PAM_ENABLED", "NO")
    gdal.SetConfigOption("PROJ_NETWORK", "OFF")
    # Lock the GeoPackage metadata timestamps for repeatable builds.
    gdal.SetConfigOption("OGR_CURRENT_DATE", "2024-01-01T00:00:00.000Z")
    crs = osr.SpatialReference()
    crs.ImportFromEPSG(32650)
    root.mkdir(parents=True, exist_ok=False)

    def raster(filename, bands, *, grid=GRID, size=4, scene=None, scl=False, scale=1, offset=0):
        dataset = gdal.GetDriverByName("GTiff").Create(
            str(root / filename), size, size, len(bands), gdal.GDT_Byte if scl else gdal.GDT_Int16,
        )
        dataset.SetProjection(crs.ExportToWkt())
        dataset.SetGeoTransform(grid)
        dataset.SetMetadataItem("GEOPILOT_FIXTURE", "synthetic-1")
        if scene:
            dataset.SetMetadataItem("ACQUISITION_UTC", DATES[scene])
            dataset.SetMetadataItem("PRODUCT_ID", scene)
        for index, (description, flat) in enumerate(bands, 1):
            band = dataset.GetRasterBand(index)
            band.SetDescription(description)
            band.SetNoDataValue(0 if scl else SPECTRAL_NODATA)
            if not scl:
                band.SetScale(scale)
                band.SetOffset(offset)
            band.WriteArray(np.asarray(flat, dtype=np.uint8 if scl else np.int16).reshape(size, size))
        band = None
        dataset = None

    def polygons(name, id_field, rows):
        dataset = ogr.GetDriverByName("GPKG").CreateDataSource(str(root / f"{name}.gpkg"))
        layer = dataset.CreateLayer(name, crs, geom_type=ogr.wkbPolygon)
        layer.CreateField(ogr.FieldDefn(id_field, ogr.OFTString))
        for key, (west, south, east, north) in rows:
            ring = ogr.Geometry(ogr.wkbLinearRing)
            for x, y in ((west, south), (west, north), (east, north), (east, south), (west, south)):
                ring.AddPoint_2D(x, y)
            geom = ogr.Geometry(ogr.wkbPolygon)
            geom.AddGeometry(ring)
            feature = ogr.Feature(layer.GetLayerDefn())
            feature.SetField(id_field, key)
            feature.SetGeometry(geom)
            layer.CreateFeature(feature)
        feature = layer = dataset = None

    red_a, nir_a = [4] * 16, [4] * 16
    red_a[1] = SPECTRAL_NODATA
    red_a[6], nir_a[6] = 6, 2  # A-only NDVI -0.5; B has cloud shadow here.
    raster("scene_a.tif", (("B04", red_a), ("B08", nir_a)), scene=EARLY_ID, scale=0.125)
    red_b, nir_b = [10] * 16, [10] * 16
    nir_b[7] = SPECTRAL_NODATA
    for pixel, red, nir in ((0, 6, 14), (8, 8, 12), (9, 6, 14), (10, 12, 8),
                            (11, 14, 6), (12, 8, 12), (15, 14, 6)):
        red_b[pixel], nir_b[pixel] = red, nir
    # B[0] has NDVI +0.5 but is B-only, since A is cloudy there.
    raster("scene_b.tif", (("B08", nir_b), ("B04", red_b)), scene=LATE_ID, scale=0.0625, offset=-0.125)
    scl_a, scl_b = [4] * 16, [4] * 16
    scl_a[0], scl_b[6] = 9, 3
    raster("scl_a.tif", (("SCL", scl_a),), scene=EARLY_ID, scl=True)
    raster("scl_b.tif", (("SCL", scl_b),), scene=LATE_ID, scl=True)
    raster("scl_native_20m.tif", (("SCL", (4, 9, 3, 10)),),
           grid=(500000, 20, 0, 3400000, 0, -20), size=2, scl=True)
    polygons("study_area", "area_id", (("AOI", AOI),))
    polygons("parcels", "parcel_id", PARCELS)
    _write_project(root / "project.qgs", crs.ExportToWkt(["FORMAT=WKT2_2019"]), crs.ExportToProj4())

    _json(root / "scene_manifest.json", {
        "schema": "geopilot-synthetic-sentinel-parcel-fixture-1",
        "synthetic": True, "project": "project.qgs", "working_crs": CRS,
        "aoi": {"layer_id": "study_area_fixture", "path": "study_area.gpkg"},
        "parcels": {"layer_id": "parcels_fixture", "path": "parcels.gpkg", "id_field": "parcel_id"},
        "scenes": [
            {"id": scene, "acquired_at": DATES[scene],
             "date_source": "GeoTIFF:ACQUISITION_UTC",
             "reflectance_path": f"scene_{letter}.tif", "scl_path": f"scl_{letter}.tif",
             "scl_layer_id": scl_id, "red": {"label": "B04", "band": red},
             "nir": {"label": "B08", "band": nir}, "scale": scale, "offset": offset,
             "nodata": SPECTRAL_NODATA}
            for scene, letter, scl_id, red, nir, scale, offset in (
                (EARLY_ID, "a", "scl_early_fixture", 1, 2, 0.125, 0),
                (LATE_ID, "b", "scl_late_fixture", 2, 1, 0.0625, -0.125),
            )
        ],
        "grid": {"width": 4, "height": 4, "affine": GRID},
        "mask_scl_codes": [0, 1, 3, 8, 9, 10],
        "selection": "pixel centers in parcel intersected with AOI",
        "change_threshold": 0.25, "low_coverage_below": 0.70,
    })
    # Hard-coded oracles, not generated by the production pipeline.
    _json(root / "expected.json", {
        "aoi": {"total": 12, "a_valid": 10, "b_valid": 11, "joint_valid": 9, "unknown": 3,
                "coverage": 0.75, "mean_a_paired": 0.0, "mean_b_paired": 0.08333333333333333,
                "mean_delta": 0.08333333333333333, "class_counts": {"decrease": 1, "stable": 5, "increase": 3}},
        "parcels": {
            "N": {"total": 6, "a_valid": 4, "b_valid": 5, "joint_valid": 3, "unknown": 3,
                  "coverage": 0.5, "mean_a_paired": 0.0, "mean_b_paired": 0.0, "mean_delta": 0.0,
                  "class_counts": {"decrease": 0, "stable": 3, "increase": 0}, "low_coverage": True},
            "S": {"total": 6, "a_valid": 6, "b_valid": 6, "joint_valid": 6, "unknown": 0,
                  "coverage": 1.0, "mean_a_paired": 0.0, "mean_b_paired": 0.125, "mean_delta": 0.125,
                  "class_counts": {"decrease": 1, "stable": 2, "increase": 3}, "low_coverage": False},
        },
        "outside_aoi": 4,
        "north_unpaired_mean_difference": 0.225,
        "native_scl_20m": {"source_path": "scl_native_20m.tif", "nearest_10m": [
            [4, 4, 9, 9], [4, 4, 9, 9], [3, 3, 10, 10], [3, 3, 10, 10],
        ]},
    })


def _write_project(path, wkt, proj4):
    def srs(element):
        ref = ET.SubElement(element, "spatialrefsys", nativeFormat="Wkt")
        ET.SubElement(ref, "wkt").text = wkt
        ET.SubElement(ref, "proj4").text = proj4
        ET.SubElement(ref, "srsid").text = "3134"
        ET.SubElement(ref, "srid").text = "32650"
        ET.SubElement(ref, "authid").text = CRS
        ET.SubElement(ref, "description").text = "WGS 84 / UTM zone 50N"
        ET.SubElement(ref, "projectionacronym").text = "utm"
        ET.SubElement(ref, "ellipsoidacronym").text = "EPSG:7030"
        ET.SubElement(ref, "geographicflag").text = "false"

    project = ET.Element("qgis", version="3.40.0", projectname="Synthetic Sentinel-2 parcel acceptance")
    srs(ET.SubElement(project, "projectCrs"))
    tree = ET.SubElement(project, "layer-tree-group", checked="Qt::Checked", name="")
    layers = ET.SubElement(project, "projectlayers")
    for layer_id, label, provider, filename in LAYER_DEFS:
        vector = provider == "ogr"
        layer = ET.SubElement(layers, "maplayer", type="vector" if vector else "raster")
        if vector:
            layer.set("geometry", "Polygon")
        ET.SubElement(layer, "id").text = layer_id
        ET.SubElement(layer, "layername").text = label
        ET.SubElement(layer, "provider").text = provider
        ET.SubElement(layer, "datasource").text = "./" + filename
        srs(ET.SubElement(layer, "srs"))
        ET.SubElement(tree, "layer-tree-layer", id=layer_id, name=label, providerKey=provider,
                      source="./" + filename, checked="Qt::Checked")
    spatial = ET.SubElement(ET.SubElement(project, "properties"), "SpatialRefSys")
    ET.SubElement(spatial, "ProjectionsEnabled", type="int").text = "1"
    ET.indent(project)
    with path.open("xb") as handle:
        ET.ElementTree(project).write(handle, encoding="utf-8", xml_declaration=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("directory", type=Path, help="new local output directory")
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--qgis-root", type=Path, help="local Windows QGIS installation")
    options.add_argument("--_qgis-bin", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    root = args.directory.absolute()
    if root.exists() or root.is_symlink():
        parser.exit(1, f"Fixture not generated: directory already exists: {root}\n")
    try:
        if args.qgis_root:
            qgis = args.qgis_root.resolve(strict=True)
            runtimes = sorted((qgis / "apps").glob("Python3*/python.exe"))
            if len(runtimes) != 1 or not (qgis / "bin").is_dir():
                raise RuntimeError("Expected exactly one QGIS Python executable and a bin directory")
            environment = dict(os.environ, PROJ_NETWORK="OFF", PROJ_DATA=str(qgis / "share" / "proj"),
                               GDAL_DATA=str(qgis / "apps" / "gdal" / "share" / "gdal"))
            environment["PATH"] = os.pathsep.join((str(qgis / "bin"), environment.get("PATH", "")))
            environment.pop("PYTHONHOME", None)
            subprocess.run(
                [str(runtimes[0]), "-I", "-B", str(Path(__file__).resolve()), str(root),
                 "--_qgis-bin", str(qgis / "bin")],
                env=environment, check=True, timeout=90,
            )
            return
        if args._qgis_bin and os.name == "nt":
            with os.add_dll_directory(str(args._qgis_bin)):
                _generate(root)
        else:
            _generate(root)
    except (ImportError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Fixture not generated: {error}\n")
    print(root / "scene_manifest.json")


if __name__ == "__main__":
    main()
