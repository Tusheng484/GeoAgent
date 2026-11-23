"""Opt-in real QGIS V1–V3 persistent revision/geometry verification."""

from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
import json
import os
import unittest

from examples.suitability.generate import EPSG, generate
from geopilot.agent.constraint_patch import ConstraintPatch, RiverExclusion, revise_workflow
from geopilot.agent.planner import decode_suitability_intent, load_project_context, plan_suitability
from geopilot.execution.cache import NodeCache, sha256_file
from geopilot.execution.revision_execution import execute_revision
from geopilot.storage.revisions import RevisionStore
from geopilot.tools.processing import ProcessingBackend
from geopilot.validation.result import AreaTolerance, SuitabilityLayers, _run_qgis_python, make_suitability_validator


@unittest.skipUnless(os.environ.get("GEOPILOT_M2_QGIS_ROOT"), "set GEOPILOT_M2_QGIS_ROOT to a local QGIS installation")
class QgisRevisionTests(unittest.TestCase):
    def test_incremental_v2_and_v3_match_complete_recomputation(self):
        evidence_root = os.environ.get("GEOPILOT_M2_EVIDENCE_ROOT")
        if evidence_root:
            root = Path(mkdtemp(prefix="m2-", dir=evidence_root)).resolve()
        else:
            directory = TemporaryDirectory(prefix="m2-")
            self.addCleanup(directory.cleanup)
            root = Path(directory.name).resolve()
        qgis_root = Path(os.environ["GEOPILOT_M2_QGIS_ROOT"])
        backend = ProcessingBackend(qgis_root)
        context_path = generate(root / "data", backend)
        context = load_project_context(context_path)
        intent = decode_suitability_intent(context_path.with_name("intent.json").read_text(encoding="utf-8"))
        work = root / "work"
        store = RevisionStore(work / "index.sqlite")
        cache = NodeCache(work / "cache")
        tolerance = AreaTolerance(0.01, "Synthetic projected grid in metres")
        validator = make_suitability_validator(working_epsg=EPSG, tolerance=tolerance, qgis_root=qgis_root)
        source_checksums = {dataset.id: sha256_file(dataset.path) for dataset in context.datasets}

        def run(workflow, revision_id, parent_id=None, *, use_cache=True, activate=True):
            revision = execute_revision(
                workflow, work, task_id="suitability", revision_id=revision_id, parent_revision_id=parent_id,
                store=store, backend=backend, cache=cache if use_cache else None, validator=validator,
                activate=activate,
            )
            self.assertEqual(revision.status, "succeeded", revision.error)
            self.assertTrue(revision.quality_report["passed"])
            for artifact in revision.run_manifest["outputs"].values():
                self.assertEqual(sha256_file(Path(artifact["path"])), artifact["sha256"])
            for dataset_id, item in revision.input_snapshot.items():
                snapshot = Path(item["snapshot_path"])
                self.assertTrue(snapshot.is_relative_to(work / "runs" / revision.run_id / "inputs"))
                self.assertNotEqual(snapshot, Path(item["path"]))
                self.assertEqual(sha256_file(snapshot), source_checksums[dataset_id])
            return revision

        v1 = run(plan_suitability(intent, context), "V1")
        baseline = json.loads(Path(v1.run_manifest["outputs"]["area_summary"]["path"]).read_text(encoding="utf-8"))
        self.assertAlmostEqual(baseline["area_m2"], 670_000, places=2)
        print(f"V1: {baseline['area_m2']:.2f} m² (baseline)")
        plan_v2 = revise_workflow(v1, ConstraintPatch(
            river=RiverExclusion("river_centerline", coverage_confirmed=True),
        ), context=context)
        v2 = run(plan_v2, "V2", "V1")
        plan_v3 = revise_workflow(v2, ConstraintPatch(roads_within_m=800, sort_area_descending=True))
        v3 = run(plan_v3, "V3", "V2")
        cold_v2 = run(plan_v2, "V2-cold", "V1", use_cache=False, activate=False)
        cold_v3 = run(plan_v3, "V3-cold", "V2-cold", use_cache=False, activate=False)
        surface = revise_workflow(v1, ConstraintPatch(
            river=RiverExclusion("river_surface", coverage_confirmed=True),
        ), context=context)
        surface_v2 = run(surface, "V2-surface", "V1", activate=False)
        built_up = next(dataset.path for dataset in context.datasets if dataset.role == "built_up")
        surface_summary = json.loads(Path(surface_v2.run_manifest["outputs"]["area_summary"]["path"])
                                     .read_text(encoding="utf-8"))
        self.assertAlmostEqual(surface_summary["area_m2"], 375_000, places=2)
        print(f"V2-surface: {surface_summary['area_m2']:.2f} m² (water surface + 100 m)")

        for incremental, cold, expected_reused, expected_area in (
            (v2, cold_v2, 7, 470_000), (v3, cold_v3, 4, 570_000),
        ):
            self.assertEqual(incremental.input_fingerprints, cold.input_fingerprints)
            incremental_nodes = incremental.run_manifest["nodes"]
            self.assertEqual(sum(node["status"] == "reused" for node in incremental_nodes), expected_reused)
            self.assertEqual(sum(node["status"] == "succeeded" for node in incremental_nodes), 11 - expected_reused)
            prior = {item.run_id: item for item in (v1, v2)}
            for node in incremental_nodes:
                if node["status"] != "reused":
                    continue
                source = prior[node["reused_from_run_id"]]
                origin = next(item for item in source.run_manifest["nodes"] if item["node_id"] == node["reused_from_node_id"])
                self.assertEqual(node["artifact"]["sha256"], origin["artifact"]["sha256"])
            self.assertTrue(all(node["status"] == "succeeded" for node in cold.run_manifest["nodes"]))
            incremental_files = incremental.run_manifest["outputs"]
            cold_files = cold.run_manifest["outputs"]
            cached_shape = Path(incremental_files["validate_candidates"]["path"])
            cold_shape = Path(cold_files["validate_candidates"]["path"])
            comparison = []
            for candidate, other in ((cached_shape, cold_shape), (cold_shape, cached_shape)):
                report = _run_qgis_python(
                    SuitabilityLayers(candidate, other, other, built_up, parent_candidate=other),
                    EPSG, tolerance, qgis_root, 120,
                )
                self.assertTrue(report.passed, report.to_dict())
                check = next((item for item in report.checks if item.code == "within_parent_candidate"), None)
                self.assertIsNotNone(check, report.to_dict())
                self.assertTrue(check.passed, report.to_dict())
                comparison.append(check.area_m2)
            self.assertLessEqual(sum(comparison), tolerance.square_metres)
            cached_summary = json.loads(Path(incremental_files["area_summary"]["path"]).read_text(encoding="utf-8"))
            cold_summary = json.loads(Path(cold_files["area_summary"]["path"]).read_text(encoding="utf-8"))
            self.assertEqual(cached_summary, cold_summary)
            self.assertAlmostEqual(cached_summary["area_m2"], expected_area, places=2)
            print(f"{incremental.revision_id}: reused {expected_reused}, area {cached_summary['area_m2']:.2f} m², "
                  f"cold/warm symmetric difference {sum(comparison):.8f} m²; artifacts {root}")

        self.assertEqual(store.active("suitability").revision_id, "V3")
        self.assertEqual([item.revision_id for item in store.lineage("suitability", "V3")], ["V1", "V2", "V3"])
        self.assertEqual({dataset.id: sha256_file(dataset.path) for dataset in context.datasets}, source_checksums)
