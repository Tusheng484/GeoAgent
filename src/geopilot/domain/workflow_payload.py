"""Versioned JSON-compatible representation of a workflow."""

from collections.abc import Mapping
from dataclasses import asdict
import json
from pathlib import Path

from geopilot.domain.workflow import Dataset, InputRef, Node, Workflow


SCHEMA_VERSION = 1


def workflow_record(workflow: Workflow) -> dict:
    data = asdict(workflow)
    for dataset in data["datasets"]:
        if dataset["expected_sha256"] is None:
            del dataset["expected_sha256"]
    return data


def workflow_payload(workflow: Workflow) -> dict:
    return json.loads(json.dumps(
        {"schema_version": SCHEMA_VERSION, **workflow_record(workflow)}, default=str, allow_nan=False,
    ))


def workflow_from_payload(payload: Mapping[str, object]) -> Workflow:
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("Unsupported workflow snapshot schema")
    datasets = tuple(Dataset(**{
        **item, "path": Path(item["path"]) if item["path"] is not None else None,
        "fields": tuple(item["fields"]),
    }) for item in payload["datasets"])
    nodes = tuple(Node(
        item["id"], item["operation"], tuple((port, InputRef(**ref)) for port, ref in item["inputs"]),
        tuple((name, tuple(value) if isinstance(value, list) else value) for name, value in item["parameters"]),
    ) for item in payload["nodes"])
    workflow = Workflow(
        datasets, nodes, tuple(payload["outputs"]), payload["working_crs"],
        Path(payload["source_root"]) if payload["source_root"] is not None else None,
    )
    workflow.topological_order()
    return workflow
