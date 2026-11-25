"""Execute a checked workflow in a new run directory and preserve a local record."""

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
from uuid import uuid4

from geopilot.domain.workflow import InputRef, Node, Workflow
from geopilot.domain.workflow_payload import workflow_record
from geopilot.execution.cache import NodeCache, node_cache_key, sha256_file
from geopilot.tools.processing import ProcessingBackend
from geopilot.tools.registry import OPERATIONS, OUTPUT_SUFFIXES, output_kind, registry_version_for
from geopilot.validation.preflight import PreflightError, check_source, validate_workflow

Validator = Callable[[Node, Mapping[str, Path], Path], object]


@dataclass(frozen=True)
class Artifact:
    path: Path
    sha256: str
    kind: str
    size: int


@dataclass(frozen=True)
class NodeRun:
    node_id: str
    status: str
    started_at: str | None = None
    finished_at: str | None = None
    artifact: Artifact | None = None
    algorithms: tuple[str, ...] = ()
    error: str | None = None
    input_fingerprints: dict[str, str] | None = None
    cache_key: str | None = None
    reused_from_run_id: str | None = None
    reused_from_node_id: str | None = None
    cache_warning: str | None = None
    validation_report: Artifact | None = None


@dataclass(frozen=True)
class RunResult:
    run_id: str
    status: str
    nodes: tuple[NodeRun, ...]
    outputs: dict[str, Artifact]
    manifest: Path
    error: str | None = None


def _time() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def dated_run_name(run_id: str) -> str:
    return f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{run_id}"


def _encode(data: object, *, pretty: bool = False) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, default=str, allow_nan=False,
                      indent=2 if pretty else None, separators=None if pretty else (",", ":"))


def _hash(value: object) -> str:
    return sha256(_encode(value).encode("utf-8")).hexdigest()


def _artifact(path: Path, kind: str) -> Artifact:
    if path.is_symlink() or not path.is_file() or path.resolve() != path:
        raise RuntimeError(f"Missing or unsafe {kind} artifact: {path.name}")
    return Artifact(path, sha256_file(path), kind, path.stat().st_size)


def _validation_artifact(output: Path, operation: str) -> Artifact | None:
    if operation == "ndvi_statistics":
        if not output.is_file():
            return None
        artifact = _artifact(output, "validation_report")
        with output.open(encoding="utf-8") as source:
            report = json.load(source)
        if not isinstance(report, dict) or not isinstance(report.get("qa"), dict) or report["qa"].get("passed") is not True:
            raise RuntimeError("NDVI quality report did not confirm passing analysis checks")
        return artifact
    report = output.with_suffix(".validation.json")
    return _artifact(report, "validation_report") if report.is_file() else None


def run_workflow(
    workflow: Workflow, workspace: Path, *, backend: ProcessingBackend | None = None,
    cache: NodeCache | None = None, validator: Validator | None = None,
    cancel: Callable[[], bool] | None = None,
    run_group: str | None = None,
) -> RunResult:
    order = validate_workflow(workflow)
    backend = backend if backend is not None else ProcessingBackend()
    if not isinstance(workspace, Path) or workspace.drive.startswith("\\\\"):
        raise PreflightError("Run workspace must be a local path")
    workspace = workspace.resolve()
    if workspace.drive.startswith("\\\\"):
        raise PreflightError("Run workspace must resolve locally")
    source_root = workflow.source_root.resolve()
    if workspace == source_root or any(check_source(ds, source_root).is_relative_to(workspace) for ds in workflow.datasets):
        raise PreflightError("Run workspace must not contain input files or be the source root")
    if cache is not None:
        cache_root = cache.root.resolve()
        if not cache_root.is_relative_to(workspace) or cache_root == workspace:
            raise PreflightError("Cache must be inside the run workspace as a separate subdirectory")
    workspace.mkdir(parents=True, exist_ok=True)
    runs = workspace / "runs"
    runs.mkdir(exist_ok=True)
    if runs.resolve() != runs:
        raise PreflightError("Unsafe run staging directory (symlink or junction)")
    run_id = uuid4().hex
    if run_group is not None:
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", run_group):
            raise PreflightError("Invalid run group")
        runs /= run_group
        runs.mkdir(exist_ok=True)
        if runs.resolve() != runs:
            raise PreflightError("Unsafe run group directory (symlink or junction)")
        run_id = dated_run_name(run_id)
    run_dir = runs / run_id
    run_dir.mkdir()
    report_operations = {"summarize_area", "ndvi_statistics"}
    statistics = None
    multiple_area_reports = False
    if run_group is not None and any(node.operation in report_operations for node in order):
        statistics = run_dir / "statistics"
        statistics.mkdir()
        if statistics.resolve() != statistics:
            raise PreflightError("Unsafe statistics directory (symlink or junction)")
        multiple_area_reports = sum(node.operation == "summarize_area" for node in order) > 1
    manifest = run_dir / "run.json"
    records: list[NodeRun] = []
    paths: dict[InputRef, Path] = {}
    fingerprints: dict[InputRef, str] = {}
    kinds: dict[InputRef, str] = {}
    source_fingerprints: dict[str, dict] = {}
    outputs: dict[str, Artifact] = {}
    environment: dict[str, str] = {}
    registry_versions = tuple(sorted({registry_version_for(node.operation) for node in order}))
    started_at = _time()
    status = "running"
    error = None

    def write_manifest() -> None:
        data = {
            "schema_version": 1, "run_id": run_id, "status": status, "error": error,
            "started_at": started_at, "finished_at": None if status == "running" else _time(),
            "registry_version": registry_versions[0] if len(registry_versions) == 1 else "mixed",
            "registry_versions": registry_versions,
            "environment": environment,
            "working_crs": workflow.working_crs, "workflow_digest": _hash(workflow_record(workflow)),
            "source_fingerprints": source_fingerprints, "nodes": [asdict(record) for record in records],
            "outputs": {name: asdict(artifact) for name, artifact in outputs.items()},
        }
        scratch = manifest.with_suffix(".tmp")
        with scratch.open("x", encoding="utf-8") as stream:
            stream.write(_encode(data, pretty=True) + "\n")
        scratch.replace(manifest)

    try:
        environment.update(backend.versions())
        if hasattr(backend, "inspect_working_crs"):
            backend.inspect_working_crs(workflow.working_crs, run_dir)
        for index, dataset in enumerate(workflow.datasets):
            try:
                path = check_source(dataset, source_root)
                digest = sha256_file(path)
                if dataset.expected_sha256 is not None and digest != dataset.expected_sha256:
                    raise PreflightError("Source artifact has changed since preview; generate a new plan")
                snapshot = run_dir / "inputs" / f"{index:02d}" / ("dataset" + path.suffix.lower())
                snapshot.parent.mkdir(parents=True, exist_ok=False)
                with path.open("rb") as source, snapshot.open("xb") as target:
                    shutil.copyfileobj(source, target, length=1024 * 1024)
                if sha256_file(snapshot) != digest or check_source(dataset, source_root) != path:
                    raise PreflightError("Source changed while making its immutable snapshot")
                backend.inspect_dataset(replace(dataset, path=snapshot), dataset.crs, run_dir)
            except (OSError, RuntimeError, ValueError) as exc:
                raise PreflightError(f"{dataset.id}: {exc}") from exc
            reference = InputRef("dataset", dataset.id)
            paths[reference] = snapshot
            kinds[reference] = dataset.geometry
            dataset_metadata = asdict(dataset)
            dataset_metadata.pop("path")
            dataset_metadata.pop("expected_sha256")  # Integrity assertion, not analytical metadata.
            fingerprints[reference] = _hash({"content": digest, "metadata": dataset_metadata})
            source_fingerprints[dataset.id] = {
                "path": path, "snapshot_path": snapshot, "sha256": digest,
                "fingerprint": fingerprints[reference], "version": dataset.version,
            }
        if hasattr(backend, "inspect_workflow_sources"):
            backend.inspect_workflow_sources(workflow, {ref.id: path for ref, path in paths.items()}, run_dir)
    except (OSError, RuntimeError, ValueError) as exc:
        status, error = "failed", f"Preflight: {exc}"

    select_algorithms = getattr(backend, "algorithms_for", None)
    for node in order:
        if status == "running" and cancel is not None and cancel():
            status, error = "cancelled", "Cancellation requested before the next processing node"
        if status != "running":
            records.append(NodeRun(node.id, "skipped", error=error))
            continue
        start = _time()
        algorithms = select_algorithms(node.operation) if select_algorithms else OPERATIONS[node.operation].algorithms
        source_paths = {port: paths[ref] for port, ref in node.inputs}
        port_fingerprints = {port: fingerprints[ref] for port, ref in node.inputs}
        kind = output_kind(node, kinds)
        path = run_dir / (node.id + OUTPUT_SUFFIXES[kind])
        if statistics is not None and node.operation in report_operations:
            name = path.name
            if node.operation == "summarize_area":
                name = node.id + "_area_statistics.json" if multiple_area_reports else "area_statistics.json"
            path = statistics / name
        key = node_cache_key(node.operation, algorithm_version="|".join(algorithms),
                             registry_version=registry_version_for(node.operation),
                             parameters=dict(node.parameters), inputs=port_fingerprints,
                             work_crs=workflow.working_crs, environment=environment)
        can_cache = cache is not None and node.operation != "ndvi_statistics" and not (
            validator is not None and node.operation == "validate_suitability"
        )
        validation_report = None
        reused = None
        cache_warning = None
        artifact = None
        records.append(NodeRun(node.id, "running", start, algorithms=algorithms,
                               input_fingerprints=port_fingerprints, cache_key=key))
        write_manifest()
        try:
            if can_cache:
                try:
                    reused = cache.restore(key, path, expected_kind=kind)
                except (OSError, ValueError) as exc:
                    cache_warning = f"Restore skipped: {exc}"
            if reused is None:
                if validator is not None and node.operation == "validate_suitability":
                    validator(node, source_paths, path)
                performed = backend.execute(node, source_paths, path)
                if performed:
                    algorithms = performed
            artifact = _artifact(path, kind)
            if node.operation in ("validate_suitability", "ndvi_statistics"):
                validation_report = _validation_artifact(path, node.operation)
            if reused is not None and reused.sha256 != artifact.sha256:
                raise RuntimeError("Restored artifact changed before acceptance")
            if can_cache and reused is None:
                try:
                    cache.store(key, path, kind=kind, run_id=run_id, node_id=node.id,
                                expected_sha256=artifact.sha256)
                except (OSError, ValueError) as exc:
                    cache_warning = f"Cache write skipped: {exc}"
            ref = InputRef("node", node.id)
            paths[ref] = artifact.path
            kinds[ref] = kind
            fingerprints[ref] = _hash({"computation": key, "content": artifact.sha256})
            records[-1] = NodeRun(
                node.id, "reused" if reused else "succeeded", start, _time(), artifact, algorithms,
                input_fingerprints=port_fingerprints, cache_key=key,
                reused_from_run_id=reused.run_id if reused else None,
                reused_from_node_id=reused.node_id if reused else None,
                cache_warning=cache_warning, validation_report=validation_report,
            )
        except Exception as exc:
            error = f"{node.id}: {exc}"
            status = "failed"
            if node.operation == "validate_suitability" and validation_report is None:
                try:
                    validation_report = _validation_artifact(path, node.operation)
                except (OSError, RuntimeError):
                    pass
            records[-1] = NodeRun(node.id, "failed", start, _time(), algorithms=algorithms, error=str(exc),
                                  input_fingerprints=port_fingerprints, cache_key=key, cache_warning=cache_warning,
                                  validation_report=validation_report)
        write_manifest()

    if status == "running":
        try:
            for index, dataset in enumerate(workflow.datasets):
                source = check_source(dataset, source_root)
                previous = source_fingerprints[dataset.id]
                if source != previous["path"] or sha256_file(source) != previous["sha256"]:
                    raise RuntimeError(f"Source changed during execution: {dataset.id}")
            if cancel is not None and cancel():
                status, error = "cancelled", "Cancellation requested before accepting the run"
            else:
                accepted = {record.node_id: record.artifact for record in records}
                outputs = {node_id: accepted[node_id] for node_id in workflow.outputs}
                status = "succeeded"
        except (OSError, RuntimeError, ValueError) as exc:
            status, error = "failed", str(exc)
    write_manifest()
    return RunResult(run_id, status, tuple(records), outputs, manifest, error)


