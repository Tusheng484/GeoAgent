from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest

from geopilot.agent.planner import ProjectContext
from geopilot.agent.remote_sensing_plan import decode_ndvi_change_intent, plan_ndvi_change
from geopilot.domain.workflow import Dataset, InputRef
from geopilot.validation.preflight import validate_workflow


class RemoteSensingPlanTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.a, self.b = self.root / "a.tif", self.root / "b.tif"
        self.a.touch()
        self.b.touch()
        self.crs = "EPSG:32650"
        self.context = ProjectContext((
            Dataset("before", "raster", "1", self.a, self.crs, "scene_a"),
            Dataset("after", "raster", "1", self.b, self.crs, "scene_b"),
        ), self.crs, self.root)
        self.text = {
            "task": "ndvi_change",
            "scene_a": {"dataset_id": "before", "red_band": 1, "nir_band": 2},
            "scene_b": {"dataset_id": "after", "red_band": 1, "nir_band": 2},
            "threshold": 0.1,
        }

    def test_exact_bindings_build_one_artifact_per_node_and_b_minus_a(self):
        plan = plan_ndvi_change(decode_ndvi_change_intent(json.dumps(self.text)), self.context)
        self.assertEqual(plan.outputs, ("ndvi_a", "ndvi_b", "ndvi_delta", "ndvi_classes", "ndvi_statistics"))
        difference = next(node for node in plan.nodes if node.id == "ndvi_delta")
        self.assertEqual(dict(difference.inputs), {"a": InputRef("node", "ndvi_a"), "b": InputRef("node", "ndvi_b")})
        self.assertIn("ndvi_statistics", [node.id for node in validate_workflow(plan)])

    def test_parser_rejects_duplicate_bands_paths_unknown_operations_and_invalid_thresholds(self):
        for edited in (
            {"scene_a": {"dataset_id": "before", "red_band": 1, "nir_band": 1}},
            {"scene_a": {"dataset_id": "before", "red_band": True, "nir_band": 2}},
            {"scene_a": {"dataset_id": "before", "red_band": 1, "nir_band": 2, "path": "bad.tif"}},
            {"tool": "gdal:warp"}, {"threshold": float("nan")}, {"threshold": 0},
        ):
            with self.subTest(edited=edited), self.assertRaises(ValueError):
                decode_ndvi_change_intent(json.dumps(self.text | edited))

    def test_wrong_dataset_role_crs_and_reversed_lineage_fail_closed(self):
        intent = decode_ndvi_change_intent(json.dumps(self.text))
        for dataset in (replace(self.context.datasets[1], role="dem"), replace(self.context.datasets[1], crs="EPSG:32651")):
            with self.subTest(dataset=dataset), self.assertRaises(ValueError):
                plan_ndvi_change(intent, replace(self.context, datasets=(self.context.datasets[0], dataset)))
        plan = plan_ndvi_change(intent, self.context)
        reversed_nodes = tuple(
            replace(node, inputs=(("a", InputRef("node", "ndvi_b")), ("b", InputRef("node", "ndvi_a"))))
            if node.id == "ndvi_delta" else node for node in plan.nodes
        )
        with self.assertRaisesRegex(ValueError, "A then B"):
            validate_workflow(replace(plan, nodes=reversed_nodes))
