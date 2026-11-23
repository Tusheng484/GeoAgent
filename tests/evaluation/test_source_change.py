"""Verify actual QGIS cache invalidation when only river source bytes change."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
import unittest

from examples.suitability.generate import EPSG, generate, line
from geopilot.agent.constraint_patch import ConstraintPatch, RiverExclusion, revise_workflow
from geopilot.agent.planner import decode_suitability_intent, load_project_context, plan_suitability
from geopilot.execution.cache import NodeCache, sha256_file
from geopilot.execution.revision_execution import execute_revision
from geopilot.storage.revisions import RevisionStore
from geopilot.tools.processing import ProcessingBackend
from geopilot.validation.result import AreaTolerance, make_suitability_validator


@unittest.skipUnless(os.environ.get("GEOPILOT_QGIS_ROOT"), "Set GEOPILOT_QGIS_ROOT for actual QGIS")
class SourceChangeQgisTests(unittest.TestCase):
    def test_changed_river_bytes_invalidate_only_consumers_and_match_cold_run(self):
        evidence_root = os.environ.get("GEOPILOT_T07_EVIDENCE_ROOT")
        if evidence_root:
            root = Path(mkdtemp(prefix="t07-source-", dir=evidence_root)).resolve()
        else:
            directory = TemporaryDirectory(prefix="t07-source-")
            self.addCleanup(directory.cleanup)
            root = Path(directory.name).resolve()
        qgis_root = Path(os.environ["GEOPILOT_QGIS_ROOT"])
        backend = ProcessingBackend(qgis_root)
        context_path = generate(root / "data", backend)
        context = load_project_context(context_path)
        intent = decode_suitability_intent(context_path.with_name("intent.json").read_text(encoding="utf-8"))
        patch = ConstraintPatch(river=RiverExclusion("river_centerline", coverage_confirmed=True))

        def compile_intent():
            return revise_workflow(plan_suitability(intent, context), patch, context=context)

        workflow = compile_intent()
        source_paths = {item.id: item.path for item in context.datasets}
        before = {name: sha256_file(path) for name, path in source_paths.items()}
        untouched_context = context_path.read_bytes()
        river_path = source_paths["river_centerline"]
        tolerance = AreaTolerance(0.01, "Synthetic grid in a projected metre CRS")
        validator = make_suitability_validator(working_epsg=EPSG, tolerance=tolerance, qgis_root=qgis_root)
        workspace = root / "work"
        store = RevisionStore(workspace / "index.sqlite")
        cache = NodeCache(workspace / "cache")

        def run(plan, revision_id, expected_checksums, *, parent=None, use_cache=True, activate=True):
            revision = execute_revision(
                plan, workspace, task_id="suitability", revision_id=revision_id,
                parent_revision_id=parent, store=store, backend=backend,
                cache=cache if use_cache else None, validator=validator, activate=activate,
            )
            self.assertEqual(revision.status, "succeeded", revision.error)
            self.assertTrue(revision.quality_report["passed"], revision.quality_report)
            self.assertEqual(revision.input_snapshot.keys(), {item.id for item in plan.datasets})
            for name, entry in revision.input_snapshot.items():
                snapshot = Path(entry["snapshot_path"])
                self.assertTrue(snapshot.is_relative_to(workspace / "runs" / revision.run_id / "inputs"))
                self.assertNotEqual(snapshot, source_paths[name])
                self.assertEqual(Path(entry["path"]), source_paths[name])
                self.assertEqual(entry["sha256"], expected_checksums[name])
                self.assertEqual(sha256_file(snapshot), expected_checksums[name])
            return revision

        def candidate(revision):
            return Path(revision.run_manifest["outputs"]["validate_candidates"]["path"])

        def area(revision):
            summary = Path(revision.run_manifest["outputs"]["area_summary"]["path"])
            return json.loads(summary.read_text(encoding="utf-8"))["area_m2"]

        def difference(name, first, second):
            path = root / f"{name}.gpkg"
            backend._processing("native:difference", path, INPUT=str(candidate(first)), OVERLAY=str(candidate(second)))
            return sum(item["area_m2"] for item in backend.measure(path))

        baseline = run(workflow, "V2-original", before)
        self.assertAlmostEqual(area(baseline), 470_000, delta=tolerance.square_metres)
        historic_river = Path(baseline.input_snapshot["river_centerline"]["snapshot_path"])
        historic_candidate = baseline.run_manifest["outputs"]["validate_candidates"]["sha256"]

        # Move the synthetic river between runs without changing its path, dataset version,
        # coverage declaration, or any parameters. Its new buffer spans x=500700..500900;
        # only its western half is within the eligible slope zone, so it excludes 100,000 m².
        changed_river = json.loads(river_path.read_text(encoding="utf-8"))
        changed_river["features"][0]["geometry"] = line(500800, 3399700, 3401300)
        river_path.write_text(json.dumps(changed_river, indent=2) + "\n", encoding="utf-8")
        after = {name: sha256_file(path) for name, path in source_paths.items()}
        self.assertEqual({name for name in before if before[name] != after[name]}, {"river_centerline"})

        warm = run(workflow, "V2-source-update", after, parent=baseline.revision_id)
        # Compile from the original intent and run against the refreshed source with no cache.
        cold = run(compile_intent(), "V2-source-update-cold", after, use_cache=False, activate=False)
        self.assertEqual(baseline.workflow, warm.workflow)
        self.assertEqual(warm.workflow, cold.workflow)
        self.assertEqual(warm.impact["changed_inputs"], ["river_centerline"])
        self.assertEqual(warm.input_fingerprints, cold.input_fingerprints)
        self.assertEqual({name for name in baseline.input_fingerprints
                          if baseline.input_fingerprints[name] != warm.input_fingerprints[name]}, {"river_centerline"})
        self.assertEqual(baseline.input_snapshot["river_centerline"]["version"],
                         warm.input_snapshot["river_centerline"]["version"])

        warm_nodes = {node["node_id"]: node for node in warm.run_manifest["nodes"]}
        initial_nodes = {node["node_id"]: node for node in baseline.run_manifest["nodes"]}
        reused = {"major_roads", "road_buffer", "slope", "gentle_slope", "road_slope_overlap",
                  "clip_to_study", "base_candidates"}
        recomputed = {"river_buffer", "exclude_rivers", "validate_candidates", "area_summary"}
        self.assertEqual(set(warm_nodes), reused | recomputed)
        self.assertEqual({name for name, node in warm_nodes.items() if node["status"] == "reused"}, reused)
        self.assertEqual({name for name, node in warm_nodes.items() if node["status"] == "succeeded"}, recomputed)
        self.assertTrue(all(node["status"] == "succeeded" for node in cold.run_manifest["nodes"]))
        for name in reused:
            self.assertEqual(warm_nodes[name]["cache_key"], initial_nodes[name]["cache_key"])
            self.assertEqual(warm_nodes[name]["reused_from_run_id"], baseline.run_id)
            self.assertEqual(warm_nodes[name]["reused_from_node_id"], name)
            self.assertEqual(warm_nodes[name]["artifact"]["sha256"], initial_nodes[name]["artifact"]["sha256"])
        for name in recomputed:
            self.assertNotEqual(warm_nodes[name]["cache_key"], initial_nodes[name]["cache_key"])

        self.assertAlmostEqual(area(warm), 570_000, delta=tolerance.square_metres)
        self.assertAlmostEqual(area(cold), 570_000, delta=tolerance.square_metres)
        cold_warm = difference("cold_minus_warm", cold, warm)
        warm_cold = difference("warm_minus_cold", warm, cold)
        self.assertLessEqual(cold_warm + warm_cold, tolerance.square_metres)
        # Old excluded strip is recovered; the newly near-river strip is lost.
        recovered = difference("warm_minus_original", warm, baseline)
        lost = difference("original_minus_warm", baseline, warm)
        self.assertAlmostEqual(recovered, 200_000, delta=tolerance.square_metres)
        self.assertAlmostEqual(lost, 100_000, delta=tolerance.square_metres)

        self.assertEqual(sha256_file(historic_river), before["river_centerline"])
        self.assertEqual(sha256_file(candidate(baseline)), historic_candidate)
        self.assertEqual({name: sha256_file(path) for name, path in source_paths.items()}, after)
        self.assertEqual(context_path.read_bytes(), untouched_context)
        self.assertEqual(store.active("suitability").revision_id, warm.revision_id)
        self.assertEqual([item.revision_id for item in store.lineage("suitability", warm.revision_id)],
                         [baseline.revision_id, warm.revision_id])
        self.assertEqual(store.get("suitability", baseline.revision_id), baseline)
        print(f"River source changed at the same path and version: {area(baseline):.0f} -> {area(warm):.0f} m²; "
              f"{len(reused)} reused, {len(recomputed)} recomputed; warm/cold symmetric difference "
              f"{cold_warm + warm_cold:.8f} m²; artifacts {root}")

