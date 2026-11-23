from dataclasses import replace
import unittest

from geopilot.agent.demo import suitability_demo
from geopilot.agent.revision import analyze_revision
from geopilot.domain.workflow import InputRef, Node, Workflow


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.v1, self.v2, self.v3 = (turn.workflow for turn in suitability_demo())

    def test_order_honors_every_dependency(self):
        positions = {node.id: index for index, node in enumerate(self.v2.topological_order())}
        for node in self.v2.nodes:
            for _, ref in node.inputs:
                if ref.kind == "node":
                    self.assertLess(positions[ref.id], positions[node.id])

    def test_river_revision_reuses_base_candidates(self):
        impact = analyze_revision(self.v1, self.v2)
        self.assertEqual(impact.added, ("river_buffer", "exclude_rivers"))
        self.assertEqual(impact.recompute, ("river_buffer", "exclude_rivers", "validate_candidates", "area_summary"))
        self.assertIn("base_candidates", impact.reuse_candidates)
        river_buffer = next(node for node in self.v2.nodes if node.id == "river_buffer")
        self.assertEqual(dict(river_buffer.parameters)["distance_m"], 100)

    def test_road_revision_preserves_independent_branches(self):
        impact = analyze_revision(self.v2, self.v3)
        self.assertEqual(set(impact.changed), {"road_buffer", "area_summary"})
        self.assertEqual(set(impact.reuse_candidates), {"major_roads", "slope", "gentle_slope", "river_buffer"})
        self.assertIn("exclude_rivers", impact.recompute)

    def test_updated_river_dataset_invalidates_only_its_consumers(self):
        datasets = tuple(
            replace(dataset, version="demo-2") if dataset.id == "rivers" else dataset
            for dataset in self.v2.datasets
        )
        impact = analyze_revision(self.v2, replace(self.v2, datasets=datasets))
        self.assertEqual(impact.recompute, ("river_buffer", "exclude_rivers", "validate_candidates", "area_summary"))

    def test_removing_river_constraint_changes_final_validation_inputs(self):
        impact = analyze_revision(self.v2, self.v1)
        self.assertEqual(impact.removed, ("river_buffer", "exclude_rivers"))
        self.assertEqual(impact.recompute, ("validate_candidates", "area_summary"))

    def test_missing_dataset_is_rejected(self):
        datasets = tuple(dataset for dataset in self.v2.datasets if dataset.id != "rivers")
        with self.assertRaisesRegex(ValueError, "Unknown dataset reference 'rivers'"):
            replace(self.v2, datasets=datasets).topological_order()

    def test_dependency_cycle_is_rejected(self):
        workflow = Workflow((), (
            Node("a", "example", (("input", InputRef("node", "b")),)),
            Node("b", "example", (("input", InputRef("node", "a")),)),
        ), ("a",))
        with self.assertRaisesRegex(ValueError, "dependency cycle"):
            workflow.topological_order()


if __name__ == "__main__":
    unittest.main()
