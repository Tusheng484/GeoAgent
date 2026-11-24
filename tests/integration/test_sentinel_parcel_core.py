"""Prepared local Sentinel assets tested with the real QGIS/GDAL worker."""

from hashlib import sha256
import json
import os
from pathlib import Path
from shutil import copyfile
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from geopilot.remote_sensing._runtime import RasterProcessingError, qgis_python
from geopilot.remote_sensing.sentinel_parcels import (
    SentinelReuseUnavailable, SentinelScene, inspect_sentinel_parcels, reuse_sentinel_cutoff, run_sentinel_parcels,
)


_FIXTURE = Path(__file__).resolve().parents[2] / "scripts" / "demo_sentinel_parcels.py"
_ROOT = os.environ.get("GEOPILOT_RS_QGIS_ROOT")
_GDAL_HELPER = r"""
import json
import os
import sys
if os.name == "nt":
    dll = os.add_dll_directory(sys.argv[1])
from osgeo import gdal
gdal.UseExceptions()
mode, target = sys.argv[2:4]
if mode == "read":
    ds = gdal.Open(target, gdal.GA_ReadOnly)
    band = ds.GetRasterBand(1)
    print(json.dumps({"grid": list(ds.GetGeoTransform()), "crs": ds.GetSpatialRef().GetAuthorityCode(None),
                      "nodata": band.GetNoDataValue(), "data": band.ReadAsArray().tolist()}))
else:
    ds = gdal.Open(target, gdal.GA_Update)
    if mode == "shift":
        grid = list(ds.GetGeoTransform())
        grid[0] += 1
        ds.SetGeoTransform(grid)
    elif mode == "native_a":
        ds.SetMetadataItem("ACQUISITION_UTC", "2024-06-01T03:00:00Z")
        ds.SetMetadataItem("PRODUCT_ID", "synthetic_early")
    elif mode == "change":
        ds.SetMetadataItem("TEST_STALE_REVIEW", "changed")
    ds.Close()
"""


@unittest.skipUnless(_ROOT, "set GEOPILOT_RS_QGIS_ROOT to a local QGIS installation")
class SentinelParcelCoreTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="gp-sentinel-parcels-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.sample = self.root / "sample"
        self.qgis_root = Path(_ROOT).resolve()
        self.options = {"qgis_root": self.qgis_root, "parcel_id_field": "parcel_id"}
        result = subprocess.run(
            [sys.executable, "-B", str(_FIXTURE), str(self.sample), "--qgis-root", str(self.qgis_root)],
            capture_output=True, encoding="utf-8", errors="replace", timeout=120, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.a = SentinelScene(self.sample / "scene_a.tif", self.sample / "scl_a.tif", 1, 2)
        self.b = SentinelScene(self.sample / "scene_b.tif", self.sample / "scl_b.tif", 2, 1)
        self.vectors = (self.sample / "study_area.gpkg", self.sample / "parcels.gpkg")
        self.expected = json.loads((self.sample / "expected.json").read_text(encoding="utf-8"))

    def _gdal(self, mode, target):
        executable, bin_dir, env = qgis_python(self.qgis_root)
        result = subprocess.run(
            [str(executable), "-I", "-B", "-c", _GDAL_HELPER, str(bin_dir), mode, str(target)],
            env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=30, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout) if result.stdout else None

    def _inspect(self, a=None, b=None, **options):
        return inspect_sentinel_parcels(a or self.a, b or self.b, *self.vectors, **(self.options | options))

    def _run(self, token, name="result", a=None, b=None, **options):
        return run_sentinel_parcels(a or self.a, b or self.b, *self.vectors, self.root / name,
                                   review_token=token, **(self.options | options))

    def _snapshot(self):
        return {p.name: sha256(p.read_bytes()).hexdigest() for p in self.sample.iterdir() if p.is_file()}

    def test_review_and_explicit_mask_paired_parcel_results(self):
        before = self._snapshot()
        review = self._inspect()
        self.assertEqual((review["grid"]["width"], review["grid"]["height"], review["grid"]["crs"]), (4, 4, "EPSG:32650"))
        self.assertEqual(review["scenes"]["a"]["acquired_at"], "2024-06-01T03:00:00Z")
        self.assertEqual(review["scenes"]["b"]["red"]["band"], 2)
        self.assertEqual(review["scenes"]["b"]["nir"]["offset"], -0.125)
        self.assertEqual(review["mask_policy"]["excluded_scl"], [0, 1, 3, 8, 9, 10])
        self.assertNotIn(str(self.sample).replace("\\", "/"), json.dumps(review).replace("\\\\", "/"))
        self.assertFalse((self.root / "result").exists())
        result = self._run(review["review_token"])
        report = json.loads(result.statistics.read_text(encoding="utf-8"))
        self.assertEqual(report["source_sha256"], review["source_sha256"])
        self.assertEqual(report["delta_sha256"], sha256(result.delta.read_bytes()).hexdigest())
        self.assertEqual(report["review"]["scenes"], review["scenes"])
        self.assertEqual(report["outside_aoi"], self.expected["outside_aoi"])
        self.assertEqual({k: v for k, v in report["aoi"].items() if k != "status"}, self.expected["aoi"])
        self.assertEqual(set(report["parcels"]), {"N", "S"})
        for key, actual in report["parcels"].items():
            self.assertEqual({k: v for k, v in actual.items() if k != "status"}, self.expected["parcels"][key])
        delta = self._gdal("read", result.delta)
        nodata = delta["nodata"]
        self.assertEqual(delta["crs"], "32650")
        self.assertEqual(delta["grid"], review["grid"]["affine"])
        self.assertEqual(delta["data"], [[nodata, nodata, 0, nodata], [0, 0, nodata, nodata],
                                        [0.25, 0.5, -0.25, nodata], [0.25, 0, 0, nodata]])
        second = self._run(review["review_token"], "repeat")
        self.assertEqual(result.delta.read_bytes(), second.delta.read_bytes())
        self.assertEqual(result.statistics.read_bytes(), second.statistics.read_bytes())
        at_boundary = self._inspect(low_coverage_below=0.50)
        same_delta = self._run(at_boundary["review_token"], "cutoff", low_coverage_below=0.50)
        cutoff_report = json.loads(same_delta.statistics.read_text(encoding="utf-8"))
        self.assertIs(cutoff_report["parcels"]["N"]["low_coverage"], False)
        self.assertEqual(same_delta.delta.read_bytes(), result.delta.read_bytes())
        self.assertEqual(self._snapshot(), before)

    def test_native_scl_nearest_masks_and_empty_coverage(self):
        source = self.root / "coarse_early.tif"
        copyfile(self.sample / "scl_native_20m.tif", source)
        self._gdal("native_a", source)
        a = SentinelScene(self.a.reflectance, source, 1, 2)
        review = self._inspect(a=a)
        self.assertEqual(review["scenes"]["a"]["scl"]["resampling"], "nearest")
        result = self._run(review["review_token"], a=a)
        report = json.loads(result.statistics.read_text(encoding="utf-8"))
        self.assertEqual(report["aoi"]["joint_valid"], 3)
        self.assertEqual(report["aoi"]["mean_delta"], 1/6)
        self.assertEqual(report["parcels"]["N"]["joint_valid"], 3)
        south = report["parcels"]["S"]
        self.assertEqual(south["status"], "no_valid_overlap")
        self.assertEqual(south["coverage"], 0)
        self.assertIs(south["low_coverage"], True)
        self.assertIsNone(south["mean_delta"])

    def test_invalid_bindings_and_stale_approval_do_not_publish(self):
        with self.assertRaisesRegex(RasterProcessingError, "date or product ID"):
            self._inspect(a=SentinelScene(self.a.reflectance, self.b.scl, 1, 2),
                          b=SentinelScene(self.b.reflectance, self.a.scl, 2, 1))
        with self.assertRaisesRegex(RasterProcessingError, "not verified as B04"):
            self._inspect(a=SentinelScene(self.a.reflectance, self.a.scl, 2, 1))
        shifted = self.root / "shifted.tif"
        copyfile(self.b.reflectance, shifted)
        self._gdal("shift", shifted)
        with self.assertRaisesRegex(RasterProcessingError, "same grid"):
            self._inspect(b=SentinelScene(shifted, self.b.scl, 2, 1))
        review = self._inspect()
        with self.assertRaisesRegex(RasterProcessingError, "changed after review"):
            self._run(review["review_token"], low_coverage_below=0.50)
        self._gdal("change", self.a.reflectance)
        with self.assertRaisesRegex(RasterProcessingError, "changed after review"):
            self._run(review["review_token"])
        self.assertFalse((self.root / "result").exists())


    def test_cutoff_only_reuse_does_not_dispatch_and_verifies_both_artifacts(self):
        review = self._inspect()
        baseline = self._run(review["review_token"])
        trusted_hash = baseline.statistics_sha256
        self.assertEqual(trusted_hash, sha256(baseline.statistics.read_bytes()).hexdigest())
        report = json.loads(baseline.statistics.read_text(encoding="utf-8"))
        revised = self._inspect(low_coverage_below=0.50)
        new_threshold = self._inspect(threshold=0.5, low_coverage_below=0.50)
        original_report = baseline.statistics.read_bytes()
        original_delta = baseline.delta.read_bytes()

        def reuse(output, token=revised["review_token"], **overrides):
            defaults = {"baseline": baseline, "baseline_statistics_sha256": trusted_hash,
                        "review_token": token, "parcel_id_field": "parcel_id", "low_coverage_below": .5}
            return reuse_sentinel_cutoff(self.a, self.b, *self.vectors, self.root / output,
                                         **(defaults | overrides))

        with patch("geopilot.remote_sensing.sentinel_parcels._dispatch", side_effect=AssertionError("raster ran")):
            result = reuse("reuse")
            self.assertEqual(result.delta.read_bytes(), original_delta)
            self.assertEqual(baseline.statistics.read_bytes(), original_report)
            reused = json.loads(result.statistics.read_text(encoding="utf-8"))
            self.assertEqual(reused["reuse"]["kind"], "coverage_cutoff_only")
            self.assertEqual(reused["reuse"]["previous_statistics_sha256"], trusted_hash)
            self.assertEqual(reused["review"]["low_coverage_below"], .5)
            self.assertEqual(reused["aoi"], report["aoi"])
            self.assertEqual(reused["parcels"]["N"], report["parcels"]["N"] | {"low_coverage": False})
            self.assertEqual(reused["parcels"]["S"], report["parcels"]["S"])
            with self.assertRaisesRegex(SentinelReuseUnavailable, "Only a change"):
                reuse("new_threshold", new_threshold["review_token"], threshold=.5)
            with self.assertRaisesRegex(RasterProcessingError, "changed after review") as stale:
                reuse("stale", review["review_token"])
            self.assertNotIsInstance(stale.exception, SentinelReuseUnavailable)
            baseline.statistics.write_bytes(original_report + b"\n")
            with self.assertRaisesRegex(SentinelReuseUnavailable, "statistics changed"):
                reuse("changed_report")
            baseline.statistics.write_bytes(original_report)
            baseline.delta.write_bytes(original_delta + b"tampered")
            with self.assertRaisesRegex(SentinelReuseUnavailable, "delta changed"):
                reuse("changed_delta")
        for failed in ("new_threshold", "stale", "changed_report", "changed_delta"):
            self.assertFalse((self.root / failed).exists())
