"""Offline fixture contract and optional real-QGIS end-to-end verification."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


DEMO = Path(__file__).resolve().parents[1] / "scripts" / "demo_remote_sensing.py"
QGIS_ROOT = os.environ.get("GEOPILOT_RS_QGIS_ROOT")


def _python(*args):
    return subprocess.run(
        [sys.executable, "-B", *map(str, args)],
        encoding="utf-8", errors="replace", capture_output=True, check=False, timeout=120,
    )


class RemoteSensingDemoTests(unittest.TestCase):
    def test_refuses_existing_directory_before_loading_gdal(self):
        with TemporaryDirectory(prefix="gp-rs-demo-") as temporary:
            directory = Path(temporary)
            guard = directory / "scene_a.tif"
            guard.write_bytes(b"already here")
            result = _python(DEMO, directory)
            self.assertEqual(result.returncode, 1)
            self.assertIn("directory already exists", result.stderr)
            self.assertEqual(guard.read_bytes(), b"already here")
            self.assertEqual(list(directory.iterdir()), [guard])

    @unittest.skipUnless(QGIS_ROOT, "set GEOPILOT_RS_QGIS_ROOT to verify the demo with real QGIS")
    def test_fixture_passes_real_ndvi_cli_verification(self):
        with TemporaryDirectory(prefix="gp-rs-demo-") as temporary:
            root = Path(temporary)
            directory = root / "input"
            generated = _python(DEMO, directory, "--qgis-root", QGIS_ROOT)
            self.assertEqual(generated.returncode, 0, generated.stderr)
            self.assertEqual(set(path.name for path in directory.iterdir()),
                             {"scene_a.tif", "scene_b.tif", "intent.json", "context.json", "expected.json"})
            inputs_before = {path.name: path.read_bytes() for path in directory.iterdir()}
            input_flags = ("--context", directory / "context.json", "--intent", directory / "intent.json")

            plan = _python("-m", "geopilot", "remote-sensing", "plan", *input_flags)
            self.assertEqual(plan.returncode, 0, plan.stderr)
            self.assertEqual(len(json.loads(plan.stdout)["execution_order"]), 5)
            run = _python("-m", "geopilot", "remote-sensing", "run", *input_flags,
                          "--workspace", root / "result", "--qgis-root", QGIS_ROOT, "--cache")
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            run_payload = json.loads(run.stdout)
            self.assertEqual(run_payload["status"], "succeeded")
            self.assertEqual(len(run_payload["outputs"]), 5)
            report = json.loads(Path(run_payload["quality_report"]["path"]).read_text(encoding="utf-8"))
            expected = json.loads((directory / "expected.json").read_text(encoding="utf-8"))
            self.assertEqual(expected["class_counts"], {"decrease": 3, "stable": 6, "increase": 3})
            self.assertEqual(expected["common_valid_pixels"], 12)
            self.assertEqual(expected["unknown_pixels"], 4)

            def assert_subset(actual, subset):
                for key, value in subset.items():
                    if isinstance(value, dict):
                        assert_subset(actual[key], value)
                    else:
                        self.assertEqual(actual[key], value, key)

            assert_subset(report, expected)
            self.assertEqual({path.name: path.read_bytes() for path in directory.iterdir()}, inputs_before)


if __name__ == "__main__":
    unittest.main()

