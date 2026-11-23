from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from geopilot.storage.revisions import RevisionStore, WorkflowRevision


class RevisionStoreTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "versions.sqlite"
        self.store = RevisionStore(self.path)
        self.v1 = WorkflowRevision(
            task_id="site", revision_id="V1", parent_revision_id=None,
            workflow={"schema_version": 1, "nodes": ["base_candidates"]},
            input_snapshot={"roads": {"path": "inputs/roads.gpkg", "content": "roads-a"}},
            input_fingerprints={"roads": "a" * 64},
            run_id="run-1", status="succeeded",
            run_manifest={"nodes": [{"node_id": "base_candidates", "status": "succeeded", "sha256": "b" * 64}]},
            quality_report={"valid": True},
        )
        self.v2 = replace(
            self.v1, revision_id="V2", run_id="run-2", parent_revision_id="V1",
            impact={"recompute": ["river_buffer", "exclude_rivers"], "reuse_candidates": ["base_candidates"]},
        )

    def test_persists_parent_chain_provenance_and_snapshot_defensively(self):
        original_node = self.v1.workflow["nodes"][0]
        committed = self.store.record(self.v1, activate=True)
        self.store.record(self.v2, activate=True)
        self.v1.workflow["nodes"][0] = "tampered after record"
        reopen = RevisionStore(self.path)
        self.assertEqual(reopen.active("site").revision_id, "V2")
        previous = reopen.get("site", "V1")
        self.assertEqual(previous.workflow["nodes"], [original_node])
        self.assertEqual(previous.input_fingerprints, {"roads": "a" * 64})
        self.assertEqual(previous.run_manifest["nodes"][0]["sha256"], "b" * 64)
        self.assertEqual(previous.created_at, committed.created_at)
        self.assertEqual([item.revision_id for item in reopen.lineage("site", "V2")], ["V1", "V2"])
        previous.workflow["nodes"].append("caller local change")
        self.assertEqual(reopen.get("site", "V1").workflow["nodes"], [original_node])

    def test_failed_run_is_auditable_and_does_not_move_active_pointer(self):
        self.store.record(self.v1, activate=True)
        failure = replace(self.v2, status="failed", error="river layer missing")
        self.store.record(failure)
        self.assertEqual(self.store.active("site").revision_id, "V1")
        self.assertEqual(self.store.get("site", "V2").error, "river layer missing")
        with self.assertRaises(ValueError):
            self.store.set_active("site", "V2")
        with self.assertRaises(ValueError):
            self.store.record(replace(failure, revision_id="V3", run_id="run-3"), activate=True)
        self.assertIsNone(self.store.get("site", "V3"))

    def test_branching_and_rollback_keep_prior_history(self):
        self.store.record(self.v1, activate=True)
        self.store.record(self.v2, activate=True)
        self.store.set_active("site", "V1")
        branch = replace(self.v2, revision_id="alt", run_id="branch-run")
        self.store.record(branch, activate=True)
        self.assertEqual(self.store.active("site").revision_id, "alt")
        self.assertEqual([item.revision_id for item in self.store.list("site")], ["V1", "V2", "alt"])
        self.assertEqual([item.revision_id for item in self.store.lineage("site", "alt")], ["V1", "alt"])

    def test_duplicate_ids_or_runs_and_missing_or_cross_task_parents_are_rejected(self):
        self.store.record(self.v1)
        self.assertIsNone(self.store.active("site"))
        for invalid in (
            replace(self.v1, run_id="different-run"),
            replace(self.v2, run_id=self.v1.run_id),
            replace(self.v2, parent_revision_id="missing"),
            replace(self.v2, task_id="another-task"),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.store.record(invalid)
        self.assertEqual([item.revision_id for item in self.store.list("site")], ["V1"])
        self.assertEqual(self.store.list("another-task"), ())
