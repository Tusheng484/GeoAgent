import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from dataclasses import replace

from geopilot.domain.workflow import Dataset, InputRef, Node, Workflow


class SuitabilityTest(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        for path in ("study.geojson", "roads.geojson", "dem.tif", "development.geojson"):
            (self.root / path).write_bytes(b"test source")

    def context(self):
        from geopilot.agent.planner import ProjectContext
        return ProjectContext(
            (
                Dataset("study", "polygon", "1", self.root / "study.geojson", "EPSG:32650", role="study_area"),
                Dataset("roads", "line", "1", self.root / "roads.geojson", "EPSG:32650",
                        role="roads", fields=("road_class",)),
                Dataset("elevation", "raster", "1", self.root / "dem.tif", "EPSG:32650",
                        role="dem", vertical_unit="m", nodata=-9999),
                Dataset("development", "polygon", "1", self.root / "development.geojson", "EPSG:32650",
                        role="built_up"),
            ),
            working_crs="EPSG:32650",
            source_root=self.root,
        )

    def intent(self):
        from geopilot.agent.planner import decode_suitability_intent
        return decode_suitability_intent(json.dumps({
            "task": "suitability",
            "slope_max_degrees_exclusive": 15,
            "roads_within_m": 500,
            "road_class_field": "road_class",
            "primary_road_classes": ["primary"],
            "exclude_existing_development": True,
        }))

    def test_named_plan_is_deterministic_and_geometry_typed(self):
        from geopilot.agent.planner import plan_suitability
        from geopilot.validation.preflight import validate_workflow
        plan = plan_suitability(self.intent(), self.context())
        self.assertEqual(plan, plan_suitability(self.intent(), self.context()))
        names = [node.id for node in validate_workflow(plan)]
        self.assertEqual(len(names), 9)
        self.assertLess(names.index("major_roads"), names.index("road_buffer"))
        self.assertLess(names.index("slope"), names.index("gentle_slope"))
        self.assertEqual(plan.outputs, ("validate_candidates", "area_summary"))
        by_id = {node.id: dict(node.parameters) for node in plan.nodes}
        self.assertEqual(by_id["gentle_slope"]["max_degrees_exclusive"], 15)
        self.assertEqual(by_id["road_buffer"]["distance_m"], 500)

    def test_explicit_binding_and_ambiguous_or_missing_layers(self):
        from geopilot.agent.planner import PlanningError, plan_suitability
        context = self.context()
        with self.assertRaisesRegex(PlanningError, "built_up.*missing"):
            plan_suitability(self.intent(), replace(context, datasets=context.datasets[:-1]))
        roads = context.datasets[1]
        ambiguous = replace(context, datasets=context.datasets + (replace(roads, id="alt_roads"),))
        with self.assertRaisesRegex(PlanningError, "roads.*ambiguous.*alt_roads"):
            plan_suitability(self.intent(), ambiguous)
        plan = plan_suitability(replace(self.intent(), bindings=(("roads", "alt_roads"),)), ambiguous)
        self.assertIn("alt_roads", [dataset.id for dataset in plan.datasets])

    def test_structured_intent_rejects_unknown_boolean_numeric_and_duplicate_fields(self):
        from geopilot.agent.planner import PlanningError, decode_suitability_intent
        for payload in ("{\"task\":\"suitability\",\"task\":\"suitability\"}", "{\"unknown\":\"anything\"}"):
            with self.subTest(payload=payload), self.assertRaises(PlanningError):
                decode_suitability_intent(payload)
        base = {
            "task": "suitability", "roads_within_m": 500, "road_class_field": "road_class",
            "primary_road_classes": ["primary"], "exclude_existing_development": True,
            "slope_max_degrees_exclusive": 15,
        }
        for key, value in (("roads_within_m", True), ("roads_within_m", float("inf")), ("road_class_field", "x;eval"),
                           ("primary_road_classes", ["x' || dangerous"]), ("exclude_existing_development", False)):
            with self.subTest(key=key), self.assertRaises(PlanningError):
                decode_suitability_intent(json.dumps({**base, key: value}))

    def test_preflight_rejects_invalid_tool_ports_nonfinite_data_and_path(self):
        from geopilot.agent.planner import PlanningError, plan_suitability
        from geopilot.validation.preflight import PreflightError, validate_workflow
        context = self.context()
        plan = plan_suitability(self.intent(), context)
        node = plan.nodes[1]
        candidates = (
            (replace(node, operation="run_arbitrary"), "unknown operation"),
            (replace(node, inputs=(("wrong", InputRef("node", "major_roads")),)), "input ports"),
            (replace(node, inputs=(("input", InputRef("dataset", "elevation")),)), "geometry"),
            (replace(node, parameters=(("distance_m", float("nan")),)), "distance_m"),
            (replace(node, id="../unsafe"), "identifier"),
        )
        for bad, error in candidates:
            with self.subTest(error=error), self.assertRaisesRegex(PreflightError, error):
                validate_workflow(replace(plan, nodes=(plan.nodes[0], bad, *plan.nodes[2:])))
        outside = replace(context.datasets[1], path=self.root.parent / "roads.geojson")
        with self.assertRaisesRegex(PlanningError, "source root"):
            plan_suitability(self.intent(), replace(context, datasets=(context.datasets[0], outside, *context.datasets[2:])))

    def test_scheduler_records_failure_and_skips_unfinished_outputs(self):
        from geopilot.agent.planner import plan_suitability
        from geopilot.execution.scheduler import run_workflow

        class FailingBackend:
            def versions(self):
                return {"test": "1"}

            def inspect_dataset(self, dataset, expected_crs, directory):
                return None

            def execute(self, node, sources, output):
                if node.id == "slope":
                    raise RuntimeError("fixture failure")
                output.write_bytes(node.id.encode())
                return ("test:algorithm",)

        plan = plan_suitability(self.intent(), self.context())
        result = run_workflow(plan, self.root / "outputs", backend=FailingBackend())
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.outputs, {})
        records = {item.node_id: item for item in result.nodes}
        self.assertEqual(records["major_roads"].status, "succeeded")
        self.assertTrue(records["major_roads"].artifact.sha256)
        self.assertEqual(records["slope"].status, "failed")
        self.assertIn("fixture failure", records["slope"].error)
        self.assertEqual(records["area_summary"].status, "skipped")
        manifest = json.loads(result.manifest.read_text(encoding="utf-8"))
        self.assertEqual(manifest["status"], "failed")
        self.assertEqual(manifest["nodes"][0]["node_id"], "major_roads")
        self.assertEqual(len(manifest["source_fingerprints"]), 4)


    def test_scheduler_snapshots_inputs_and_rejects_a_changed_live_source(self):
        from geopilot.agent.planner import plan_suitability
        from geopilot.execution.scheduler import run_workflow

        live = self.root / "roads.geojson"

        class MutatingBackend:
            def versions(self):
                return {"test": "1"}

            def inspect_dataset(self, dataset, expected_crs, directory):
                return None

            def execute(self, node, sources, output):
                if node.id == "major_roads":
                    live.write_bytes(b"source updated during run")
                    if sources["input"] == live or sources["input"].read_bytes() != b"test source":
                        raise RuntimeError("run is reading the mutable source")
                output.write_bytes(node.id.encode())
                return ("test:algorithm",)

        plan = plan_suitability(self.intent(), self.context())
        result = run_workflow(plan, self.root / "outputs", backend=MutatingBackend())
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.outputs, {})
        self.assertEqual(result.error, "Source changed during execution: roads")
        snapshots = json.loads(result.manifest.read_text(encoding="utf-8"))["source_fingerprints"]
        self.assertEqual(Path(snapshots["roads"]["snapshot_path"]).read_bytes(), b"test source")



if __name__ == "__main__":
    unittest.main()
