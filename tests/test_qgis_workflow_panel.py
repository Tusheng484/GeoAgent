"""Offscreen native workflow form tests; no network, live profile or model."""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

try:
    from qgis.PyQt.QtCore import QObject, pyqtSignal
    from qgis.core import QgsApplication
except ImportError:
    QgsApplication = None

if QgsApplication is not None:
    from apps.qgis_plugin.workflow_panel import WorkflowPanel
    from tests.qgis_test_profile import isolated_qgis_application

    class FakeRunner(QObject):
        status_changed = pyqtSignal(str)
        finished = pyqtSignal(object)

        def __init__(self):
            super().__init__()
            self.jobs = []
            self.busy = False

        def start(self, job):
            self.busy = True
            self.jobs.append(job)
            self.status_changed.emit("running")

        def finish(self, *, ok=True, payload=None, error=None, manifest=None):
            self.busy = False
            self.finished.emit(SimpleNamespace(ok=ok, payload=payload, error=error, manifest=manifest))


@unittest.skipIf(QgsApplication is None, "requires isolated QGIS Python")
class WorkflowPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = isolated_qgis_application()

    def setUp(self):
        self.directory = TemporaryDirectory(prefix="gp-form-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.workspace = self.root / "work"
        self.context = self.root / "context.json"
        self.context.write_text(json.dumps({
            "datasets": [
                {"id": "centre", "geometry": "line", "role": "rivers"},
                {"id": "surface", "geometry": "polygon", "role": "river"},
                {"id": "unrelated", "geometry": "line", "role": "roads"},
            ],
        }), encoding="utf-8")
        self.intent = self.root / "intent.json"
        self.intent.write_text("{}", encoding="utf-8")
        self.jobs = FakeRunner()
        self.panel = WorkflowPanel(runner=self.jobs)
        self.addCleanup(self.panel.deleteLater)
        self.panel.python_field.setText(sys.executable)
        self.panel.qgis_field.clear()
        self.panel.workspace_field.setText(str(self.workspace))
        self.panel.context_field.setText(str(self.context))
        self.panel.intent_field.setText(str(self.intent))
        self.panel.tolerance_source.setText("synthetic metric fixtures")
        self.panel._refresh_rivers()

    def result(self, revision, *, active=None, status="succeeded", reuse=0, run_id=None):
        rid = run_id or (revision.lower() + "-run")
        return {
            "task": "suitability", "revision": revision, "active_revision": active, "status": status,
            "run_id": rid, "error": None, "validation_passed": status == "succeeded",
            "node_counts": {"reused": reuse}, "candidate_area_m2": 670000,
            "manifest": str(self.workspace / "rt" / "runs" / rid / "run.json"),
        }

    def choose(self, combo, key):
        index = combo.findData(key)
        self.assertGreaterEqual(index, 0, key)
        combo.setCurrentIndex(index)

    def test_baseline_then_revision_with_coverage_and_road_edits(self):
        form = self.panel
        form.run_button.click()
        job = self.jobs.jobs[-1]
        self.assertEqual(job.action, "init")
        self.assertEqual(job.intent, self.intent)
        self.assertEqual(job.context, self.context)
        self.assertFalse(job.activate)
        self.assertFalse(form.run_button.isEnabled())
        self.assertIn("Running", form.status_label.text())

        baseline = self.result("V1")
        self.jobs.finish(payload=baseline, manifest=Path(baseline["manifest"]))
        self.assertEqual(form.mode.currentData(), "apply")
        self.assertEqual(form.parent.currentData(), "V1")
        self.assertEqual(form.revision_field.text(), "V2")
        self.choose(form.river_action, "set")
        self.choose(form.river_dataset, "centre")
        self.assertEqual(form.river_dataset.count(), 3)  # placeholder + only eligible river sources
        form.run_button.click()
        self.assertIn("Confirm river coverage", form.status_label.text())
        self.assertEqual(len(self.jobs.jobs), 1)
        form.coverage.setChecked(True)
        form.river_distance.setValue(125)
        self.assertFalse(form.coverage.isChecked())
        form.coverage.setChecked(True)
        form.run_button.click()
        job = self.jobs.jobs[-1]
        self.assertEqual((job.action, job.parent_revision_id, job.river_dataset), ("apply", "V1", "centre"))
        self.assertTrue(job.confirm_river_coverage)
        self.assertEqual(job.river_distance_m, 125)
        revised = self.result("V2", reuse=7, active="V2")
        self.jobs.finish(payload=revised, manifest=Path(revised["manifest"]))
        self.assertEqual(form.parent.currentData(), "V2")
        self.assertEqual(form.revision_field.text(), "V3")
        self.assertIn("7 reused", form.status_label.text())
        self.assertFalse(form.coverage.isChecked())
        form.edit_roads.setChecked(True)
        form.road_distance.setValue(800)
        self.choose(form.sort_area, "descending")
        form.run_button.click()
        job = self.jobs.jobs[-1]
        self.assertEqual((job.parent_revision_id, job.roads_within_m, job.sort_area), ("V2", 800, "descending"))
        self.assertIsNone(job.context)
        self.assertIsNone(job.river_dataset)
        self.jobs.finish(ok=False, error="bad inputs")
        self.assertIn("bad inputs", form.status_label.text())
        self.assertTrue(form.run_button.isEnabled())
        self.assertEqual(form.parent.currentData(), "V2")

    def test_history_filters_parents_and_does_not_reuse_different_workspace(self):
        form = self.panel
        form.history_button.click()
        self.assertEqual(self.jobs.jobs[-1].action, "history")
        good, bad = self.result("V1"), self.result("V2", status="failed")
        self.jobs.finish(payload={"task": "suitability", "active_revision": "V1", "revisions": [good, bad]})
        self.assertEqual(form.parent.findData("V1") >= 0, True)
        self.assertEqual(form.parent.findData("V2"), -1)
        self.assertGreaterEqual(form.result_history.findData("V2"), 0)
        self.assertIn("V1", form.active_label.text())
        form.workspace_field.setText(str(self.root / "another"))
        self.assertEqual(form.parent.findData("V1"), -1)
        self.assertEqual(form.result_history.findData("V1"), -1)

    def test_preview_request_only_uses_verified_manifest_inside_selected_workspace(self):
        from tests.test_qgis_dock import run_file

        form = self.panel
        good = self.result("V1", run_id="verified")
        valid_dir = Path(good["manifest"]).parent
        valid_dir.mkdir(parents=True)
        manifest, _, _ = run_file(valid_dir, run_id="verified")
        bad = self.result("V2", run_id="outside")
        bad["manifest"] = str(self.root / "outside" / "run.json")
        form.history_button.click()
        self.jobs.finish(payload={"task": "suitability", "revisions": [good, bad]})
        receiving = []
        form.preview_requested.connect(lambda path, comparison: receiving.append((path, comparison)))
        self.choose(form.result_history, "V1")
        form.preview_b.click()
        self.assertEqual(receiving, [(manifest, True)])
        self.choose(form.result_history, "V2")
        self.assertFalse(form.preview_a.isEnabled())
        form.preview_a.click()
        self.assertEqual(receiving, [(manifest, True)])

