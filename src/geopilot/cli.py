import argparse
import asyncio
from dataclasses import asdict
import json
from pathlib import Path
import sys

from geopilot.agent.demo import suitability_demo
from geopilot.agent.revision import analyze_revision
from geopilot import __version__, imagery_cli, remote_sensing_cli, revision_cli, web
from geopilot.tools.desktop_mcp import check_desktop_socket, open_desktop


async def desktop_context(server: str) -> dict:
    async with open_desktop((server,)) as desktop:
        project = await desktop.inspect_project()
        layers = await desktop.list_layers()
    return {"project": asdict(project), "layers": [asdict(layer) for layer in layers]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="geopilot", description="Inspect GeoPilot workflows")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="Preview the three suitability workflow revisions")
    demo.add_argument("--json", action="store_true", help="Emit plans and revision impacts as JSON")
    desktop = commands.add_parser("desktop", help="Read an open QGIS project and its layer metadata")
    desktop.add_argument("--server", default="qgis-mcp-server", help="QGIS MCP server executable")
    for command, help_text in (("plan", "Preview a suitability DAG from local structured intent"),
                               ("run", "Run and validate a suitability plan in QGIS Processing")):
        suitability = commands.add_parser(command, help=help_text)
        suitability.add_argument("--context", type=Path, required=True, help="User-provided source context JSON")
        suitability.add_argument("--intent", type=Path, required=True, help="Local structured intent JSON")
        if command == "run":
            suitability.add_argument("--qgis-root", type=Path, help="Windows QGIS LTR installation root")
            suitability.add_argument("--workspace", type=Path, required=True, help="Local output workspace")
            suitability.add_argument("--tolerance-m2", type=float, required=True, help="Absolute QA area tolerance")
            suitability.add_argument("--tolerance-source", required=True, help="Explanation for the area tolerance")
            suitability.add_argument("--timeout-seconds", type=float, default=120, help="Per-tool subprocess timeout")
            suitability.add_argument("--cache", action="store_true", help="Reuse verified local processing outputs")
    revision_cli.register(commands)
    remote_sensing_cli.register(commands)
    imagery_cli.register(commands)
    web.register(commands)
    args = parser.parse_args(argv)

    if args.command == "serve":
        return web.run(args)

    if args.command == "revision":
        return revision_cli.run(args)
    if args.command == "remote-sensing":
        return remote_sensing_cli.run(args)
    if args.command == "imagery":
        return imagery_cli.run(args)

    if args.command in {"plan", "run"}:
        return _suitability(args)

    if args.command == "desktop":
        failed = False
        try:
            check_desktop_socket()
            context = asyncio.run(desktop_context(args.server))
            print(json.dumps(context, ensure_ascii=False, indent=2))
        except* Exception as group:
            for error in _leaf_errors(group):
                print(f"QGIS desktop connection failed: {error}", file=sys.stderr)
            failed = True
        return int(failed)

    report = []
    previous = None
    for turn in suitability_demo():
        ordered = tuple(node.id for node in turn.workflow.topological_order())
        impact = analyze_revision(previous.workflow, turn.workflow) if previous else None
        report.append({
            "revision": turn.revision,
            "parent_revision": previous.revision if previous else None,
            "prompt": turn.prompt,
            "workflow": asdict(turn.workflow),
            "execution_order": ordered,
            "impact": asdict(impact) if impact else None,
        })
        previous = turn
        if not args.json:
            print(f"{turn.revision} {turn.prompt}")
            print("  Planned recompute: " + ", ".join(impact.recompute if impact else ordered))
            print("  Reuse candidates: " + (", ".join(impact.reuse_candidates) if impact else "—"))

    if args.json:
        print(json.dumps({"mode": "plan_preview", "revisions": report}, ensure_ascii=False, indent=2))
    return 0


def _suitability(args: argparse.Namespace) -> int:
    from geopilot.agent.planner import decode_suitability_intent, load_project_context, plan_suitability

    try:
        intent = decode_suitability_intent(args.intent.read_text(encoding="utf-8-sig"))
        plan = plan_suitability(intent, load_project_context(args.context))
        if args.command == "plan":
            payload = {"mode": "offline_structured_intent", "workflow": asdict(plan),
                       "execution_order": [node.id for node in plan.topological_order()]}
            print(json.dumps(payload, default=str, ensure_ascii=False, indent=2))
            return 0

        from geopilot.execution.cache import NodeCache
        from geopilot.execution.scheduler import run_workflow
        from geopilot.tools.processing import ProcessingBackend
        from geopilot.validation.result import AreaTolerance, make_suitability_validator

        tolerance = AreaTolerance(args.tolerance_m2, args.tolerance_source)
        backend = ProcessingBackend(args.qgis_root, timeout_seconds=args.timeout_seconds)
        validator = make_suitability_validator(working_epsg=int(plan.working_crs.removeprefix("EPSG:")),
                                              qgis_root=args.qgis_root, tolerance=tolerance,
                                              timeout_seconds=args.timeout_seconds)
        result = run_workflow(plan, args.workspace, backend=backend,
                              cache=NodeCache(args.workspace / "cache") if args.cache else None, validator=validator)
        payload = {"status": result.status, "run_id": result.run_id, "error": result.error,
                   "manifest": result.manifest,
                   "outputs": {name: asdict(artifact) for name, artifact in result.outputs.items()}}
        print(json.dumps(payload, default=str, ensure_ascii=False, indent=2))
        return int(result.status != "succeeded")
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Suitability {args.command} failed: {exc}", file=sys.stderr)
        return 1


def _leaf_errors(group: BaseExceptionGroup):
    for error in group.exceptions:
        if isinstance(error, BaseExceptionGroup):
            yield from _leaf_errors(error)
        else:
            yield error
