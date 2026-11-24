from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


@dataclass(frozen=True)
class Dataset:
    id: str
    geometry: Literal["point", "line", "polygon", "raster"]
    version: str
    path: Path | None = None
    crs: str | None = None
    role: str | None = None
    fields: tuple[str, ...] = ()
    vertical_unit: str | None = None
    nodata: int | float | None = None
    expected_sha256: str | None = None


@dataclass(frozen=True)
class InputRef:
    kind: Literal["dataset", "node"]
    id: str


@dataclass(frozen=True)
class Node:
    id: str
    operation: str
    inputs: tuple[tuple[str, InputRef], ...]
    parameters: tuple[tuple[str, str | int | float | bool | tuple[str, ...]], ...] = ()


@dataclass(frozen=True)
class Workflow:
    datasets: tuple[Dataset, ...]
    nodes: tuple[Node, ...]
    outputs: tuple[str, ...]
    working_crs: str | None = None
    source_root: Path | None = None

    def topological_order(self) -> tuple[Node, ...]:
        datasets = {dataset.id for dataset in self.datasets}
        nodes = {node.id: node for node in self.nodes}
        if len(datasets) != len(self.datasets):
            raise ValueError("Duplicate dataset IDs")
        if len(nodes) != len(self.nodes):
            raise ValueError("Duplicate node IDs")
        if not self.outputs or len(set(self.outputs)) != len(self.outputs) or not set(self.outputs) <= nodes.keys():
            raise ValueError("Workflow outputs must reference existing nodes")

        children: dict[str, list[str]] = {node_id: [] for node_id in nodes}
        in_degree: dict[str, int] = {}
        for node in self.nodes:
            if len(dict(node.inputs)) != len(node.inputs):
                raise ValueError(f"Duplicate input ports on {node.id}")
            if len(dict(node.parameters)) != len(node.parameters):
                raise ValueError(f"Duplicate parameters on {node.id}")
            parents: set[str] = set()
            for _, ref in node.inputs:
                if ref.kind == "dataset" and ref.id in datasets:
                    continue
                if ref.kind == "node" and ref.id in nodes:
                    parents.add(ref.id)
                    continue
                raise ValueError(f"Unknown {ref.kind} reference {ref.id!r} on {node.id}")
            in_degree[node.id] = len(parents)
            for parent in parents:
                children[parent].append(node.id)

        ready = deque(node_id for node_id, count in in_degree.items() if count == 0)
        ordered: list[Node] = []
        while ready:
            node_id = ready.popleft()
            ordered.append(nodes[node_id])
            for child in children[node_id]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    ready.append(child)

        if len(ordered) != len(nodes):
            raise ValueError("Workflow contains a dependency cycle")
        return tuple(ordered)

