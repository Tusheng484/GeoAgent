"""Unit and offscreen PyQGIS coverage for the read-only run inspector."""

from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from apps.qgis_plugin.manifest import ArtifactError, compare_runs, inspect_run, verify_candidate

try:
    from qgis.PyQt.QtCore import Qt
    from qgis.PyQt.QtTest import QTest
    from qgis.PyQt.QtWidgets import QMainWindow, QMessageBox
    from qgis.core import QgsApplication, QgsProject
    from tests.qgis_test_profile import isolated_qgis_application
except ImportError:
    QgsApplication = None


def artifact(path, kind):
    data = path.read_bytes()
    return {"kind": kind, "path": str(path), "sha256": sha256(data).hexdigest(), "size": len(data)}


def run_file(directory, *, passed=True, status="succeeded", gpkg=None, run_id="fixture-run",
             area=16, count=None, epsg=32650):
    run = directory / "run.json"
    gpkg = gpkg or directory / "validate_candidates.gpkg"
    if not gpkg.exists():
        gpkg.write_bytes(b"synthetic bytes for manifest checks")
    qa = directory / "validate_candidates.validation.json"
    qa.write_text(json.dumps({
        "passed": passed, "candidate_area_m2": area,
        "checks": [{"code": "within_aoi", "passed": passed}],
        "working_epsg": epsg,
    }), encoding="utf-8")
    output = artifact(gpkg, "polygon")
    content = {
        "schema_version": 1, "run_id": run_id, "status": status,
        "working_crs": f"EPSG:{epsg}", "error": None,
        "outputs": {"validate_candidates": output},
        "nodes": [{
            "node_id": "validate_candidates", "status": "succeeded",
            "artifact": output, "validation_report": artifact(qa, "validation_report"),
        }],
    }
    if count is not None:
        summary = directory / "area_summary.json"
        summary.write_text(json.dumps({
            "schema_version": 1, "unit": "m²", "feature_count": count,
        }), encoding="utf-8")
        stats = artifact(summary, "json")
        content["outputs"]["area_summary"] = stats
        content["nodes"].append({"node_id": "area_summary", "status": "succeeded", "artifact": stats})
    run.write_text(json.dumps(content), encoding="utf-8")
    return run, gpkg, qa


class RunManifestTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="gp-dock-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()

    def test_successful_audited_artifact_is_eligible_then_checked_against_bytes(self):
        path, gpkg, _ = run_file(self.root)
        preview = inspect_run(path)
        self.assertEqual(preview.run_id, "fixture-run")
        self.assertTrue(preview.can_load)
        self.assertEqual(preview.area_m2, 16)
        self.assertEqual(verify_candidate(preview).path, gpkg)
        gpkg.write_bytes(b"tampered")
        with self.assertRaisesRegex(ArtifactError, "integrity"):
            verify_candidate(preview)

    def test_failed_qa_cannot_enable_loading(self):
        path, _, _ = run_file(self.root, passed=False)
        preview = inspect_run(path)
        self.assertFalse(preview.can_load)
        self.assertEqual(preview.quality_status, "failed")

    def test_missing_or_modified_report_does_not_pass(self):
        path, _, qa = run_file(self.root)
        qa.write_text('{"passed":true}', encoding="utf-8")
        preview = inspect_run(path)
        self.assertFalse(preview.can_load)
        self.assertEqual(preview.quality_status, "unavailable")

    def test_reported_run_failure_never_offers_load_even_with_passed_qa(self):
        path, _, _ = run_file(self.root, status="failed")
        self.assertFalse(inspect_run(path).can_load)

    def test_path_outside_run_directory_is_refused(self):
        outside = self.root / "unrelated.gpkg"
        outside.write_bytes(b"outside artifact")
        run_dir = self.root / "run"
        run_dir.mkdir()
        path, _, _ = run_file(run_dir, gpkg=outside)
        self.assertFalse(inspect_run(path).can_load)

    def test_comparison_uses_ordered_areas_and_verified_counts(self):
        other = self.root / "other"
        other.mkdir()
        baseline, _, _ = run_file(self.root, run_id="baseline", area=100, count=3)
        revised, _, _ = run_file(other, run_id="revised", area=75, count=2)
        earlier, later = inspect_run(baseline), inspect_run(revised)
        comparison = compare_runs(earlier, later)
        self.assertEqual((earlier.feature_count, later.feature_count), (3, 2))
        self.assertEqual(comparison.area_delta_m2, -25)
        self.assertEqual(comparison.feature_delta, -1)
        self.assertEqual(compare_runs(later, earlier).area_delta_m2, 25)
        (other / "area_summary.json").write_text('{"feature_count":0}', encoding="utf-8")
        self.assertIsNone(compare_runs(earlier, inspect_run(revised)).feature_delta)

    def test_comparison_rejects_same_run_and_different_crs(self):
        baseline, _, _ = run_file(self.root)
        earlier = inspect_run(baseline)
        with self.assertRaisesRegex(ArtifactError, "different runs"):
            compare_runs(earlier, earlier)
        other = self.root / "other"
        other.mkdir()
        revised, _, _ = run_file(other, run_id="different", epsg=32651)
        with self.assertRaisesRegex(ArtifactError, "same working CRS"):
            compare_runs(earlier, inspect_run(revised))

    def test_geopackage_with_wal_sidecar_is_refused(self):
        path, gpkg, _ = run_file(self.root)
        preview = inspect_run(path)
        gpkg.with_suffix(".gpkg-wal").write_bytes(b"untracked SQLite WAL")
        with self.assertRaisesRegex(ArtifactError, "sidecar"):
            verify_candidate(preview)


@unittest.skipIf(QgsApplication is None, "requires the isolated QGIS Python runtime")
class QgisDockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = isolated_qgis_application()

    def test_dock_lifecycle_read_only_preview_and_explicit_map_load(self):
        from qgis.core import QgsVectorFileWriter, QgsVectorLayer
        from apps.qgis_plugin import classFactory

        class Iface:
            def __init__(self):
                self.window = QMainWindow()

            def mainWindow(self):
                return self.window

            def addDockWidget(self, area, widget):
                self.window.addDockWidget(area, widget)

            def removeDockWidget(self, widget):
                self.window.removeDockWidget(widget)

        project = QgsProject.instance()
        project.setTitle("Isolated fixture")
        plugin = classFactory(Iface())
        plugin.initGui()
        self.addCleanup(plugin.unload)
        dock = plugin.dock
        self.assertIn("Isolated fixture", dock.project_label.text())
        self.assertFalse(dock.load_button.isEnabled())
        with TemporaryDirectory(prefix="gp-dock-artifact-") as tmp:
            directory = Path(tmp).resolve()
            memory = QgsVectorLayer("Polygon?crs=EPSG:32650", "fixture", "memory")
            options = QgsVectorFileWriter.SaveVectorOptions()
            options.driverName = "GPKG"
            gpkg = directory / "validate_candidates.gpkg"
            result = QgsVectorFileWriter.writeAsVectorFormatV3(memory, str(gpkg), project.transformContext(), options)
            self.assertEqual(result[0], QgsVectorFileWriter.NoError, result)
            run, _, _ = run_file(directory, gpkg=gpkg)
            before = gpkg.read_bytes()
            dock.open_manifest(run)
            self.assertIn("fixture-run", dock.run_label.text())
            self.assertTrue(dock.load_button.isEnabled())
            self.assertEqual(project.count(), 0)
            with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
                dock.load_button.click()
            self.assertEqual(project.count(), 0)
            with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
                dock.load_button.click()
            for _ in range(200):
                if project.count():
                    break
                QTest.qWait(20)
            self.assertEqual(project.count(), 1, dock.message_label.text())
            self.assertTrue(next(iter(project.mapLayers().values())).readOnly())
            self.assertEqual(gpkg.read_bytes(), before)
            project.clear()
        plugin.unload()
        self.assertIsNone(plugin.dock)


    def test_compare_and_load_is_atomic_and_requires_explicit_confirmation(self):
        from qgis.core import QgsFeature, QgsGeometry, QgsVectorFileWriter, QgsVectorLayer
        from apps.qgis_plugin.dock_widget import GeoPilotDock

        project = QgsProject.instance()
        project.clear()
        self.addCleanup(project.clear)
        dock = GeoPilotDock()
        self.addCleanup(dock.dispose)
        with TemporaryDirectory(prefix="gp-compare-test-") as tmp:
            paths = []
            for index, (name, wkts) in enumerate((
                ("base", ["POLYGON ((0 0,4 0,4 4,0 4,0 0))", "POLYGON ((5 0,7 0,7 2,5 2,5 0))"]),
                ("revised", ["POLYGON ((0 0,4 0,4 3,0 3,0 0))"]),
            )):
                directory = Path(tmp).resolve() / name
                directory.mkdir()
                memory = QgsVectorLayer("Polygon?crs=EPSG:32650", name, "memory")
                for wkt in wkts:
                    feature = QgsFeature()
                    feature.setGeometry(QgsGeometry.fromWkt(wkt))
                    self.assertTrue(memory.dataProvider().addFeatures([feature])[0])
                options = QgsVectorFileWriter.SaveVectorOptions()
                options.driverName = "GPKG"
                gpkg = directory / "validate_candidates.gpkg"
                result = QgsVectorFileWriter.writeAsVectorFormatV3(
                    memory, str(gpkg), project.transformContext(), options,
                )
                self.assertEqual(result[0], QgsVectorFileWriter.NoError, result)
                paths.append(run_file(
                    directory, gpkg=gpkg, area=(20, 12)[index], count=len(wkts), run_id=name,
                ))
            dock.open_manifest(paths[0][0])
            dock.open_manifest(paths[1][0], comparison=True)
            self.assertIn("−8.00 m²", dock.comparison_label.text())
            self.assertIn("−1 feature", dock.comparison_label.text())
            self.assertTrue(dock.load_both_button.isEnabled())
            with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
                dock.load_both_button.click()
            self.assertEqual(project.count(), 0)

            modified = paths[1][1]
            correct_bytes = modified.read_bytes()
            try:
                modified.write_bytes(b"tampered second artifact")
                with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
                    dock.load_both_button.click()
                for _ in range(200):
                    if dock.task is None:
                        break
                    QTest.qWait(20)
                self.assertIn("integrity", dock.message_label.text())
                self.assertEqual(project.count(), 0)
            finally:
                modified.write_bytes(correct_bytes)
            with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
                dock.load_both_button.click()
            for _ in range(200):
                if dock.task is None:
                    break
                QTest.qWait(20)
            self.assertEqual(project.count(), 2, dock.message_label.text())
            layers = sorted(project.mapLayers().values(), key=lambda layer: layer.name())
            self.assertTrue(layers[0].name().startswith("GeoPilot A"))
            self.assertTrue(layers[1].name().startswith("GeoPilot B"))
            self.assertNotEqual(layers[0].renderer().symbol().color(), layers[1].renderer().symbol().color())
            self.assertEqual([layer.featureCount() for layer in layers], [2, 1])
            self.assertTrue(all(layer.readOnly() for layer in layers))
            self.assertEqual(modified.read_bytes(), correct_bytes)
            project.clear()

