"""Local structured NDVI and B-minus-A CLI, backed by the shared DAG runner."""

from dataclasses import asdict
import json
from pathlib import Path
import sys

from geopilot.agent.planner import load_project_context
from geopilot.agent.remote_sensing_plan import decode_ndvi_change_intent, plan_ndvi_change
from geopilot.domain.workflow_payload import workflow_payload
from geopilot.execution.cache import NodeCache
from geopilot.execution.scheduler import run_workflow
from geopilot.tools.processing import ProcessingBackend


def register(commands) -> None:
    command = commands.add_parser("remote-sensing", help="Plan or run NDVI change on local co-registered GeoTIFFs")
    modes = command.add_subparsers(dest="remote_sensing_command", required=True)
    preview = modes.add_parser("plan", help="Validate bindings and preview the deterministic NDVI DAG")
    execute = modes.add_parser("run", help="Run NDVI A/B, signed B−A, classes and quality statistics")
    for parser in (preview, execute):
        parser.add_argument("--context", required=True, type=Path, help="Local GeoTIFF metadata with scene_a and scene_b roles")
        parser.add_argument("--intent", required=True, type=Path, help="ndvi_change JSON with exact dataset and 1-based red/NIR bands")
    execute.add_argument("--workspace", required=True, type=Path, help="New output workspace separate from source data")
    execute.add_argument("--qgis-root", type=Path, help="Local Windows QGIS LTR installation root")
    execute.add_argument("--timeout-seconds", type=float, default=120)
    execute.add_argument("--cache", action="store_true", help="Reuse verified raster artifacts; rerun quality checks")


def run(args) -> int:
    try:
        intent = decode_ndvi_change_intent(args.intent.read_text(encoding="utf-8-sig"))
        workflow = plan_ndvi_change(intent, load_project_context(args.context))
        identity = {"analysis": "ndvi_change", "difference": "B_minus_A", "threshold": intent.threshold}
        if args.remote_sensing_command == "plan":
            _print({**identity, "mode": "plan", "workflow": workflow_payload(workflow),
                    "execution_order": [node.id for node in workflow.topological_order()]})
            return 0
        result = run_workflow(
            workflow, args.workspace, backend=ProcessingBackend(args.qgis_root, timeout_seconds=args.timeout_seconds),
            cache=NodeCache(args.workspace / "cache") if args.cache else None,
        )
        report = next((node.validation_report for node in result.nodes if node.node_id == "ndvi_statistics"), None)
        _print({
            **identity, "status": result.status, "run_id": result.run_id, "error": result.error,
            "manifest": str(result.manifest), "outputs": {name: asdict(artifact) for name, artifact in result.outputs.items()},
            "quality_report": asdict(report) if report is not None else None,
        })
        return int(result.status != "succeeded")
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Remote-sensing task failed: {error}", file=sys.stderr)
        return 1


def _print(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False, default=str))
