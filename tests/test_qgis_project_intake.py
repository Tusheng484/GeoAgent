"""Saved projects → explicit role bindings → existing suitability planner."""

from hashlib import sha256
import json
from pathlib import Path
from unittest.mock import patch
from tempfile import TemporaryDirectory
import unittest

try:
    from osgeo import gdal, ogr, osr
    from qgis.PyQt.QtTest import QTest
    from qgis.PyQt.QtWidgets import QFileDialog
    from qgis.core import QgsCoordinateReferenceSystem, QgsProject, QgsRasterLayer, QgsVectorLayer
except ImportError:
    QgsProject = None

if QgsProject is not None:
    from apps.qgis_plugin.project_intake import IntakeError, inspect_project, preview_binding, write_context
    from tests.qgis_test_profile import isolated_qgis_application


@unittest.skipIf(QgsProject is None, "requires isolated QGIS Python and GDAL")
class ProjectIntakeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = isolated_qgis_application()
        for module in (gdal, ogr, osr):
            module.UseExceptions()

    def setUp(self):
        self.folder = TemporaryDirectory(prefix="gp-project-")
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name).resolve()

    def _project(self, subdir, *, epsg=32650, grouped=False):
        base = self.root / subdir
        base.mkdir()
        project = QgsProject()
        self.addCleanup(project.clear)
        project.setCrs(QgsCoordinateReferenceSystem(f"EPSG:{epsg}"))
        project.setFileName(str(base / "study.qgz"))
        polygons = base / "polygons" if grouped else base
        networks = base / "network" if grouped else base
        rasters = base / "raster" if grouped else base
        for folder in {polygons, networks, rasters}:
            folder.mkdir(exist_ok=True)
        vector = {
            "study_area": (polygons / "outer.geojson", "Hidden zone name", "Polygon",
                           [[[500000, 3400000], [501000, 3400000], [501000, 3401000],
                             [500000, 3401000], [500000, 3400000]]], {}),
            "built_up": (polygons / "urban.geojson", "Unlabelled polygon", "Polygon",
                         [[[500100, 3400100], [500200, 3400100], [500200, 3400200],
                           [500100, 3400200], [500100, 3400100]]], {}),
            "roads": (networks / "routes.geojson", "Layer 17", "LineString",
                      [[500500, 3399900], [500500, 3401100]], {"class_code": "primary"}),
            "rivers": (networks / "drain.geojson", "Layer 9", "LineString",
                       [[500700, 3399900], [500700, 3401100]], {}),
        }
        ids = {}
        insertion = list(reversed(list(vector))) if grouped else list(vector)
        tree = project.layerTreeRoot().addGroup("Cluster") if grouped else None
        for role in insertion:
            path, name, geometry_type, coordinates, properties = vector[role]
            path.write_text(json.dumps({
                "type": "FeatureCollection",
                "crs": {"type": "name", "properties": {"name": f"EPSG:{epsg}"}},
                "features": [{"type": "Feature", "properties": properties,
                              "geometry": {"type": geometry_type, "coordinates": coordinates}}],
            }), encoding="utf-8")
            layer = QgsVectorLayer(str(path), name, "ogr")
            self.assertTrue(layer.isValid())
            project.addMapLayer(layer, tree is None)
            if tree is not None:
                tree.addLayer(layer)
            ids[role] = layer.id()

        dem_path = rasters / "elevation.tif"
        grid = gdal.GetDriverByName("GTiff").Create(str(dem_path), 12, 12, 1, gdal.GDT_Float32)
        grid.SetGeoTransform((499900, 100, 0, 3401100, 0, -100))
        crs = osr.SpatialReference()
        crs.ImportFromEPSG(epsg)
        grid.SetProjection(crs.ExportToWkt())
        band = grid.GetRasterBand(1)
        band.SetNoDataValue(-9999)
        band.Fill(80)
        band = grid = None
        dem = QgsRasterLayer(str(dem_path), "Height image", "gdal")
        self.assertTrue(dem.isValid())
        project.addMapLayer(dem)
        ids["dem"] = dem.id()
        self.assertTrue(project.write())
        self.assertFalse(project.isDirty())
        return project, ids, base

    def test_two_different_saved_projects_export_reusable_typed_contexts(self):
        from geopilot.agent.planner import SuitabilityIntent, load_project_context, plan_suitability

        for name, epsg, grouped in (("flat", 32650, False), ("nested", 32651, True)):
            with self.subTest(project=name):
                project, ids, base = self._project(name, epsg=epsg, grouped=grouped)
                known = inspect_project(project)
                self.assertEqual(known.working_crs, f"EPSG:{epsg}")
                road = next(row for row in known.layers if row.layer_id == ids["roads"])
                dem = next(row for row in known.layers if row.layer_id == ids["dem"])
                self.assertEqual((road.provider, road.geometry, road.fields), ("ogr", "line", ("class_code",)))
                self.assertEqual((dem.provider, dem.band_count, dem.nodata), ("gdal", 1, -9999))
                preview = preview_binding(known, ids, dem_metres=True)
                out = base / "context.json"
                paths = [row.path for row in known.layers if row.path]
                before = [sha256(path.read_bytes()).hexdigest() for path in paths]
                before_project = (base / "study.qgz").read_bytes()
                self.assertFalse(out.exists())
                write_context(project, preview, out, confirmed=True)
                context = load_project_context(out)
                self.assertEqual({d.role for d in context.datasets}, set(ids))
                self.assertEqual(context.working_crs, f"EPSG:{epsg}")
                plan = plan_suitability(SuitabilityIntent(15, 500, "class_code", ("primary",)), context)
                self.assertEqual(plan.working_crs, f"EPSG:{epsg}")
                self.assertEqual([sha256(p.read_bytes()).hexdigest() for p in paths], before)
                self.assertEqual((base / "study.qgz").read_bytes(), before_project)

    def test_explicit_roles_units_destination_and_confirmation_are_required(self):
        project, ids, base = self._project("guard")
        known = inspect_project(project)
        with self.assertRaisesRegex(IntakeError, "metres"):
            preview_binding(known, ids, dem_metres=False)
        with self.assertRaisesRegex(IntakeError, "study_area"):
            preview_binding(known, {k: v for k, v in ids.items() if k != "study_area"}, dem_metres=True)
        with self.assertRaisesRegex(IntakeError, "distinct"):
            preview_binding(known, {**ids, "built_up": ids["study_area"]}, dem_metres=True)
        out = base / "context.json"
        draft = preview_binding(known, ids, dem_metres=True)
        with self.assertRaisesRegex(IntakeError, "Confirm"):
            write_context(project, draft, out, confirmed=False)
        wrong = base / "separate"
        wrong.mkdir()
        with self.assertRaisesRegex(IntakeError, "contains all"):
            write_context(project, draft, wrong / "context.json", confirmed=True)
        out.write_text("existing", encoding="utf-8")
        with self.assertRaisesRegex(IntakeError, "already exists"):
            write_context(project, draft, out, confirmed=True)
        self.assertEqual(out.read_text(encoding="utf-8"), "existing")

    def test_unsaved_dirty_in_memory_and_mixed_geopackage_fail_closed(self):
        with self.assertRaisesRegex(IntakeError, "Save"):
            inspect_project(QgsProject())
        project, ids, base = self._project("blocked")
        memory = QgsVectorLayer("LineString?crs=epsg:32650", "scratch", "memory")
        project.addMapLayer(memory)
        with self.assertRaisesRegex(IntakeError, "Save"):
            inspect_project(project)
        mixed = base / "mixed.gpkg"
        gpkg = ogr.GetDriverByName("GPKG").CreateDataSource(str(mixed))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(32650)
        gpkg.CreateLayer("a", srs, ogr.wkbLineString)
        gpkg.CreateLayer("b", srs, ogr.wkbLineString)
        gpkg = None
        layer = QgsVectorLayer(str(mixed) + "|layername=a", "Mixed container", "ogr")
        self.assertTrue(layer.isValid())
        project.addMapLayer(layer)
        self.assertTrue(project.write())
        catalog = inspect_project(project)
        with self.assertRaisesRegex(IntakeError, "provider|memory", msg="scratch cannot be selected"):
            preview_binding(catalog, {**ids, "roads": memory.id()}, dem_metres=True)
        with self.assertRaisesRegex(IntakeError, "one .*layer|snapshot"):
            preview_binding(catalog, {**ids, "roads": layer.id()}, dem_metres=True)

    def test_modified_source_after_preview_requires_a_new_preview(self):
        project, ids, base = self._project("changed")
        preview = preview_binding(inspect_project(project), ids, dem_metres=True)
        original = base / "routes.geojson"
        original.write_bytes(original.read_bytes() + b"\n")
        out = base / "context.json"
        with self.assertRaisesRegex(IntakeError, "changed"):
            write_context(project, preview, out, confirmed=True)
        self.assertFalse(out.exists())


    def test_native_dialog_requires_review_and_explicit_save(self):
        from apps.qgis_plugin.intake_dialog import IntakeDialog

        project, ids, base = self._project("dialog")
        dialog = IntakeDialog(project)
        self.addCleanup(dialog.deleteLater)
        self.assertFalse(dialog.save_button.isEnabled())
        for role, layer_id in ids.items():
            combo = dialog.roles[role]
            self.assertIsNone(combo.currentData())
            index = combo.findData(layer_id)
            self.assertGreaterEqual(index, 0, role)
            combo.setCurrentIndex(index)
        dialog.dem_metres.setChecked(True)
        dialog.review_button.click()
        for _ in range(250):
            if dialog.task is None:
                break
            QTest.qWait(20)
        self.assertIsNotNone(dialog.preview, dialog.status.text())
        self.assertIn("class_code", dialog.details.toPlainText())
        out = base / "bound.json"
        self.assertFalse(out.exists())
        self.assertFalse(dialog.save_button.isEnabled())
        dialog.confirm.setChecked(True)
        self.assertTrue(dialog.save_button.isEnabled())
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(out), "JSON (*.json)")):
            dialog.save_button.click()
        self.assertEqual(dialog.result_path, out)
        self.assertTrue(out.is_file())


    def test_single_layer_geopackage_and_stored_crs_override(self):
        from geopilot.agent.planner import SuitabilityIntent, load_project_context, plan_suitability

        project, ids, base = self._project("single")
        path = base / "roads.gpkg"
        data = ogr.GetDriverByName("GPKG").CreateDataSource(str(path))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(32650)
        table = data.CreateLayer("road_snapshot", srs, ogr.wkbLineString)
        table.CreateField(ogr.FieldDefn("class_code", ogr.OFTString))
        feature = ogr.Feature(table.GetLayerDefn())
        feature.SetField("class_code", "primary")
        feature.SetGeometry(ogr.CreateGeometryFromWkt("LINESTRING (500500 3400000,500500 3401000)"))
        table.CreateFeature(feature)
        feature = table = data = None

        options = QgsVectorLayer.LayerOptions(False)
        options.forceReadOnly = True
        network = QgsVectorLayer(str(path) + "|layername=road_snapshot", "Road snapshot", "ogr", options)
        self.assertTrue(network.isValid())
        project.removeMapLayer(ids["roads"])
        project.addMapLayer(network)
        ids["roads"] = network.id()
        self.assertTrue(project.write())
        preview = preview_binding(inspect_project(project), ids, dem_metres=True)
        context_path = write_context(project, preview, base / "gpkg-context.json", confirmed=True)
        context = load_project_context(context_path)
        actual_road = next(item for item in context.datasets if item.role == "roads")
        self.assertEqual(actual_road.fields, ("class_code",))
        self.assertEqual(actual_road.path, path)
        plan_suitability(SuitabilityIntent(15, 500, "class_code", ("primary",)), context)

        network.setCrs(QgsCoordinateReferenceSystem("EPSG:32651"))
        self.assertTrue(project.write())
        with self.assertRaisesRegex(IntakeError, "Stored CRS conflicts"):
            preview_binding(inspect_project(project), ids, dem_metres=True)

