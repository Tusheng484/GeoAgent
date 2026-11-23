"""Independent true-QGIS checks for a strict slope edit and river removal."""

from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from examples.suitability.generate import EPSG, generate
from geopilot.agent.constraint_patch import ConstraintPatch, RiverExclusion, revise_workflow
from geopilot.agent.planner import decode_suitability_intent, load_project_context, plan_suitability
from geopilot.execution.cache import NodeCache, sha256_file
from geopilot.execution.revision_execution import execute_revision
from geopilot.storage.revisions import RevisionStore
from geopilot.tools.processing import ProcessingBackend
from geopilot.validation.result import AreaTolerance, make_suitability_validator


@unittest.skipUnless(os.environ.get("GEOPILOT_QGIS_ROOT"), "Set GEOPILOT_QGIS_ROOT for actual QGIS")
class SlopeAndRemovalQgisTests(unittest.TestCase):
    def test_slope_patch_and_river_removal_match_independent_recomputation(self):
        with TemporaryDirectory(prefix="gp-t07-") as directory:
            root = Path(directory).resolve()
            qgis_root = Path(os.environ["GEOPILOT_QGIS_ROOT"])
            backend = ProcessingBackend(qgis_root)
            context_file = generate(root / "data", backend)
            intent = decode_suitability_intent(context_file.with_name("intent.json").read_text(encoding="utf-8"))
            context = load_project_context(context_file)
            before = {item.id: sha256_file(item.path) for item in context.datasets}
            workspace = root / "work"
            store = RevisionStore(workspace / "index.sqlite")
            cache = NodeCache(workspace / "cache")
            tolerance = AreaTolerance(0.01, "integer synthetic fixture")
            validator = make_suitability_validator(working_epsg=EPSG, tolerance=tolerance, qgis_root=qgis_root)

            def run(workflow, revision_id, parent=None, *, incremental=True):
                revision = execute_revision(
                    workflow, workspace, task_id="incremental" if incremental else "recompute",
                    revision_id=revision_id, parent_revision_id=parent, store=store, backend=backend,
                    cache=cache if incremental else None, validator=validator, activate=False,
                )
                self.assertEqual(revision.status, "succeeded", revision.error)
                self.assertTrue(revision.quality_report["passed"])
                return revision

            def candidate(revision):
                outputs = revision.run_manifest["outputs"]
                return Path(outputs["validate_candidates"]["path"])

            def acreage(revision):
                summary = Path(revision.run_manifest["outputs"]["area_summary"]["path"])
                return json.loads(summary.read_text(encoding="utf-8"))["area_m2"]

            def assert_equivalent(edited, complete, expected_area, expected_reuse):
                reused = {record["node_id"] for record in edited.run_manifest["nodes"] if record["status"] == "reused"}
                self.assertEqual(reused, expected_reuse)
                self.assertTrue(all(record["status"] == "succeeded" for record in complete.run_manifest["nodes"]))
                self.assertAlmostEqual(acreage(edited), expected_area, delta=tolerance.square_metres)
                self.assertAlmostEqual(acreage(complete), expected_area, delta=tolerance.square_metres)
                comparisons = []
                for index, (first, second) in enumerate(((edited, complete), (complete, edited))):
                    difference = root / f"diff_{edited.revision_id}_{index}.gpkg"
                    backend._processing("native:difference", difference, INPUT=str(candidate(first)),
                                        OVERLAY=str(candidate(second)))
                    comparisons.extend(row["area_m2"] for row in backend.measure(difference))
                self.assertLessEqual(sum(comparisons), tolerance.square_metres)
                print(f"{edited.revision_id}: {acreage(edited):.2f} m², "
                      f"reused {len(reused)}, symmetric difference {sum(comparisons):.8f} m²")

            river = ConstraintPatch(river=RiverExclusion("river_centerline", coverage_confirmed=True))
            v1 = run(plan_suitability(intent, context), "V1")
            v2 = run(revise_workflow(v1, river, context=context), "V2", "V1")
            self.assertAlmostEqual(acreage(v2), 470_000, delta=tolerance.square_metres)
            relaxed = run(revise_workflow(v2, ConstraintPatch(slope_max_degrees_exclusive=45)), "Slope45", "V2")
            removed = run(revise_workflow(relaxed, ConstraintPatch(remove_river=True)), "NoRiver", "Slope45")
            self.assertEqual([item.revision_id for item in store.lineage("incremental", "NoRiver")],
                             ["V1", "V2", "Slope45", "NoRiver"])
            self.assertIn("river_centerline", relaxed.input_snapshot)
            self.assertNotIn("river_centerline", removed.input_snapshot)

            # Compile the references from independent intent, not from either edited output.
            steep_plan = plan_suitability(replace(intent, slope_max_degrees_exclusive=45), context)
            cold_relaxed = run(revise_workflow(steep_plan, river, context=context), "Slope45", incremental=False)
            cold_removed = run(steep_plan, "NoRiver", incremental=False)
            # The 800–900 m column is ~26.565°, the next column is exactly 45°.
            # Only the first is admitted, adding one 100 m × 1,000 m strip.
            assert_equivalent(relaxed, cold_relaxed, 570_000, {"major_roads", "road_buffer", "slope", "river_buffer"})
            # Restored 100 m on each river side, both through the entire 1,000 m study height.
            assert_equivalent(removed, cold_removed, 770_000, {
                "major_roads", "road_buffer", "slope", "gentle_slope",
                "road_slope_overlap", "clip_to_study", "base_candidates",
            })
            self.assertEqual({item.id: sha256_file(item.path) for item in context.datasets}, before)

