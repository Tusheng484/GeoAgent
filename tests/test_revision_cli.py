from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import unittest

from geopilot.cli import main
from geopilot.execution.cache import sha256_file
from geopilot.storage.revisions import RevisionStore
from tests import test_revision_execution as fixture


class RevisionCliTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        source = root / "d"
        source.mkdir()
        self.work = root / "w"
        self.context = source / "context.json"
        self.intent = source / "intent.json"
        data = []
        for name, geometry in (
            ("study_area", "polygon"), ("roads", "line"), ("dem", "raster"),
            ("built_up", "polygon"), ("rivers", "line"),
        ):
            path = source / (name + (".tif" if name == "dem" else ".gpkg"))
            path.write_text(name, encoding="utf-8")
            extra = {"vertical_unit": "m", "nodata": -9999} if name == "dem" else {}
            if name == "roads":
                extra["fields"] = ["class"]
            data.append({"id": name, "geometry": geometry, "version": "1", "path": path.name,
                         "crs": "EPSG:32650", "role": name, **extra})
        self.context.write_text(json.dumps({"datasets": data, "working_crs": "EPSG:32650"}), encoding="utf-8")
        self.intent.write_text(json.dumps({
            "task": "suitability", "roads_within_m": 500, "slope_max_degrees_exclusive": 15,
            "road_class_field": "class", "primary_road_classes": ["primary"], "exclude_existing_development": True,
        }), encoding="utf-8")
        for target, replacement in (
            ("ProcessingBackend", lambda *args, **kwargs: fixture.FakeProcessing()),
            ("make_suitability_validator", lambda **kwargs: fixture.RevisionExecutionTests.validator(True)),
        ):
            guard = patch(f"geopilot.revision_cli.{target}", side_effect=replacement)
            guard.start()
            self.addCleanup(guard.stop)

    def invoke(self, subcommand, *options, processing=True):
        argv = ["revision", subcommand, "--workspace", str(self.work), "--task", "demo", *options]
        if processing:
            argv += ["--tolerance-m2", "0.01", "--tolerance-source", "synthetic"]
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = main(argv)
        return result, json.loads(stdout.getvalue()) if stdout.getvalue() else None, stderr.getvalue()

    def init(self):
        return self.invoke("init", "--revision", "V1", "--context", str(self.context),
                           "--intent", str(self.intent), "--activate")

    def test_init_and_cumulative_apply_preserve_outputs_and_active_pointer(self):
        rc, v1, error = self.init()
        self.assertEqual(rc, 0, error)
        self.assertEqual(v1["active_revision"], "V1")
        source = self.context.with_name("roads.gpkg")
        source.write_bytes(b"changed original road; historical application must not read this")
        rc, v2, error = self.invoke(
            "apply", "--revision", "V2", "--parent", "V1", "--context", str(self.context),
            "--river-dataset", "rivers", "--confirm-river-coverage",
        )
        self.assertEqual(rc, 0, error)
        self.assertEqual(v2["parent_revision"], "V1")
        self.assertEqual(v2["active_revision"], "V1")
        rc, v3, error = self.invoke(
            "apply", "--revision", "V3", "--parent", "V2", "--roads-within-m", "800",
            "--sort-area", "descending", "--activate",
        )
        self.assertEqual(rc, 0, error)
        self.assertEqual(v3["active_revision"], "V3")
        store = RevisionStore(self.work / "index.sqlite")
        self.assertEqual(store.get("demo", "V1").input_fingerprints["roads"],
                         store.get("demo", "V3").input_fingerprints["roads"])
        for result in (v1, v2, v3):
            self.assertEqual(sha256_file(Path(result["outputs"]["validate_candidates"]["path"])),
                             result["outputs"]["validate_candidates"]["sha256"])
        rc, history, error = self.invoke("history", processing=False)
        self.assertEqual(rc, 0, error)
        self.assertEqual([row["revision"] for row in history["revisions"]], ["V1", "V2", "V3"])

    def test_missing_or_corrupt_retained_snapshot_fails_closed(self):
        self.assertEqual(self.init()[0], 0)
        store = RevisionStore(self.work / "index.sqlite")
        snapshot = Path(store.get("demo", "V1").input_snapshot["roads"]["snapshot_path"])
        snapshot.write_bytes(b"corrupt")
        rc, _, error = self.invoke("apply", "--revision", "V2", "--parent", "V1", "--roads-within-m", "800")
        self.assertEqual(rc, 1)
        self.assertIn("roads", error)
        self.assertIn("snapshot", error)
        self.assertIsNone(store.get("demo", "V2"))
        self.assertEqual(store.active("demo").revision_id, "V1")

    def test_failed_initial_validation_is_recorded_and_can_be_retried(self):
        with patch("geopilot.revision_cli.make_suitability_validator", return_value=fixture.RevisionExecutionTests.validator(False)):
            rc, failed, _ = self.init()
        self.assertEqual(rc, 1)
        self.assertEqual(failed["status"], "failed")
        self.assertIsNone(failed["active_revision"])
        rc, retry, error = self.invoke(
            "init", "--revision", "V1-retry", "--context", str(self.context),
            "--intent", str(self.intent), "--activate",
        )
        self.assertEqual(rc, 0, error)
        self.assertEqual(retry["active_revision"], "V1-retry")
        history = self.invoke("history", processing=False)[1]
        self.assertEqual([row["status"] for row in history["revisions"]], ["failed", "succeeded"])

    def test_malformed_or_unconfirmed_edits_do_not_create_history(self):
        for args in (
            ("--river-dataset", "rivers", "--context", str(self.context)),
            ("--confirm-river-coverage", "--roads-within-m", "800"),
            ("--roads-within-m", "nan"),
            (),
        ):
            with self.subTest(args=args):
                rc, _, error = self.invoke("apply", "--revision", "V2", "--parent", "V1", *args)
                self.assertEqual(rc, 1)
                self.assertTrue(error)
                self.assertFalse((self.work / "index.sqlite").exists())
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
            main(["revision", "apply", "--revision", "V2"])
        self.assertEqual(error.exception.code, 2)
