"""Real local QGIS/OSGeo verification for the shared remote-sensing DAG."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory, mkdtemp
import unittest

from geopilot.cli import main
from geopilot.execution.cache import sha256_file


_MAKE_FIXTURE = r"""
import os
from pathlib import Path
import struct
import sys
if os.name == "nt":
    dlls = os.add_dll_directory(sys.argv[2])
from osgeo import gdal, osr
gdal.UseExceptions()
folder = Path(sys.argv[1])
crs = osr.SpatialReference()
crs.ImportFromEPSG(32650)
for name, bands, east in (
    ("a", ([1, 1, 2, -9999], [3, 1, 2, 1]), 500000),
    ("b", ([2, 3, 1, 1], [2, 1, 3, 1]), 500000),
    ("shifted", ([2, 3, 1, 1], [2, 1, 3, 1]), 500001),
):
    tif = gdal.GetDriverByName("GTiff").Create(str(folder / (name + ".tif")), 2, 2, 2, gdal.GDT_Int16)
    tif.SetProjection(crs.ExportToWkt())
    tif.SetGeoTransform((east, 10, 0, 3400000, 0, -10))
    for band_number, values in enumerate(bands, 1):
        band = tif.GetRasterBand(band_number)
        band.SetNoDataValue(-9999)
        band.SetScale(0.1)
        band.WriteRaster(0, 0, 2, 2, struct.pack("=4h", *values))
        band = None
    tif = None
"""


@unittest.skipUnless(os.environ.get("GEOPILOT_RS_QGIS_ROOT"), "set GEOPILOT_RS_QGIS_ROOT to a local QGIS installation")
class RemoteSensingWorkflowTests(unittest.TestCase):
    def test_cold_warm_and_shifted_inputs_through_the_cli(self):
        evidence = os.environ.get("GEOPILOT_RS_EVIDENCE_ROOT")
        if evidence:
            root = Path(mkdtemp(dir=evidence, prefix="rs-dag-")).resolve()
        else:
            temporary = TemporaryDirectory(prefix="rs-dag-")
            self.addCleanup(temporary.cleanup)
            root = Path(temporary.name).resolve()
        source = root / "src"
        source.mkdir()
        qgis_root = Path(os.environ["GEOPILOT_RS_QGIS_ROOT"]).resolve()
        self._make_rasters(source, qgis_root)
        crs = "EPSG:32650"
        datasets = [
            {"id": "early", "geometry": "raster", "role": "scene_a", "version": "synthetic-1", "path": "a.tif", "crs": crs},
            {"id": "late", "geometry": "raster", "role": "scene_b", "version": "synthetic-1", "path": "b.tif", "crs": crs},
        ]
        context = source / "context.json"
        shift = source / "shift.json"
        intent = source / "intent.json"
        context.write_text(json.dumps({"working_crs": crs, "datasets": datasets}), encoding="utf-8")
        shift.write_text(json.dumps({"working_crs": crs, "datasets": [datasets[0], datasets[1] | {"path": "shifted.tif"}]}),
                         encoding="utf-8")
        intent.write_text(json.dumps({
            "task": "ndvi_change", "scene_a": {"dataset_id": "early", "red_band": 1, "nir_band": 2},
            "scene_b": {"dataset_id": "late", "red_band": 2, "nir_band": 1}, "threshold": 0.3,
        }), encoding="utf-8")
        source_sha = {file.name: sha256_file(file) for file in source.glob("*.tif")}
        workspace = root / "rt"

        def run(action, selected=context):
            stdout, stderr = StringIO(), StringIO()
            args = ["remote-sensing", action, "--context", str(selected), "--intent", str(intent)]
            if action == "run":
                args += ["--qgis-root", str(qgis_root), "--workspace", str(workspace), "--cache"]
            with redirect_stdout(stdout), redirect_stderr(stderr):
                result = main(args)
            return result, json.loads(stdout.getvalue()) if stdout.getvalue() else {}, stderr.getvalue()

        code, plan, error = run("plan")
        self.assertEqual(code, 0, error)
        self.assertEqual(plan["difference"], "B_minus_A")
        self.assertEqual(len(plan["execution_order"]), 5)
        summaries = []
        for expected_reuse in (0, 4):
            code, result, error = run("run")
            self.assertEqual(code, 0, error or result.get("error"))
            marker = json.loads(Path(result["manifest"]).read_text(encoding="utf-8"))
            self.assertEqual(marker["registry_version"], "remote-sensing-1")
            self.assertEqual(sum(node["status"] == "reused" for node in marker["nodes"]), expected_reuse)
            self.assertEqual(len(result["outputs"]), 5)
            for artifact in result["outputs"].values():
                self.assertEqual(sha256_file(Path(artifact["path"])), artifact["sha256"])
            for source_record in marker["source_fingerprints"].values():
                self.assertEqual(sha256_file(Path(source_record["snapshot_path"])), source_record["sha256"])
            report = result["quality_report"]
            self.assertEqual(report["sha256"], result["outputs"]["ndvi_statistics"]["sha256"])
            report_payload = json.loads(Path(report["path"]).read_text(encoding="utf-8"))
            self.assertTrue(report_payload["qa"]["passed"])
            self.assertEqual(report_payload["common_valid_pixels"], 3)
            self.assertEqual(report_payload["unknown_pixels"], 1)
            self.assertEqual(report_payload["class_counts"], {"decrease": 2, "stable": 0, "increase": 1})
            summaries.append({name: artifact["sha256"] for name, artifact in result["outputs"].items()})
        self.assertEqual(summaries[0], summaries[1])

        code, failure, error = run("run", shift)
        self.assertEqual(code, 1, error)
        self.assertEqual(failure["status"], "failed")
        self.assertIn("same affine grid", failure["error"])
        self.assertEqual(failure["outputs"], {})
        marker = json.loads(Path(failure["manifest"]).read_text(encoding="utf-8"))
        self.assertTrue(all(node["status"] == "skipped" for node in marker["nodes"]))
        self.assertEqual({file.name: sha256_file(file) for file in source.glob("*.tif")}, source_sha)
        print(f"NDVI DAG: 3 common valid, 2 decreases, 1 increase, 1 unknown; evidence {root}")

    def _make_rasters(self, target: Path, qgis_root: Path):
        executables = list(qgis_root.glob("apps/Python3*/python.exe"))
        self.assertEqual(len(executables), 1, "Expected a single QGIS Python SDK")
        env = {**os.environ, "PATH": os.pathsep.join((str(qgis_root / "bin"), os.environ.get("PATH", ""))),
               "PROJ_DATA": str(qgis_root / "share" / "proj"), "PYTHONIOENCODING": "utf-8"}
        env.pop("PYTHONHOME", None)
        result = subprocess.run(
            [str(executables[0]), "-I", "-X", "utf8", "-B", "-c", _MAKE_FIXTURE, str(target), str(qgis_root / "bin")],
            timeout=120, env=env, capture_output=True, encoding="utf-8", check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
