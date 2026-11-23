"""A local, structured frontend to persistent suitability revisions."""

import argparse
from collections import Counter
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import NamedTemporaryFile

from geopilot.agent.constraint_patch import ConstraintPatch, RiverExclusion, revise_workflow
from geopilot.agent.planner import ProjectContext, decode_suitability_intent, load_project_context, plan_suitability
from geopilot.domain.workflow_payload import workflow_from_payload
from geopilot.execution.cache import NodeCache, sha256_file
from geopilot.execution.revision_execution import execute_revision
from geopilot.storage.revisions import RevisionStore
from geopilot.tools.processing import ProcessingBackend
from geopilot.tools.registry import number
from geopilot.validation.preflight import check_source
from geopilot.validation.result import AreaTolerance, make_suitability_validator


def register(parent) -> None:
    parser = parent.add_parser("revision", help="Run and inspect versioned local suitability tasks")
    commands = parser.add_subparsers(dest="revision_command", required=True)
    init = commands.add_parser("init", help="Create the first revision from context and intent JSON")
    apply = commands.add_parser(
        "apply", help="Apply an explicit edit to a successful parent using its retained inputs",
        epilog="Retain the workspace runtime and its inputs. Missing or damaged parent snapshots are never "
               "replaced from the original project. This command does not update a QGIS Desktop project.",
    )
    history = commands.add_parser("history", help="Read a task's recorded revisions and active pointer")
    for command in (init, apply, history):
        command.add_argument("--workspace", type=Path, required=True)
        command.add_argument("--task", required=True, help="Exact task ID")
    for command in (init, apply):
        command.add_argument("--revision", required=True, help="A new revision ID within this task")
        command.add_argument("--qgis-root", type=Path, help="Windows QGIS LTR installation root")
        command.add_argument("--tolerance-m2", type=float, required=True, help="Absolute QA area tolerance")
        command.add_argument("--tolerance-source", required=True, help="Reason for this QA tolerance")
        command.add_argument("--timeout-seconds", type=float, default=120)
        command.add_argument("--no-cache", action="store_true", help="Compute all steps without cache reuse")
        command.add_argument("--activate", action="store_true",
                             help="Make the validated success active in the local task index")
    init.add_argument("--context", type=Path, required=True)
    init.add_argument("--intent", type=Path, required=True)
    apply.add_argument("--parent", required=True, help="Exact successful parent revision ID")
    apply.add_argument("--context", type=Path, help="Source context JSON for an explicit new river binding")
    river = apply.add_mutually_exclusive_group()
    river.add_argument("--river-dataset", help="Exact ID of a river line or polygon in --context")
    river.add_argument("--remove-river", action="store_true")
    apply.add_argument("--river-distance-m", type=float, help="Buffer from centreline or water boundary (default: 100)")
    apply.add_argument("--confirm-river-coverage", action="store_true",
                       help="Attest coverage extends through the study area and the full requested margin")
    apply.add_argument("--roads-within-m", type=float)
    apply.add_argument("--sort-area", choices=("default", "descending"))


def _direct_directory(path: Path) -> None:
    if path.resolve() != path:
        raise ValueError(f"Unsafe workspace directory: {path}")
    path.mkdir(parents=True, exist_ok=True)


def _managed_copy(source: Path, source_root: Path, dataset_id: str, digest: str) -> Path:
    # Keep bytes independent of original and historical run files. A stable
    # name also prevents artificial plan changes from staging-path differences.
    token = sha256(f"{dataset_id}\0{digest}".encode("utf-8")).hexdigest()[:24]
    directory = source_root / token
    _direct_directory(directory)
    target = directory / ("asset" + source.suffix.lower())
    if target.resolve() != target:
        raise ValueError(f"Unsafe managed snapshot path: {target}")
    if target.is_file() and sha256_file(target) == digest:
        return target
    if target.exists():
        raise ValueError(f"Managed snapshot is damaged: {target}")
    temp = None
    try:
        with source.open("rb") as original, NamedTemporaryFile(dir=directory, delete=False) as copied:
            temp = Path(copied.name)
            shutil.copyfileobj(original, copied, length=1024 * 1024)
        if sha256_file(temp) != digest:
            raise ValueError(f"Source changed while staging: {source.name}")
        os.replace(temp, target)
        return target
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _closed_copy(dataset, original_root: Path, managed_sources: Path):
    source = check_source(dataset, original_root)
    digest = sha256_file(source)
    path = _managed_copy(source, managed_sources, dataset.id, digest)
    if check_source(dataset, original_root) != source or sha256_file(source) != digest:
        raise ValueError(f"{dataset.id}: source changed during staging")
    return replace(dataset, path=path)


def _apply_patch(args: argparse.Namespace) -> ConstraintPatch:
    if args.roads_within_m is not None and not number(args.roads_within_m, 0, 100_000):
        raise ValueError("--roads-within-m must be finite and in (0, 100000]")
    river = None
    if args.river_dataset:
        if args.context is None or not args.confirm_river_coverage:
            raise ValueError("--river-dataset requires --context and explicit --confirm-river-coverage")
        distance = 100 if args.river_distance_m is None else args.river_distance_m
        if not number(distance, 0, 100_000):
            raise ValueError("--river-distance-m must be finite and in (0, 100000]")
        river = RiverExclusion(args.river_dataset, distance, coverage_confirmed=True)
    elif args.context is not None or args.confirm_river_coverage or args.river_distance_m is not None:
        raise ValueError("--context, --river-distance-m and --confirm-river-coverage require --river-dataset")
    if river is None and not args.remove_river and args.roads_within_m is None and args.sort_area is None:
        raise ValueError("Provide at least one river, road distance or area sort edit")
    return ConstraintPatch(
        river=river, remove_river=args.remove_river, roads_within_m=args.roads_within_m,
        sort_area_descending=None if args.sort_area is None else args.sort_area == "descending",
    )


def _restore_parent(parent, patch: ConstraintPatch, runtime: Path, managed_sources: Path):
    workflow = workflow_from_payload(parent.workflow)
    input_directory = runtime / "runs" / parent.run_id / "inputs"
    branch = {"project_rivers", "river_buffer", "exclude_rivers"} if patch.river or patch.remove_river else set()
    unnecessary = {
        ref.id for node in workflow.nodes if node.id in branch for _, ref in node.inputs if ref.kind == "dataset"
    } - {
        ref.id for node in workflow.nodes if node.id not in branch for _, ref in node.inputs if ref.kind == "dataset"
    }
    datasets = []
    for dataset in workflow.datasets:
        if dataset.id in unnecessary:
            datasets.append(dataset)
            continue
        try:
            recorded = parent.input_snapshot[dataset.id]
            snapshot = Path(recorded["snapshot_path"])
            if not snapshot.is_absolute() or not snapshot.is_relative_to(input_directory) or snapshot.resolve() != snapshot:
                raise ValueError("snapshot path is outside the retained run inputs")
            if sha256_file(snapshot) != recorded["sha256"]:
                raise ValueError("retained snapshot checksum mismatch")
            path = _managed_copy(snapshot, managed_sources, dataset.id, recorded["sha256"])
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise ValueError(f"{dataset.id}: retained parent snapshot unavailable or damaged ({error})") from error
        datasets.append(replace(dataset, path=path))
    return replace(workflow, datasets=tuple(datasets), source_root=managed_sources)


def _snapshot_river(context_file: Path, workflow, river: RiverExclusion) -> ProjectContext:
    context = load_project_context(context_file)
    if context.working_crs != workflow.working_crs:
        raise ValueError("River context must use the parent revision's working CRS")
    matches = tuple(dataset for dataset in context.datasets if dataset.id == river.dataset_id)
    if len(matches) != 1 or matches[0].role not in {"river", "rivers"} or matches[0].geometry not in {"line", "polygon"}:
        raise ValueError("An exact river dataset ID with line or polygon geometry is required")
    dataset = _closed_copy(matches[0], context.source_root, workflow.source_root)
    return ProjectContext((dataset,), context.working_crs, workflow.source_root)


def _summary(revision, runtime: Path) -> dict:
    manifest = revision.run_manifest
    candidate = revision.quality_report.get("reports", {}).get("validate_candidates", {})
    return {
        "revision": revision.revision_id, "parent_revision": revision.parent_revision_id,
        "status": revision.status, "run_id": revision.run_id, "error": revision.error,
        "manifest": str(runtime / "runs" / revision.run_id / "run.json"),
        "outputs": manifest.get("outputs", {}), "node_counts": Counter(node["status"] for node in manifest.get("nodes", [])),
        "validation_passed": revision.quality_report.get("passed"), "candidate_area_m2": candidate.get("candidate_area_m2"),
    }


def run(args: argparse.Namespace) -> int:
    try:
        if not args.task.strip() or (args.revision_command != "history" and not args.revision.strip()):
            raise ValueError("Task and revision IDs cannot be blank")
        workspace = args.workspace.resolve()
        if workspace.drive.startswith("\\\\"):
            raise ValueError("Choose a local workspace")
        runtime, managed_sources = workspace / "rt", workspace / "src"
        index = workspace / "index.sqlite"
        if index.resolve() != index:
            raise ValueError("Revision index cannot be a link outside the workspace")
        if args.revision_command == "history":
            if not index.is_file():
                raise ValueError(f"No revision index at {index}")
            store = RevisionStore(index)
            active = store.active(args.task)
            _print({"task": args.task, "active_revision": active.revision_id if active else None,
                    "revisions": [_summary(revision, runtime) for revision in store.list(args.task)]})
            return 0

        patch = _apply_patch(args) if args.revision_command == "apply" else None
        tolerance = AreaTolerance(args.tolerance_m2, args.tolerance_source)
        backend = ProcessingBackend(args.qgis_root, timeout_seconds=args.timeout_seconds)
        if patch is not None and not index.is_file():
            raise ValueError(f"No revision index at {index}; initialize this task first")
        _direct_directory(workspace)
        _direct_directory(runtime)
        _direct_directory(managed_sources)
        store = RevisionStore(index)
        if patch is None:
            if any(row.status == "succeeded" for row in store.list(args.task)):
                raise ValueError("Task already has a successful revision; use revision apply with an exact parent ID")
            if store.get(args.task, args.revision) is not None:
                raise ValueError(f"Revision {args.revision!r} is already recorded; use a fresh ID for the retry")
            context = load_project_context(args.context)
            intent = decode_suitability_intent(args.intent.read_text(encoding="utf-8-sig"))
            original = plan_suitability(intent, context)
            datasets = tuple(_closed_copy(dataset, context.source_root, managed_sources) for dataset in original.datasets)
            workflow = replace(original, datasets=datasets, source_root=managed_sources)
        else:
            parent = store.get(args.task, args.parent)
            if parent is None or parent.status != "succeeded" or parent.quality_report.get("passed") is not True:
                raise ValueError(f"Choose an existing validated parent revision in task {args.task!r}: {args.parent!r}")
            if store.get(args.task, args.revision) is not None:
                raise ValueError(f"Revision {args.revision!r} already exists in this task")
            workflow = _restore_parent(parent, patch, runtime, managed_sources)
            context = _snapshot_river(args.context, workflow, patch.river) if patch.river else None
            workflow = revise_workflow(workflow, patch, context=context)

        validator = make_suitability_validator(working_epsg=int(workflow.working_crs.removeprefix("EPSG:")),
                                              qgis_root=args.qgis_root, tolerance=tolerance,
                                              timeout_seconds=args.timeout_seconds)
        result = execute_revision(
            workflow, runtime, task_id=args.task, revision_id=args.revision, store=store,
            parent_revision_id=args.parent if patch is not None else None, backend=backend,
            cache=None if args.no_cache else NodeCache(runtime / "cache"), validator=validator, activate=args.activate,
        )
        active = store.active(args.task)
        _print({"task": args.task, "active_revision": active.revision_id if active else None, **_summary(result, runtime)})
        return int(result.status != "succeeded")
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        print(f"Suitability revision {args.revision_command} failed: {error}", file=sys.stderr)
        return 1


def _print(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))
