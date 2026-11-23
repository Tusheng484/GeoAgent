"""Run and journal an explicitly selected workflow revision."""

from collections.abc import Callable
from dataclasses import asdict
import json
from pathlib import Path

from geopilot.agent.revision import analyze_revision
from geopilot.domain.workflow import Workflow
from geopilot.domain.workflow_payload import workflow_from_payload, workflow_payload
from geopilot.execution.cache import NodeCache, sha256_file
from geopilot.execution.scheduler import Artifact, Validator, run_workflow
from geopilot.storage.revisions import RevisionStore, WorkflowRevision
from geopilot.tools.processing import ProcessingBackend


def _read_object(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object in {path.name}")
    return data


def _verify_run_file(path: Path, run_dir: Path) -> None:
    if not path.is_file() or path.parent != run_dir or path.resolve() != path:
        raise ValueError(f"Missing or unsafe run file: {path.name}")


def _verify_artifact(artifact: Artifact, run_dir: Path) -> None:
    _verify_run_file(artifact.path, run_dir)
    if artifact.path.stat().st_size != artifact.size or sha256_file(artifact.path) != artifact.sha256:
        raise ValueError(f"Artifact checksum mismatch: {artifact.path.name}")


def execute_revision(
    workflow: Workflow, workspace: Path, *,
    task_id: str, revision_id: str, store: RevisionStore, parent_revision_id: str | None = None,
    backend: ProcessingBackend | None = None, cache: NodeCache | None = None,
    validator: Validator | None = None, cancel: Callable[[], bool] | None = None, activate: bool = False,
) -> WorkflowRevision:
    """Execute into a fresh scheduler run directory and append immutable metadata.

    The caller supplies stable source snapshots. Activation is explicit and
    requires the expected verified outputs and every suitability report to pass.
    """
    if any(not isinstance(value, str) or not value.strip() for value in (task_id, revision_id)):
        raise ValueError("Task and revision IDs are required")
    if store.get(task_id, revision_id) is not None:
        raise ValueError(f"Revision {revision_id!r} is already recorded in this task")
    plan = workflow_payload(workflow)
    parent = None
    impact = {}
    if parent_revision_id is not None:
        parent = store.get(task_id, parent_revision_id)
        if parent is None:
            raise ValueError(f"Parent revision {parent_revision_id!r} does not exist in task {task_id!r}")
        impact = asdict(analyze_revision(workflow_from_payload(parent.workflow), workflow))

    workspace = workspace.resolve()
    result = run_workflow(workflow, workspace, backend=backend, cache=cache, validator=validator, cancel=cancel)
    status, error = result.status, result.error
    run_dir = workspace / "runs" / result.run_id
    manifest = {}
    input_snapshot = {}
    fingerprints = {}
    quality_report = {}
    try:
        if result.manifest != run_dir / "run.json":
            raise ValueError("Scheduler did not return the exact run manifest path")
        _verify_run_file(result.manifest, run_dir)
        manifest = _read_object(result.manifest)
        if manifest.get("schema_version") != 1 or (manifest.get("run_id"), manifest.get("status")) != (
            result.run_id, result.status,
        ):
            raise ValueError("Run manifest identity, schema or status does not match the result")
        input_snapshot = manifest["source_fingerprints"]
        fingerprints = {name: entry["fingerprint"] for name, entry in input_snapshot.items()}
        if parent is not None:
            impact["changed_inputs"] = sorted(
                name for name in parent.input_fingerprints.keys() & fingerprints.keys()
                if parent.input_fingerprints[name] != fingerprints[name]
            )

        expected_checks = {node.id for node in workflow.nodes if node.operation == "validate_suitability"}
        reports = {}
        for node in result.nodes:
            if node.node_id not in expected_checks or node.validation_report is None:
                continue
            _verify_artifact(node.validation_report, run_dir)
            reports[node.node_id] = _read_object(node.validation_report.path)
        passed = bool(expected_checks) and reports.keys() == expected_checks and all(
            report.get("passed") is True for report in reports.values()
        )
        if reports:
            quality_report = {"passed": passed, "reports": reports}
        if status == "succeeded":
            if result.outputs.keys() != set(workflow.outputs):
                raise ValueError("Run did not produce every declared output")
            for name, artifact in result.outputs.items():
                _verify_artifact(artifact, run_dir)
                entry = manifest["outputs"][name]
                if entry != {**asdict(artifact), "path": str(artifact.path)}:
                    raise ValueError(f"Output {name!r} does not match the run manifest")
            if (reports or activate) and not passed:
                raise ValueError("The required suitability validation reports did not all pass")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        if status == "succeeded":
            status, error = "failed", f"Finalizing revision: {exc}"

    return store.record(WorkflowRevision(
        task_id=task_id, revision_id=revision_id, parent_revision_id=parent_revision_id, workflow=plan,
        input_snapshot=input_snapshot, input_fingerprints=fingerprints, run_id=result.run_id, status=status,
        run_manifest=manifest, impact=impact, quality_report=quality_report, error=error,
    ), activate=activate and status == "succeeded")
