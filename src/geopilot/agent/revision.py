from dataclasses import dataclass

from geopilot.domain.workflow import Workflow


@dataclass(frozen=True)
class RevisionImpact:
    added: tuple[str, ...]
    changed: tuple[str, ...]
    removed: tuple[str, ...]
    recompute: tuple[str, ...]
    reuse_candidates: tuple[str, ...]


def analyze_revision(previous: Workflow, current: Workflow) -> RevisionImpact:
    """Find structural invalidation and candidates for later cache verification."""
    previous_nodes = {node.id: node for node in previous.topological_order()}
    previous_datasets = {dataset.id: dataset for dataset in previous.datasets}
    current_datasets = {dataset.id: dataset for dataset in current.datasets}
    current_nodes = current.topological_order()
    added: list[str] = []
    changed: list[str] = []
    recompute: dict[str, None] = {}
    reuse_candidates: list[str] = []

    for node in current_nodes:
        old_node = previous_nodes.get(node.id)
        if old_node is None:
            added.append(node.id)
        elif (
            node.operation != old_node.operation
            or dict(node.inputs) != dict(old_node.inputs)
            or dict(node.parameters) != dict(old_node.parameters)
        ):
            changed.append(node.id)
        elif not any(
            ref.id in recompute
            if ref.kind == "node"
            else previous_datasets.get(ref.id) != current_datasets[ref.id]
            for _, ref in node.inputs
        ):
            reuse_candidates.append(node.id)
            continue
        recompute[node.id] = None

    current_ids = {node.id for node in current_nodes}
    return RevisionImpact(
        added=tuple(added),
        changed=tuple(changed),
        removed=tuple(node_id for node_id in previous_nodes if node_id not in current_ids),
        recompute=tuple(recompute),
        reuse_candidates=tuple(reuse_candidates),
    )
