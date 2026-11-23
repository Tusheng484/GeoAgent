"""Reuse existing GeoPilot tests and manifests to report T01–T08 local evidence."""

import argparse
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import json
import os
from pathlib import Path
import platform
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp
from time import perf_counter
import unittest

ROOT = Path(__file__).resolve().parents[2]
V1 = "tests.integration.test_suitability_qgis.SuitabilityQgisIntegration.test_v1_geometry_area_and_immutable_sources"
THRESHOLD = (
    "tests.integration.test_suitability_qgis.SuitabilityQgisIntegration."
    "test_strict_15_degree_threshold_excludes_equality_and_nodata"
)
REVISIONS = (
    "tests.integration.test_revision_execution.QgisRevisionTests."
    "test_incremental_v2_and_v3_match_complete_recomputation"
)
SOURCE_CHANGE = (
    "tests.evaluation.test_source_change.SourceChangeQgisTests."
    "test_changed_river_bytes_invalidate_only_consumers_and_match_cold_run"
)
SMOKE = "scripts/qgis_smoke.py"
PLAN = "tests.test_suitability.SuitabilityTest."
PATCH = "tests.test_constraint_patch.ConstraintPatchTests."
CACHE = "tests.test_node_cache.NodeCacheTests."
RECOVERY = "tests.test_revision_execution.RevisionExecutionTests."
SPATIAL = "tests.test_result_validation.SpatialResultTests."
STORE = "tests.test_revision_store.RevisionStoreTests."

# An empty tuple is a planned requirement with no existing evidence. An assertion
# can support more than one requirement; run it once (except the timing repeats).
CASES = {
    "T01": ("Metric distance buffer", {
        "100 m river buffer against independently measured residual area": (SMOKE,),
        "500 m projected road boundary against a known coordinate": (V1,),
    }),
    "T02": ("Road and facility coverage", {
        "Road-constrained geometry agrees with a known primary-road radius": (V1,),
        "Nonprimary-road exclusion and facility coverage by exact feature IDs": (
            "tests.evaluation.test_facility_coverage.FacilityCoverageQgisTests."
            "test_primary_road_buffer_covers_exact_fixture_facility_ids",
        ),
    }),
    "T03": ("Clip, intersection, difference", {
        "Both directions of geometry difference vs a closed-form reference": (V1,),
        "Expected river exclusion and no positive-area overlap": (SMOKE,),
    }),
    "T04": ("DEM slope", {
        "Strict 15 degree threshold and direct threshold mask": (THRESHOLD,),
        "Original DEM NoData excluded from the final polygon": (V1,),
    }),
    "T05": ("Initial multi-constraint suitability", {
        "V1 projected candidate geometry, area, spatial constraints and source integrity": (V1,),
    }),
    "T06": ("River 100 m exclusion", {
        "Centerline and water surface semantics; reuse V1 and equal an uncached run": (REVISIONS,),
    }),
    "T07": ("Parameter and dataset revisions", {
        "Road-distance revision equals complete recomputation": (REVISIONS,),
        "Deterministic removal and source-change invalidation in logic tests": (
            PATCH + "test_polygon_buffer_includes_water_and_removal_restores_prior_graph",
            "tests.test_workflows.WorkflowTests.test_updated_river_dataset_invalidates_only_its_consumers",
        ),
        "Real QGIS equivalence after strict slope revision and river constraint removal": (
            "tests.evaluation.test_slope_revision.SlopeAndRemovalQgisTests."
            "test_slope_patch_and_river_removal_match_independent_recomputation",
        ),
        "Real QGIS equivalence after source feature bytes change": (SOURCE_CHANGE,),
    }),
    "T08": ("Invalid assets, interruption and damaged cache", {
        "Missing/ambiguous layer and paths/invalid typed tools": (
            PLAN + "test_explicit_binding_and_ambiguous_or_missing_layers",
            PLAN + "test_preflight_rejects_invalid_tool_ports_nonfinite_data_and_path",
        ),
        "Missing CRS, wrong projected CRS or nonmetric CRS": (
            SPATIAL + "test_rejects_missing_mismatched_or_nonmetre_crs",
        ),
        "Cancellation between steps, node failures and unchanged active revision": (
            PLAN + "test_scheduler_records_failure_and_skips_unfinished_outputs",
            RECOVERY + "test_cancel_is_retained_and_duplicate_or_unknown_parent_does_not_run",
            STORE + "test_failed_run_is_auditable_and_does_not_move_active_pointer",
        ),
        "Damaged cache misses and wrong-type recovery": (
            CACHE + "test_corrupted_and_missing_bytes_and_manifest_are_cache_misses",
            RECOVERY + "test_wrong_cached_kind_is_recomputed_and_accepted",
        ),
        "Hard process interruption and post-commit disconnect recovery": (
            "tests.integration.test_revision_recovery.QgisRevisionRecoveryTests."
            "test_killed_native_processing_child_does_not_replace_active_revision",
            "tests.integration.test_revision_recovery.QgisRevisionRecoveryTests."
            "test_lost_post_commit_response_is_recoverable_from_fresh_history",
        ),
    }),
}


def overall(statuses) -> str:
    values = tuple(statuses)
    if "fail" in values:
        return "fail"
    if values and all(status == "pass" for status in values):
        return "pass"
    return "skipped"


def summarize_case(case_id, evidence, scenarios):
    rows = []
    for name, required in scenarios.items():
        selected = {key: evidence.get(key, {"status": "skipped", "detail": "No observed assertion"})
                    for key in required}
        rows.append({
            "name": name,
            "status": overall(item["status"] for item in selected.values()),
            "evidence": selected,
            "detail": None if required else "No existing benchmark covers this planned requirement",
        })
    return {"id": case_id, "status": overall(row["status"] for row in rows), "scenarios": rows}


def summarize_timings(samples):
    return {
        "paired_samples": len(samples),
        "observations": samples,
        "median_seconds": {
            "warm": median(row["warm_seconds"] for row in samples),
            "cache_off": median(row["cache_off_seconds"] for row in samples),
        } if len(samples) >= 3 else None,
    }


def one_test(identifier):
    start = perf_counter()
    stream = StringIO()
    # unittest output is kept separate from the JSON, including test diagnostics.
    with redirect_stdout(stream):
        suite = unittest.TestLoader().loadTestsFromName(identifier)
        result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
    if result.errors or result.failures or result.unexpectedSuccesses or not result.testsRun:
        status = "fail"
    elif result.skipped or result.expectedFailures:
        status = "skipped"
    else:
        status = "pass"
    return {"status": status, "duration_seconds": round(perf_counter() - start, 3),
            "detail": stream.getvalue().strip()}


def run_smoke(qgis_root):
    if qgis_root is None:
        return {"status": "skipped", "detail": "Use --qgis-root for the real QGIS test"}
    start = perf_counter()
    try:
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / SMOKE), "--qgis-root", str(qgis_root)],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, shell=False, check=False,
        )
        status = "pass" if result.returncode == 0 else "fail"
        detail = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part.strip())
    except (OSError, subprocess.TimeoutExpired) as exc:
        status, detail = "fail", str(exc)
    return {"status": status, "detail": detail, "duration_seconds": round(perf_counter() - start, 3)}


def timing_pair(root, revision_id):
    from geopilot.storage.revisions import RevisionStore

    indexes = tuple(root.glob("m2-*/work/index.sqlite"))
    if len(indexes) != 1:
        raise ValueError("Could not identify the real-QGIS revision evidence database")
    store = RevisionStore(indexes[0])
    warm = store.get("suitability", revision_id)
    cache_off = store.get("suitability", revision_id + "-cold")

    def duration(revision):
        if revision is None or revision.status != "succeeded" or not revision.quality_report.get("passed"):
            raise ValueError("A completed validated revision is required for paired timing")
        manifest = revision.run_manifest
        seconds = (datetime.fromisoformat(manifest["finished_at"]) -
                   datetime.fromisoformat(manifest["started_at"])).total_seconds()
        if seconds <= 0:
            raise ValueError("Invalid scheduler interval")
        return round(seconds, 3)

    return {"warm_seconds": duration(warm), "cache_off_seconds": duration(cache_off),
            "warm_reused_nodes": sum(node["status"] == "reused" for node in warm.run_manifest["nodes"]),
            "cache_off_reused_nodes": sum(node["status"] == "reused" for node in cache_off.run_manifest["nodes"]),
            "warm_run_id": warm.run_id, "cache_off_run_id": cache_off.run_id}


def benchmark(qgis_root, run_root, repeats, verbose=False):
    for key in ("GEOPILOT_QGIS_ROOT", "GEOPILOT_M2_QGIS_ROOT", "GEOPILOT_TEST_QGIS_ROOT",
                "GEOPILOT_M2_EVIDENCE_ROOT"):
        os.environ.pop(key, None)
    if qgis_root is not None:
        for key in ("GEOPILOT_QGIS_ROOT", "GEOPILOT_M2_QGIS_ROOT", "GEOPILOT_TEST_QGIS_ROOT"):
            os.environ[key] = str(qgis_root)
        from geopilot.tools.processing import ProcessingBackend
        try:
            gis = ProcessingBackend(qgis_root).versions()
        except (RuntimeError, OSError) as exc:
            gis = {"error": str(exc)}
    else:
        gis = None

    evidence = {}
    samples = {"V2": [], "V3": []}
    timing_errors = []
    test_ids = tuple(dict.fromkeys(test for _, cases in CASES.values() for tests in cases.values() for test in tests))
    for identifier in test_ids:
        if verbose:
            print(f"Running {identifier}", file=sys.stderr, flush=True)
        if identifier == SMOKE:
            evidence[identifier] = run_smoke(qgis_root)
        elif identifier == SOURCE_CHANGE:
            key = "GEOPILOT_T07_EVIDENCE_ROOT"
            previous = os.environ.get(key)
            os.environ[key] = str(run_root)
            try:
                evidence[identifier] = one_test(identifier)
            finally:
                if previous is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = previous
        elif identifier != REVISIONS:
            evidence[identifier] = one_test(identifier)
        else:
            runs = []
            for repeat in range(1 if qgis_root is None else repeats):
                if verbose:
                    print(f"  matched run {repeat + 1}/{repeats}", file=sys.stderr, flush=True)
                directory = run_root / f"r{repeat + 1:02d}"
                directory.mkdir()
                os.environ["GEOPILOT_M2_EVIDENCE_ROOT"] = str(directory)
                record = one_test(identifier)
                runs.append(record)
                if record["status"] == "pass":
                    try:
                        pair = {revision_id: timing_pair(directory, revision_id) for revision_id in samples}
                        for revision_id, sample in pair.items():
                            samples[revision_id].append(sample)
                    except (OSError, ValueError, KeyError, AttributeError) as exc:
                        timing_errors.append(f"Repeat {repeat + 1}: {exc}")
            evidence[identifier] = {"status": overall(record["status"] for record in runs), "repeats": runs}

    cases = []
    for case_id, (name, scenarios) in CASES.items():
        case = summarize_case(case_id, evidence, scenarios)
        cases.append({**case, "name": name})
    totals = {status: sum(item["status"] == status for item in cases) for status in ("pass", "fail", "skipped")}
    totals["planned"] = len(CASES)
    return {
        "schema_version": 1, "suite": "GeoPilot-Bench local synthetic",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "environment": {"python": platform.python_version(), "platform": platform.platform(), "gis": gis},
        "fixture": "examples/suitability/generate.py (synthetic-1); qgis_smoke.py fixture for T01",
        "model": "No external endpoint; existing offline structured intent",
        "case_totals": totals, "cases": cases,
        "timing": {
            "unit": "seconds",
            "method": "Scheduler start-to-finish, paired incremental vs cache disabled on the same fixture. "
                      "OS caches are not flushed. No speedup inference.",
            "requested_repeats": repeats,
            "errors": timing_errors,
            "revisions": {key: summarize_timings(values) for key, values in samples.items()},
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qgis-root", type=Path, help="QGIS LTR installation root; skip real-QGIS checks when absent")
    parser.add_argument("--evidence-dir", type=Path, help="Keep raw test artifacts in a new child directory")
    parser.add_argument("--output", type=Path, help="Write JSON to a new path instead of stdout")
    parser.add_argument("--repeats", type=int, default=3, choices=range(1, 11), help="Paired real-QGIS runs (default: 3)")
    parser.add_argument("--verbose", action="store_true", help="Log progress to stderr")
    args = parser.parse_args(argv)
    qgis = args.qgis_root.resolve() if args.qgis_root else None
    if args.output and args.output.exists():
        parser.error("Report already exists; choose a new output path")
    if args.evidence_dir:
        args.evidence_dir.mkdir(parents=True, exist_ok=True)
        raw = Path(mkdtemp(prefix="bench-", dir=args.evidence_dir.resolve()))
        report = benchmark(qgis, raw, args.repeats, args.verbose)
        report["retained_artifacts"] = str(raw)
    else:
        with TemporaryDirectory(prefix="gp-bench-") as temporary:
            report = benchmark(qgis, Path(temporary), args.repeats, args.verbose)
        report["retained_artifacts"] = None
    payload = json.dumps(report, indent=2, ensure_ascii=True, allow_nan=False) + "\n"
    if args.output:
        with args.output.open("x", encoding="utf-8") as output:
            output.write(payload)
        print(args.output)
    else:
        print(payload, end="")
    return int(bool(report["case_totals"]["fail"] or report["timing"]["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())

