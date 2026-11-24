"""Browser project intake: explicit roles and immutable read-only input review."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
from zipfile import ZipFile

from geopilot.agent.planner import load_project_context
from geopilot.agent.project_source import SourceError, inspect_source, prepare_source


class ProjectSourceTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory(prefix="gp-browser-project-")
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / "vectors").mkdir()
        self.project = self.root / "project.qgz"
        self.rows = {
            "aoi": ("study_area", "vector", "Polygon", "ogr", "./vectors/aoi.geojson"),
            "roads-id": ("道路网", "vector", "Line", "ogr", "./vectors/roads.geojson"),
            "urban-id": ("现状建成区", "vector", "Polygon", "ogr", "./vectors/urban.geojson"),
            "dem-id": ("DEM", "raster", "", "gdal", "./dem.tif"),
            "river-line": ("河流中心线", "vector", "Line", "ogr", "./vectors/river_line.geojson"),
            "river-surface": ("河流面", "vector", "Polygon", "ogr", "./vectors/river_surface.geojson"),
            "remote": ("Remote", "vector", "Line", "ogr", "https://example.test/rivers.geojson"),
        }
        for _, _, _, _, source in self.rows.values():
            if source.startswith("./"):
                (self.root / source).write_bytes(source.encode("utf-8"))
        self.write_project()

        backend = patch("geopilot.agent.project_source.ProcessingBackend")
        self.backend = backend.start().return_value
        self.addCleanup(backend.stop)
        self.backend._json.side_effect = lambda reply, _: reply
        self.backend._epsg.return_value = "EPSG:32650"
        self.backend._app.side_effect = self.report

    def report(self, app, args, *, directory):
        from types import SimpleNamespace

        path = Path(args[-1])
        self.assertTrue(path.is_relative_to(self.root))
        self.assertIn("-if", args)
        if app == "gdalinfo":
            self.assertEqual(args[2], "GTiff")
            report = {
                "bands": [{"noDataValue": -9999.0}],
                "geoTransform": [500000, 10, 0, 3400000, 0, -10],
                "coordinateSystem": {"projjson": {}},
            }
        else:
            self.assertEqual((app, args[0]), ("ogrinfo", "-ro"))
            layer = next(row for row in self.rows.values() if Path(row[-1]).name == path.name)
            fields = [{"name": "road_class"}] if path.stem == "roads" else []
            report = {"layers": [{"name": path.stem, "geometryFields": [
                {"type": "LineString" if layer[2] == "Line" else "Polygon", "coordinateSystem": {"projjson": {}}},
            ], "fields": fields}]}
        return SimpleNamespace(stdout=report)

    def write_project(self):
        root = ET.Element("qgis")
        ET.SubElement(ET.SubElement(ET.SubElement(root, "projectCrs"), "spatialrefsys"), "authid").text = "EPSG:32650"
        layers = ET.SubElement(root, "projectlayers")
        for layer_id, (label, kind, geometry, provider, source) in self.rows.items():
            layer = ET.SubElement(layers, "maplayer", type=kind, geometry=geometry)
            ET.SubElement(layer, "id").text = layer_id
            ET.SubElement(layer, "layername").text = label
            ET.SubElement(layer, "provider").text = provider
            ET.SubElement(layer, "datasource").text = source
            ET.SubElement(ET.SubElement(ET.SubElement(layer, "srs"), "spatialrefsys"), "authid").text = "EPSG:32650"
        with ZipFile(self.project, "w") as archive:
            archive.writestr("project.qgs", ET.tostring(root, encoding="utf-8"))

    def test_suggestions_leave_river_ambiguous_and_never_open_remote_sources(self):
        review = inspect_source(self.project)
        self.assertEqual(review["working_crs"], "EPSG:32650")
        self.assertEqual(review["suggestions"], {
            "study_area": "aoi", "roads": "roads-id", "built_up": "urban-id", "dem": "dem-id",
        })
        rows = {row["id"]: row for row in review["layers"]}
        self.assertEqual(rows["roads-id"]["fields"], ["road_class"])
        self.assertEqual(rows["river-surface"]["geometry"], "polygon")
        self.assertIsNotNone(rows["remote"]["problem"])
        self.assertEqual(self.backend._app.call_count, 6)

    def test_explicit_confirmed_review_creates_context_without_altering_inputs(self):
        review = inspect_source(self.project)
        sources = [path for path in self.root.rglob("*") if path.is_file()]
        original = {path: sha256(path.read_bytes()).digest() for path in sources}
        options = {"review_token": review["review_token"], "dem_metres": True, "confirmed": True}
        bindings = {**review["suggestions"], "rivers": "river-surface"}
        for override, regex in (({"dem_metres": False}, "metres"), ({"confirmed": False}, "confirm")):
            with self.subTest(override=override), self.assertRaisesRegex(SourceError, regex):
                prepare_source(self.project, bindings, **{**options, **override})
        with self.assertRaisesRegex(SourceError, "line"):
            prepare_source(self.project, {**bindings, "roads": "aoi"}, **options)
        first = prepare_source(self.project, bindings, **options)
        second = prepare_source(self.project, bindings, **options)
        self.assertEqual(first.parent, self.project.parent)
        self.assertNotEqual(first, second)
        with self.assertRaisesRegex(SourceError, "exists"):
            prepare_source(self.project, bindings, destination=first, **options)
        context = load_project_context(first)
        self.assertEqual(context.source_root, self.project.parent)
        river = next(dataset for dataset in context.datasets if dataset.role == "rivers")
        self.assertEqual((river.geometry, river.path.name), ("polygon", "river_surface.geojson"))
        self.assertEqual({path: sha256(path.read_bytes()).digest() for path in sources}, original)

    def test_source_or_sidecar_changes_invalidate_prior_review(self):
        review = inspect_source(self.project)
        (self.root / "dem.tif.aux.xml").write_text("<PAMDataset/>", encoding="utf-8")
        with self.assertRaisesRegex(SourceError, "changed"):
            prepare_source(self.project, review["suggestions"], dem_metres=True, confirmed=True,
                           review_token=review["review_token"])
        new = inspect_source(self.project)
        self.assertNotIn("dem", new["suggestions"])
        self.assertIn("sidecars", next(row["problem"] for row in new["layers"] if row["id"] == "dem-id"))

    def test_multiband_geotiff_is_described_but_cannot_be_bound_as_dem(self):
        def spectral_report(app, args, *, directory):
            response = self.report(app, args, directory=directory)
            if app == "gdalinfo":
                response.stdout.update(size=[50, 60], bands=[
                    {"band": 1, "description": "B04"}, {"band": 2, "description": "B08"},
                ])
            return response

        self.backend._app.side_effect = spectral_report
        review = inspect_source(self.project)
        row = next(row for row in review["layers"] if row["id"] == "dem-id")
        self.assertIsNone(row["problem"])
        self.assertEqual((row["geometry"], row["band_count"], row["size"]), ("raster", 2, (50, 60)))
        self.assertEqual(row["spectral_bands"], {"B04": 1, "B08": 2})
        self.assertNotIn("dem", review["suggestions"])
        with self.assertRaisesRegex(SourceError, "dem"):
            prepare_source(self.project, {**review["suggestions"], "dem": "dem-id"},
                           dem_metres=True, confirmed=True, review_token=review["review_token"])
