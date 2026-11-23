from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from geopilot.domain.workflow import Dataset, InputRef, Node, Workflow
from geopilot.execution.cache import NodeCache, sha256_file
from geopilot.execution.revision_execution import execute_revision
from geopilot.storage.revisions import RevisionStore


class FakeProcessing:
    """Deterministic file-copy backend; these tests do not assert GIS semantics."""

    def versions(self):
        return {"qgis": "test"}

    def inspect_dataset(self, dataset, expected_crs, run_dir):
        pass

    def execute(self, node, inputs, output):
        output.write_bytes(next(iter(inputs.values())).read_bytes())


class RevisionExecutionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        source_root = root / "data"
        source_root.mkdir()
        file = source_root / "source.gpkg"
        file.write_bytes(b"fixture bytes")
        crs = "EPSG:32650"
        dataset = Dataset("dataset", "polygon", "1", file, crs)
        source = InputRef("dataset", dataset.id)
        buffer = Node("buffer", "buffer", (("input", source),), (("distance_m", 100),))
        validate = Node(
            "validate", "validate_suitability",
            (("candidate", InputRef("node", "buffer")), ("study_area", source), ("roads", source),
             ("slope_mask", source), ("built_up", source)),
        )
        self.workflow = Workflow((dataset,), (buffer, validate), ("validate",), crs, source_root)
        self.workspace = root / "work"
        self.options = {
            "store": RevisionStore(self.workspace / "index.sqlite"), "task_id": "test-site",
            "backend": FakeProcessing(), "cache": NodeCache(self.workspace / "cache"),
        }

    @staticmethod
    def validator(passed):
        def report(_node, _sources, output):
            output.with_suffix(".validation.json").write_text(
                json.dumps({"passed": passed, "checks": [{"code": "fixture_check", "passed": passed}]}),
                encoding="utf-8",
            )
        return report

    def run_version(self, revision_id, **kwargs):
        return execute_revision(self.workflow, self.workspace, revision_id=revision_id, **(self.options | kwargs))

    def test_validated_success_with_hash_verified_output_can_activate(self):
        revision = self.run_version("V1", activate=True, validator=self.validator(True))
        next_revision = self.run_version("V2", parent_revision_id="V1", validator=self.validator(True))
        store = self.options["store"]
        self.assertEqual(store.active("test-site").revision_id, "V1")
        self.assertEqual(next_revision.status, "succeeded")
        self.assertEqual(next_revision.input_fingerprints, revision.input_fingerprints)
        self.assertTrue(next_revision.quality_report["passed"])
        self.assertEqual(next_revision.impact["reuse_candidates"], ["buffer", "validate"])
        self.assertEqual(next_revision.run_manifest["nodes"][0]["reused_from_run_id"], revision.run_id)
        self.assertEqual(next_revision.run_manifest["nodes"][1]["status"], "succeeded")
        for item in (revision, next_revision):
            output = item.run_manifest["outputs"]["validate"]
            self.assertEqual(sha256_file(Path(output["path"])), output["sha256"])

    def test_failed_checks_and_missing_checks_do_not_activate(self):
        self.run_version("V1", activate=True, validator=self.validator(True))
        for name, validator in (("V2", self.validator(False)), ("V3", None)):
            result = self.run_version(name, parent_revision_id="V1", activate=True, validator=validator)
            self.assertEqual(result.status, "failed")
            self.assertIn("validation", result.error.lower())
            self.assertEqual(self.options["store"].active("test-site").revision_id, "V1")

    def test_cancel_is_retained_and_duplicate_or_unknown_parent_does_not_run(self):
        cancelled = self.run_version("V1", cancel=lambda: True, activate=True)
        self.assertEqual(cancelled.status, "cancelled")
        self.assertIsNone(self.options["store"].active("test-site"))
        before = set((self.workspace / "runs").iterdir())
        for name, parent in (("V1", None), ("V2", "unknown")):
            with self.assertRaises(ValueError):
                self.run_version(name, parent_revision_id=parent)
        self.assertEqual(before, set((self.workspace / "runs").iterdir()))

    def test_wrong_cached_kind_is_recomputed_and_accepted(self):
        baseline = self.run_version("V1", validator=self.validator(True))
        buffer = baseline.run_manifest["nodes"][0]
        cache_manifest = self.options["cache"].root / buffer["cache_key"] / "entry.json"
        payload = json.loads(cache_manifest.read_text(encoding="utf-8"))
        payload["kind"] = "raster"
        cache_manifest.write_text(json.dumps(payload), encoding="utf-8")
        repaired = self.run_version("V2", parent_revision_id="V1", validator=self.validator(True), activate=True)
        self.assertEqual(repaired.status, "succeeded")
        self.assertEqual(repaired.run_manifest["nodes"][0]["status"], "succeeded")
        self.assertEqual(self.options["store"].active("test-site").revision_id, "V2")
