"""Opt-in V1→V2→V3 via the native form, real QProcess, and installed QGIS."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

try:
    from qgis.PyQt.QtCore import QTimer
    from qgis.PyQt.QtTest import QTest
    from qgis.PyQt.QtWidgets import QMessageBox
    from qgis.core import QgsApplication, QgsProject
except ImportError:
    QgsApplication = None

from examples.suitability.generate import generate
from geopilot.tools.processing import ProcessingBackend
from tests.qgis_test_profile import isolated_qgis_application


@skipUnless(
    QgsApplication is not None and os.environ.get("GEOPILOT_QGIS_ROOT"),
    "use isolated QGIS Python with GEOPILOT_QGIS_ROOT for native sidebar acceptance",
)
class NativeWorkflowAcceptance(TestCase):
    def test_baseline_river_road_history_and_confirmed_comparison(self):
        from apps.qgis_plugin.dock_widget import GeoPilotDock
        from apps.qgis_plugin.manifest import compare_runs

        with TemporaryDirectory(prefix="gp-ui-", dir=Path.home()) as temp:
            root = Path(temp).resolve()
            application = isolated_qgis_application()
            project = QgsProject.instance()
            dock = GeoPilotDock()
            dock.show()
            application.processEvents()
            count = [0]
            timer = QTimer()
            timer.timeout.connect(lambda: count.__setitem__(0, count[0] + 1))
            try:
                qgis_root = Path(os.environ["GEOPILOT_QGIS_ROOT"])
                context = generate(root / "data", ProcessingBackend(qgis_root))
                panel = dock.workflow_panel
                panel.context_field.setText(str(context))
                panel.intent_field.setText(str(context.with_name("intent.json")))
                panel.workspace_field.setText(str(root / "workspace"))
                panel.qgis_field.setText(str(qgis_root))
                panel.tolerance_source.setText("Synthetic projected metric grid")
                panel.activate.setChecked(True)

                def choose(combo, value):
                    index = combo.findData(value)
                    self.assertGreaterEqual(index, 0, value)
                    combo.setCurrentIndex(index)

                def wait_for_worker():
                    for _ in range(6000):
                        if panel.pending is None:
                            break
                        QTest.qWait(20)
                    self.assertIsNone(panel.pending, panel.status_label.text())

                def run(revision, area, reused, *, close_dock=False):
                    prior_ticks = count[0]
                    panel.run_button.click()
                    self.assertIsNotNone(panel.pending, panel.status_label.text())
                    self.assertFalse(panel.run_button.isEnabled())
                    if close_dock:
                        job = panel.pending
                        self.assertTrue(dock.isVisible())
                        self.assertTrue(dock.close())
                        self.assertFalse(dock.isVisible())
                        self.assertTrue(panel.runner.busy)
                        self.assertIs(panel.pending, job)
                    wait_for_worker()
                    if close_dock:
                        dock.show()
                        application.processEvents()
                        self.assertTrue(dock.isVisible())
                    self.assertGreater(count[0], prior_ticks, "the Qt event loop stopped while the job ran")
                    self.assertIn(f"{revision} validated", panel.status_label.text())
                    self.assertAlmostEqual(panel.rows[revision]["candidate_area_m2"], area, places=2)
                    self.assertEqual(panel.rows[revision]["node_counts"].get("reused", 0), reused)

                timer.start(20)
                run("V1", 670000, 0)
                self.assertEqual(panel.parent.currentData(), "V1")
                choose(panel.river_action, "set")
                choose(panel.river_dataset, "river_centerline")
                self.assertIn("centreline", panel.river_note.text())
                panel.coverage.setChecked(True)
                run("V2", 470000, 7, close_dock=True)
                self.assertEqual(panel.parent.currentData(), "V2")
                panel.edit_roads.setChecked(True)
                panel.road_distance.setValue(800)
                choose(panel.sort_area, "descending")
                run("V3", 570000, 4)
                self.assertIn("V3", panel.active_label.text())
                self.assertEqual(project.count(), 0, "execution may not load a map layer")

                panel.history_button.click()
                wait_for_worker()
                self.assertEqual(list(panel.rows), ["V1", "V2", "V3"])
                choose(panel.result_history, "V1")
                panel.preview_a.click()
                self.assertIs(dock.tabs.currentWidget(), dock.comparison_panel)
                choose(panel.result_history, "V3")
                panel.preview_b.click()
                self.assertEqual(compare_runs(dock.preview, dock.other).area_delta_m2, -100000)
                with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
                    dock.load_both_button.click()
                for _ in range(400):
                    if dock.task is None:
                        break
                    QTest.qWait(20)
                self.assertEqual(project.count(), 2, dock.message_label.text())
                self.assertTrue(all(layer.readOnly() for layer in project.mapLayers().values()))
                self.assertFalse(project.fileName())
            finally:
                timer.stop()
                project.clear()
                dock.dispose()
                dock.close()
                dock.deleteLater()
                application.processEvents()

