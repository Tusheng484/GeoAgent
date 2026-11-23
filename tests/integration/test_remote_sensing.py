"""Real QGIS GDAL/NumPy tests for local, same-grid NDVI change."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

QGIS_ENV = "GEOPILOT_RS_QGIS_ROOT"


def _fixture_worker() -> None:
    operation, directory, *args = sys.argv[1:]
    path = Path(directory)
    dll_handle = os.add_dll_directory(args[0]) if os.name == "nt" and args else None
    try:
        import numpy as np
        from osgeo import gdal, osr

        gdal.UseExceptions()
        if operation == "inspect":
            for name in ("ndvi_a", "ndvi_b", "ndvi_delta", "ndvi_classes"):
                dataset = gdal.Open(str(path / (name + ".tif")), gdal.GA_ReadOnly)
                band = dataset.GetRasterBand(1)
                print(json.dumps({
                    "name": name, "shape": [dataset.RasterYSize, dataset.RasterXSize],
                    "datatype": gdal.GetDataTypeName(band.DataType), "nodata": band.GetNoDataValue(),
                    "values": band.ReadAsArray().ravel().tolist(),
                    "mask": (band.GetMaskBand().ReadAsArray().ravel() != 0).tolist(),
                }, allow_nan=False))
                del band
                dataset = None
            return

        gdal.SetConfigOption("GDAL_TIFF_INTERNAL_MASK", "YES")
        crs = osr.SpatialReference()
        crs.ImportFromEPSG(32650)

        def make(name, red, nir, scale, offset, *, swapped=False, masked=None, shift=0, size=(4, 4),
                 epsg=32650, affine=None, nir_scale=None, nir_offset=None):
            crs = osr.SpatialReference()
            crs.ImportFromEPSG(epsg)
            width, height = size
            scene = gdal.GetDriverByName("GTiff").Create(str(path / (name + ".tif")), width, height, 2, gdal.GDT_Int16)
            scene.SetProjection(crs.ExportToWkt())
            scene.SetGeoTransform(affine or (500000 + shift, 10, 0, 3400000, 0, -10))
            band_entries = [(red, scale, offset), (nir, scale if nir_scale is None else nir_scale,
                                                  offset if nir_offset is None else nir_offset)]
            if swapped:
                band_entries.reverse()
            for index, (values, band_scale, band_offset) in enumerate(band_entries, 1):
                band = scene.GetRasterBand(index)
                band.SetScale(band_scale)
                band.SetOffset(band_offset)
                band.SetNoDataValue(-9999)
                band.WriteArray(np.array(values, dtype=np.int16).reshape((height, width)))
            if masked is not None:
                scene.CreateMaskBand(gdal.GMF_PER_DATASET)
                mask = np.full(width * height, 255, dtype=np.uint8)
                if masked == "all":
                    mask.fill(0)
                else:
                    mask[masked] = 0
                scene.GetRasterBand(1).GetMaskBand().WriteArray(mask.reshape((height, width)))
            scene.FlushCache()

        make("balanced_a", [4]*16, [10]*16, .125, -.25, nir_scale=.0625, nir_offset=-.125)
        make("balanced_b", [6]*16, [6]*16, .0625, -.125, swapped=True, nir_scale=.125, nir_offset=-.25)
        red_a, nir_a, red_b, nir_b = [4]*16, [6]*16, [6]*16, [10]*16
        red_a[1] = -9999
        red_a[2] = nir_a[2] = 2
        nir_b[4] = -9999
        red_b[5] = 1
        nir_b[6] = 18
        red_b[7], nir_b[7] = 10, 4
        nir_a[8], nir_b[8] = 4, 6
        make("masked_a", red_a, nir_a, .125, -.25, masked=0)
        make("masked_b", red_b, nir_b, .0625, -.125, swapped=True, masked=3)
        make("shifted_b", [6]*16, [10]*16, .0625, -.125, swapped=True, shift=10)
        edge_red, edge_nir = [4]*16, [4]*16
        edge_red[0], edge_nir[0] = 3, 5
        edge_red[1], edge_nir[1] = 5, 3
        make("edge_a", [4]*16, [4]*16, .125, 0)
        make("edge_b", edge_red, edge_nir, .125, 0)
        make("all_masked", [6]*16, [10]*16, .0625, -.125, swapped=True, masked="all")
        width, height = 257, 2
        wide_red, wide_nir = [4]*(width * height), [4]*(width * height)
        make("wide_a", wide_red, wide_nir, .125, 0, size=(width, height))
        wide_red[-1], wide_nir[-1] = 3, 5
        make("wide_b", wide_red, wide_nir, .125, 0, size=(width, height))
        geographic_affine = (114.0, .0001, 0, 30.0, 0, -.0001)
        make("geographic_a", [4]*16, [4]*16, .125, 0, epsg=4326, affine=geographic_affine)
        make("geographic_b", [4]*16, [4]*16, .125, 0, epsg=4326, affine=geographic_affine)
        survey_affine = (1000000, 10, 2, 200000, 3, -10)
        make("survey_a", [4]*16, [4]*16, .125, 0, epsg=2263, affine=survey_affine)
        make("survey_b", [4]*16, [4]*16, .125, 0, epsg=2263, affine=survey_affine)
    finally:
        if dll_handle is not None:
            dll_handle.close()


@unittest.skipUnless(os.environ.get(QGIS_ENV), f"Set {QGIS_ENV} for the real GDAL runtime")
class RemoteSensingQgisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Deferred import keeps discovery useful before installing QGIS.
        from geopilot.remote_sensing._runtime import qgis_python

        cls.qgis_root = Path(os.environ[QGIS_ENV])
        cls.runtime = qgis_python(cls.qgis_root)
        temporary = TemporaryDirectory(prefix="gp-rs-")
        cls.addClassCleanup(temporary.cleanup)
        cls.root = Path(temporary.name).resolve()
        cls._fixture("make", cls.root)

    @classmethod
    def _fixture(cls, action, path):
        executable, bin_directory, env = cls.runtime
        proc = subprocess.run(
            [str(executable), "-B", __file__, action, str(path), str(bin_directory)], env=env,
            capture_output=True, encoding="utf-8", errors="replace", timeout=60, check=False,
        )
        if proc.returncode:
            raise RuntimeError(proc.stderr)
        return {item["name"]: item for item in map(json.loads, proc.stdout.splitlines())}

    def _run(self, a, b, destination, *, threshold=.2, swapped=True):
        from geopilot.remote_sensing import SpectralScene, run_ndvi_change

        paths = [(self.root / (scene + ".tif")) for scene in (a, b)]
        before = [hashlib.sha256(path.read_bytes()).hexdigest() for path in paths]
        result = run_ndvi_change(
            SpectralScene(paths[0], 1, 2), SpectralScene(paths[1], 2 if swapped else 1, 1 if swapped else 2),
            self.root / destination, threshold=threshold, qgis_root=self.qgis_root,
        )
        self.assertEqual([hashlib.sha256(path.read_bytes()).hexdigest() for path in paths], before)
        stats = json.loads(result.statistics.read_text(encoding="utf-8"))
        arrays = self._fixture("inspect", self.root / destination)
        return stats, arrays

    def test_different_scale_offset_and_band_order_produce_no_false_change(self):
        stats, arrays = self._run("balanced_a", "balanced_b", "balanced")
        self.assertEqual(stats["common_valid_pixels"], 16)
        self.assertEqual(stats["class_counts"], {"decrease": 0, "stable": 16, "increase": 0})
        self.assertTrue(all(arrays["ndvi_delta"]["mask"]))
        self.assertTrue(all(value == 0 for value in arrays["ndvi_delta"]["values"]))
        self.assertAlmostEqual(arrays["ndvi_a"]["values"][0], 1 / 3)
        self.assertEqual(arrays["ndvi_a"]["values"], arrays["ndvi_b"]["values"])
        self.assertNotEqual(stats["scene_a"]["red"]["offset"], stats["scene_b"]["red"]["offset"])

    def test_separate_date_masks_intersect_and_zero_is_not_nodata(self):
        stats, arrays = self._run("masked_a", "masked_b", "masked")
        self.assertEqual([stats["scene_a"]["valid_pixels"], stats["scene_b"]["valid_pixels"]], [13, 13])
        self.assertEqual(stats["common_valid_pixels"], 10)
        self.assertEqual(stats["unknown_pixels"], 6)
        self.assertEqual(stats["common_valid_fraction"], .625)
        self.assertEqual(stats["scene_a"]["near_zero_denominator_pixels"], 1)
        self.assertEqual(stats["scene_b"]["negative_reflectance_pixels"], 1)
        self.assertEqual([stats["scene_a"]["mask_or_nodata_pixels"], stats["scene_b"]["mask_or_nodata_pixels"]], [2, 2])
        self.assertEqual(stats["class_counts"], {"decrease": 1, "stable": 8, "increase": 1})
        delta = arrays["ndvi_delta"]
        classes = arrays["ndvi_classes"]
        self.assertEqual(delta["datatype"], "Float64")
        self.assertEqual(classes["datatype"], "Int16")
        self.assertEqual(delta["shape"], [4, 4])
        self.assertEqual(delta["mask"], [False]*6 + [True]*10)
        self.assertEqual(classes["values"][:9], [-32768]*6 + [1, -1, 0])
        self.assertEqual(delta["values"][8], 0)
        self.assertTrue(classes["mask"][8])
        self.assertEqual(stats["metric_unit"], "grid_pixels")
        area = stats["projected_grid_area_m2"]
        self.assertEqual(area["per_pixel"], 100)
        self.assertEqual(area["total"], 1600)
        self.assertEqual(area["common_valid"], 1000)
        self.assertEqual(area["unknown"], 600)
        self.assertEqual(area["by_class"], {"decrease": 100, "stable": 800, "increase": 100})
        self.assertNotIn("area_m2", stats)

    def test_exact_positive_and_negative_threshold_edges_are_changes(self):
        stats, arrays = self._run("edge_a", "edge_b", "edge", threshold=.25, swapped=False)
        self.assertEqual(arrays["ndvi_delta"]["values"][:3], [.25, -.25, 0])
        self.assertEqual(arrays["ndvi_classes"]["values"][:3], [1, -1, 0])
        self.assertEqual(stats["class_counts"], {"decrease": 1, "stable": 14, "increase": 1})

    def test_empty_overlap_is_unknown_and_qa_does_not_claim_valid_change(self):
        stats, arrays = self._run("balanced_a", "all_masked", "empty")
        self.assertEqual(stats["status"], "no_valid_overlap")
        self.assertEqual(stats["common_valid_pixels"], 0)
        self.assertEqual(stats["unknown_pixels"], 16)
        self.assertEqual(stats["class_counts"], {"decrease": 0, "stable": 0, "increase": 0})
        self.assertFalse(any(arrays["ndvi_classes"]["mask"]))
        self.assertTrue(stats["qa"]["passed"])
        self.assertTrue(any("No change estimate" in warning for warning in stats["warnings"]))

    def test_raster_writes_and_counts_across_tile_boundary(self):
        stats, arrays = self._run("wide_a", "wide_b", "wide", threshold=.25, swapped=False)
        self.assertEqual(arrays["ndvi_delta"]["shape"], [2, 257])
        self.assertEqual(stats["common_valid_pixels"], 514)
        self.assertEqual(stats["class_counts"], {"decrease": 0, "stable": 513, "increase": 1})
        self.assertEqual(arrays["ndvi_classes"]["values"][-3:], [0, 0, 1])

    def test_geographic_grid_omits_area_instead_of_treating_degrees_as_metres(self):
        stats, _ = self._run("geographic_a", "geographic_b", "geographic", swapped=False)
        self.assertEqual(stats["metric_unit"], "grid_pixels")
        self.assertEqual(stats["common_valid_pixels"], 16)
        self.assertNotIn("projected_grid_area_m2", stats)

    def test_projected_us_survey_feet_and_affine_shear_use_absolute_determinant(self):
        stats, _ = self._run("survey_a", "survey_b", "survey", swapped=False)
        scale = 1200 / 3937
        area = stats["projected_grid_area_m2"]
        self.assertAlmostEqual(area["per_pixel"], 106 * scale * scale)
        self.assertAlmostEqual(area["by_class"]["stable"], 16 * 106 * scale * scale)
        self.assertAlmostEqual(area["metres_per_axis_unit"], scale)

    def test_shifted_grid_is_rejected_without_publishing_outputs(self):
        from geopilot.remote_sensing import RasterProcessingError, SpectralScene, run_ndvi_change

        out = self.root / "mismatch"
        with self.assertRaisesRegex(RasterProcessingError, "same.grid|affine"):
            run_ndvi_change(SpectralScene(self.root / "balanced_a.tif", 1, 2),
                            SpectralScene(self.root / "shifted_b.tif", 2, 1), out,
                            threshold=.2, qgis_root=self.qgis_root)
        self.assertFalse(out.exists())


if __name__ == "__main__":
    _fixture_worker()

