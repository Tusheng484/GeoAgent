from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from geopilot.agent.constraint_patch import ConstraintPatch, RiverExclusion, revise_workflow
from geopilot.agent.planner import ProjectContext, SuitabilityIntent, plan_suitability
from geopilot.agent.revision import analyze_revision
from geopilot.domain.workflow import Dataset, InputRef


class ConstraintPatchTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.crs = "EPSG:32650"
        rows = (
            ("study_area", "polygon"), ("roads", "line"), ("dem", "raster"),
            ("built_up", "polygon"), ("rivers", "line"), ("water", "polygon"),
        )
        self.datasets = []
        for role, geometry in rows:
            path = self.root / (role + (".tif" if geometry == "raster" else ".gpkg"))
            path.touch()
            self.datasets.append(Dataset(
                role, geometry, "v1", path, self.crs, "rivers" if role == "water" else role,
                ("class",) if role == "roads" else (),
                "m" if role == "dem" else None, -9999 if role == "dem" else None,
            ))
        self.context = ProjectContext(tuple(self.datasets), self.crs, self.root)
        self.v1 = plan_suitability(SuitabilityIntent(15, 500, "class", ("primary",)), self.context)

    def add(self, layer="rivers"):
        return revise_workflow(
            self.v1, ConstraintPatch(river=RiverExclusion(layer, coverage_confirmed=True)), context=self.context,
        )

    def test_cumulative_river_and_road_revisions_preserve_independent_branches(self):
        v2 = self.add()
        v3 = revise_workflow(v2, ConstraintPatch(roads_within_m=800, sort_area_descending=True))
        nodes = {node.id: node for node in v3.nodes}
        self.assertEqual(dict(nodes["river_buffer"].inputs)["input"], InputRef("dataset", "rivers"))
        self.assertEqual(dict(nodes["river_buffer"].parameters)["distance_m"], 100)
        self.assertEqual(dict(nodes["road_buffer"].parameters)["distance_m"], 800)
        self.assertIs(dict(nodes["area_summary"].parameters)["descending"], True)
        self.assertEqual(
            analyze_revision(self.v1, v2).recompute,
            ("river_buffer", "exclude_rivers", "validate_candidates", "area_summary"),
        )
        self.assertEqual(
            set(analyze_revision(v2, v3).reuse_candidates), {"major_roads", "slope", "gentle_slope", "river_buffer"},
        )

    def test_polygon_buffer_includes_water_and_removal_restores_prior_graph(self):
        v2 = self.add("water")
        river = next(node for node in v2.nodes if node.id == "river_buffer")
        self.assertEqual(dict(river.inputs)["input"], InputRef("dataset", "water"))
        self.assertEqual(dict(river.parameters), {"distance_m": 100})
        self.assertEqual(revise_workflow(v2, ConstraintPatch(remove_river=True)), self.v1)

    def test_missing_historical_river_can_be_removed_or_rebound(self):
        v2 = self.add()
        self.datasets[4].path.unlink()
        self.assertEqual(revise_workflow(v2, ConstraintPatch(remove_river=True)), self.v1)
        revised = revise_workflow(
            v2, ConstraintPatch(river=RiverExclusion("water", coverage_confirmed=True)), context=self.context,
        )
        self.assertIn("water", {dataset.id for dataset in revised.datasets})
        self.assertNotIn("rivers", {dataset.id for dataset in revised.datasets})

    def test_explicit_binding_current_coverage_and_correct_role_are_required(self):
        for patch in (
            ConstraintPatch(river=RiverExclusion("rivers")),
            ConstraintPatch(river=RiverExclusion("", coverage_confirmed=True)),
            ConstraintPatch(river=RiverExclusion("missing", coverage_confirmed=True)),
            ConstraintPatch(river=RiverExclusion("roads", coverage_confirmed=True)),
            ConstraintPatch(river=RiverExclusion("rivers", distance_m=0, coverage_confirmed=True)),
            ConstraintPatch(roads_within_m=float("inf")),
            ConstraintPatch(sort_area_descending=1),
        ):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                revise_workflow(self.v1, patch, context=self.context)
        duplicate = replace(self.context, datasets=self.context.datasets + (self.datasets[4],))
        with self.assertRaisesRegex(ValueError, "exactly one"):
            revise_workflow(
                self.v1, ConstraintPatch(river=RiverExclusion("rivers", coverage_confirmed=True)), context=duplicate,
            )

    def test_slope_revision_preserves_other_constraints_and_invalidates_dependents(self):
        parent = revise_workflow(
            self.add(), ConstraintPatch(roads_within_m=800, sort_area_descending=True),
        )
        revised = revise_workflow(parent, ConstraintPatch(slope_max_degrees_exclusive=45))
        parent_nodes = {node.id: node for node in parent.nodes}
        new_nodes = {node.id: node for node in revised.nodes}
        self.assertEqual(dict(parent_nodes["gentle_slope"].parameters), {"max_degrees_exclusive": 15})
        self.assertEqual(dict(new_nodes["gentle_slope"].parameters), {"max_degrees_exclusive": 45})
        for node_id in parent_nodes.keys() - {"gentle_slope"}:
            self.assertEqual(new_nodes[node_id], parent_nodes[node_id], node_id)
        impact = analyze_revision(parent, revised)
        self.assertEqual(impact.changed, ("gentle_slope",))
        self.assertEqual(set(impact.reuse_candidates), {"major_roads", "road_buffer", "slope", "river_buffer"})
        self.assertEqual(set(impact.recompute), {
            "gentle_slope", "road_slope_overlap", "clip_to_study", "base_candidates", "exclude_rivers",
            "validate_candidates", "area_summary",
        })

    def test_slope_revision_rejects_invalid_thresholds(self):
        for threshold in (True, 0, -1, 90.01, float("inf"), float("nan"), "45"):
            with self.subTest(threshold=threshold):
                patch = ConstraintPatch(slope_max_degrees_exclusive=threshold)
                with self.assertRaisesRegex(ValueError, "slope_max_degrees_exclusive"):
                    revise_workflow(self.v1, patch)

