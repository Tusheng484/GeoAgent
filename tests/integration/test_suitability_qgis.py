"""Real QGIS suitability acceptance test; configured via GEOPILOT_QGIS_ROOT."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from examples.suitability.generate import EPSG, generate, rect, vector
from geopilot.agent.planner import decode_suitability_intent, load_project_context, plan_suitability
from geopilot.domain.workflow import Node
from geopilot.execution.scheduler import run_workflow
from geopilot.tools.processing import ProcessingBackend
from geopilot.validation.result import AreaTolerance, make_suitability_validator


@unittest.skipUnless(os.environ.get("GEOPILOT_QGIS_ROOT"), "Set GEOPILOT_QGIS_ROOT to run actual QGIS acceptance")
class SuitabilityQgisIntegration(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="geopilot-m1-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.qgis_root = Path(os.environ["GEOPILOT_QGIS_ROOT"])
        self.backend = ProcessingBackend(self.qgis_root)
        self.context_file = generate(self.root / "fixture", self.backend)

    def test_v1_geometry_area_and_immutable_sources(self):
        source_dir = self.context_file.parent
        context = load_project_context(self.context_file)
        intent = decode_suitability_intent((source_dir / "intent.json").read_text(encoding="utf-8"))
        plan = plan_suitability(intent, context)
        source_before = {source.path: source.path.read_bytes() for source in plan.datasets}
        validator = make_suitability_validator(working_epsg=EPSG, qgis_root=self.qgis_root,
                                              tolerance=AreaTolerance(0.01, "integer synthetic fixture"))
        result = run_workflow(plan, self.root / "workspace", backend=self.backend, validator=validator)
        self.assertEqual(result.status, "succeeded", result.error)
        self.assertEqual(len(result.nodes), 9)
        self.assertEqual({source: source.read_bytes() for source in source_before}, source_before)
        validation = next(node for node in result.nodes if node.node_id == "validate_candidates")
        self.assertTrue(validation.validation_report.path.is_file())
        output = result.outputs["validate_candidates"].path
        data = json.loads(result.outputs["area_summary"].path.read_text(encoding="utf-8"))
        # Main road X=500600 (500 m projection). The flat DEM ends at X=500800;
        # subtract the NoData cell (100×100) and construction footprint (100×200).
        self.assertAlmostEqual(data["area_m2"], 670000.0, delta=0.01)
        reference_extent = self.root / "expected_extent.geojson"
        reference_exclusions = self.root / "expected_holes.geojson"
        reference = self.root / "expected.gpkg"
        vector(reference_extent, (rect(500100, 3400000, 500800, 3401000), {}))
        vector(reference_exclusions, (rect(500200, 3400600, 500300, 3400800), {}),
               (rect(500300, 3400400, 500400, 3400500), {}))
        self.backend._processing("native:difference", reference, INPUT=str(reference_extent),
                                 OVERLAY=str(reference_exclusions))
        for label, first, second in (("too_much", output, reference), ("too_little", reference, output)):
            diff = self.root / f"{label}.gpkg"
            self.backend._processing("native:difference", diff, INPUT=str(first), OVERLAY=str(second))
            self.assertLessEqual(sum(f["area_m2"] for f in self.backend.measure(diff)), 0.01, label)

    def test_strict_15_degree_threshold_excludes_equality_and_nodata(self):
        result = self.root / "threshold.gpkg"
        self.backend.execute(
            Node("threshold", "slope_mask_to_polygons", (), (("max_degrees_exclusive", 15),)),
            {"input": self.context_file.parent / "threshold_probes.tif", "source_dem": self.context_file.parent / "threshold_probes.tif"}, result)
        # Input cells are 0, 14.999, 15, 15.001, NoData and 89 (two accepted 10,000 m² cells).
        self.assertAlmostEqual(sum(item["area_m2"] for item in self.backend.measure(result)), 20000, delta=0.01)


if __name__ == "__main__":
    unittest.main()

