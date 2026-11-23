"""Analytic rectangle fixtures for the deterministic, GDAL-backed result guard."""

from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

try:
    from osgeo import ogr, osr
except ImportError:
    ogr = osr = None

from geopilot.validation.result import (
    AreaTolerance,
    SpatialValidationError,
    SuitabilityLayers,
    VectorLayer,
    make_suitability_validator,
    validate_suitability,
)


def rectangle(x1, y1, x2, y2):
    return (
        f"POLYGON (({x1} {y1},{x2} {y1},{x2} {y2},{x1} {y2},{x1} {y1}))"
    )


class ToleranceTests(unittest.TestCase):
    def test_rejects_nonfinite_negative_and_unexplained_area_tolerance(self):
        for invalid in (-1, float("nan"), float("inf"), True):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                AreaTolerance(invalid, "synthetic")
        with self.assertRaises(ValueError):
            AreaTolerance(0.01, " ")

    @unittest.skipUnless(os.environ.get("GEOPILOT_TEST_QGIS_ROOT"), "set QGIS root for subprocess")
    def test_qgis_callback_works_without_gdal_in_calling_python(self):
        with tempfile.TemporaryDirectory(prefix="gp-qa-") as tmp:
            source = Path(tmp) / "bounds.geojson"
            output = Path(tmp) / "output.gpkg"
            polygon = {
                "type": "FeatureCollection",
                "crs": {"type": "name", "properties": {"name": "EPSG:32650"}},
                "features": [{
                    "type": "Feature", "properties": {},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[[1, 1], [5, 1], [5, 5], [1, 5], [1, 1]]],
                    },
                }],
            }
            source.write_text(json.dumps(polygon), encoding="utf-8")
            exclusion = Path(tmp) / "exclusion.geojson"
            polygon["features"][0]["geometry"]["coordinates"] = [
                [[5, 1], [9, 1], [9, 5], [5, 5], [5, 1]],
            ]
            exclusion.write_text(json.dumps(polygon), encoding="utf-8")
            validator = make_suitability_validator(
                working_epsg=32650, tolerance=AreaTolerance(0.01, "synthetic metric fixture"),
                qgis_root=Path(os.environ["GEOPILOT_TEST_QGIS_ROOT"]),
            )
            validator(
                SimpleNamespace(operation="validate_suitability"),
                {
                    "candidate": source, "roads": source, "study_area": source,
                    "slope_mask": source, "built_up": exclusion,
                }, output,
            )
            report = json.loads(output.with_suffix(".validation.json").read_text(encoding="utf-8"))
            self.assertTrue(report["passed"])
            self.assertEqual(report["candidate_area_m2"], 16)


@unittest.skipIf(ogr is None, "GDAL bindings required; use the QGIS Python runtime")
class SpatialResultTests(unittest.TestCase):
    def setUp(self):
        ogr.UseExceptions()
        osr.UseExceptions()
        self.tmp = tempfile.TemporaryDirectory(prefix="gp-spatial-")
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.tolerance = AreaTolerance(0.01, "synthetic metric grid")
        self.layers = SuitabilityLayers(
            candidate=self.vector("candidate", rectangle(1, 1, 5, 5)),
            aoi=self.vector("aoi", rectangle(0, 0, 10, 10)),
            road_buffer=self.vector("roads", rectangle(0, 0, 7, 10)),
            built_land=self.vector("built", rectangle(5, 0, 6, 4)),
            slope_mask=self.vector("slope", rectangle(0, 0, 10, 8)),
            river_buffer=self.vector("river", rectangle(0, 5, 10, 6)),
            parent_candidate=self.vector("parent", rectangle(0, 0, 8, 8)),
        )

    def vector(self, name, *wkts, srid=32650, type=None):
        path = self.path / f"{name}.gpkg"
        data = ogr.GetDriverByName("GPKG").CreateDataSource(str(path))
        srs = None
        if srid is not None:
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(srid)
        layer = data.CreateLayer(name, srs, ogr.wkbPolygon if type is None else type)
        for wkt in wkts:
            feature = ogr.Feature(layer.GetLayerDefn())
            if wkt is not None:
                feature.SetGeometry(ogr.CreateGeometryFromWkt(wkt))
            layer.CreateFeature(feature)
        data = None
        return path

    def validate(self, *, working_epsg=32650, **changes):
        return validate_suitability(
            replace(self.layers, **changes), working_epsg=working_epsg,
            tolerance=self.tolerance,
        )

    def test_boundary_contact_is_legal_and_source_bytes_unchanged(self):
        sources = [self.layers.candidate, self.layers.built_land]
        before = [source.read_bytes() for source in sources]
        report = self.validate()
        self.assertTrue(report.passed, report)
        self.assertFalse(report.empty_result)
        self.assertEqual(report.candidate_area_m2, 16)
        self.assertEqual(report.tolerance, self.tolerance)
        self.assertEqual(report.working_epsg, 32650)
        self.assertEqual([source.read_bytes() for source in sources], before)

    def test_positive_area_each_constraint_reports_its_own_violation(self):
        expected = {
            "aoi": ("within_aoi", 4, rectangle(2, 0, 10, 10)),
            "road_buffer": ("within_road_buffer", 4, rectangle(0, 0, 4, 10)),
            "built_land": ("outside_built_land", 4, rectangle(4, 0, 6, 10)),
            "slope_mask": ("within_slope_mask", 4, rectangle(0, 2, 10, 10)),
            "river_buffer": ("outside_river_buffer", 4, rectangle(0, 4, 10, 6)),
            "parent_candidate": ("within_parent_candidate", 4, rectangle(0, 0, 10, 4)),
        }
        for role, (code, area, wkt) in expected.items():
            with self.subTest(role=role):
                report = self.validate(**{role: self.vector("bad_" + role, wkt)})
                failures = [check for check in report.checks if not check.passed]
                self.assertFalse(report.passed)
                self.assertEqual([(check.code, check.area_m2) for check in failures], [(code, area)])

    def test_empty_result_is_legal_but_still_requires_valid_masks(self):
        candidate = self.vector("empty")
        report = self.validate(candidate=candidate)
        self.assertTrue(report.passed, report)
        self.assertTrue(report.empty_result)
        self.assertEqual(report.candidate_area_m2, 0)
        report = self.validate(candidate=candidate, built_land=self.path / "missing.gpkg")
        self.assertFalse(report.passed)

    def test_candidate_must_be_valid_nonempty_area_polygon(self):
        for label, wkt, geom_type in (
            ("bow_tie", "POLYGON ((1 1,5 5,1 5,5 1,1 1))", ogr.wkbPolygon),
            ("null", None, ogr.wkbPolygon),
            ("line", "LINESTRING (1 1,5 5)", ogr.wkbLineString),
        ):
            with self.subTest(label=label):
                report = self.validate(candidate=self.vector(label, wkt, type=geom_type))
                self.assertFalse(report.passed)
                self.assertIsNone(report.candidate_area_m2)
                self.assertTrue(any(c.code == "layer_candidate" and not c.passed for c in report.checks))

    def test_rejects_missing_mismatched_or_nonmetre_crs(self):
        for label, srid in (("missing_srs", None), ("wrong_utm", 32651), ("geographic", 4326)):
            with self.subTest(srid=srid):
                report = self.validate(candidate=self.vector(label, rectangle(1, 1, 5, 5), srid=srid))
                self.assertFalse(report.passed)
                self.assertTrue(any(c.code == "layer_candidate" and not c.passed for c in report.checks))
        for srid in (4326, 2263, 99999999):
            with self.subTest(working_epsg=srid):
                self.assertFalse(self.validate(working_epsg=srid).passed)

    def test_tolerance_is_absolute_and_applies_to_total_area_per_check(self):
        tiny_overlap = rectangle(4.999, 1, 5, 5)
        report = self.validate(built_land=self.vector("one_sliver", tiny_overlap))
        self.assertTrue(report.passed, report)
        disjoint = [
            rectangle(4.997, 1, 5, 3),  # 0.006 square metres
            rectangle(4.997, 3, 5, 5),
        ]
        report = self.validate(built_land=self.vector("combined_slivers", *disjoint))
        failures = [check for check in report.checks if not check.passed]
        self.assertEqual(len(failures), 1)
        self.assertAlmostEqual(failures[0].area_m2, 0.012)

    def test_overlapping_candidate_polygons_use_unique_footprint_area(self):
        candidate = self.vector("overlapping", rectangle(1, 1, 4, 5), rectangle(3, 1, 5, 5))
        report = self.validate(candidate=candidate)
        self.assertTrue(report.passed, report)
        self.assertEqual(report.candidate_area_m2, 16)

    def test_named_layer_must_exist(self):
        report = self.validate(candidate=VectorLayer(self.layers.candidate, "missing"))
        self.assertFalse(report.passed)
        report = self.validate(candidate=VectorLayer(self.layers.candidate, "candidate"))
        self.assertTrue(report.passed, report)

    def test_scheduler_callback_writes_report_and_rejects_spatial_failure(self):
        node = SimpleNamespace(operation="validate_suitability")
        output = self.path / "verified.gpkg"
        sources = {
            "candidate": self.layers.candidate,
            "study_area": self.layers.aoi,
            "roads": self.layers.road_buffer,
            "slope_mask": self.layers.slope_mask,
            "built_up": self.layers.built_land,
            "river_exclusion": self.layers.river_buffer,
            "base": self.layers.parent_candidate,
        }
        qgis = os.environ.get("GEOPILOT_TEST_QGIS_ROOT")
        validator = make_suitability_validator(
            working_epsg=32650, tolerance=self.tolerance, qgis_root=Path(qgis) if qgis else None,
        )
        validator(node, sources, output)
        report_path = output.with_suffix(".validation.json")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertTrue(report["passed"])
        self.assertEqual(report["candidate_area_m2"], 16)
        sources["river_exclusion"] = self.vector("river_leak", rectangle(0, 3, 10, 4))
        with self.assertRaises(SpatialValidationError):
            validator(node, sources, output)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertFalse(report["passed"])
        self.assertFalse(output.exists())
        del sources["slope_mask"]
        with self.assertRaises(SpatialValidationError):
            validator(node, sources, output)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertTrue(any(check["code"] == "missing_slope_mask" for check in report["checks"]))

