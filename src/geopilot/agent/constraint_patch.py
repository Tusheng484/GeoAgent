"""Apply typed suitability edits to an explicitly selected parent plan."""

from dataclasses import dataclass, replace

from geopilot.agent.planner import ProjectContext
from geopilot.domain.workflow import InputRef, Node, Workflow
from geopilot.domain.workflow_payload import workflow_from_payload
from geopilot.storage.revisions import WorkflowRevision
from geopilot.tools.registry import number
from geopilot.validation.preflight import validate_workflow


class ConstraintPatchError(ValueError):
    pass


@dataclass(frozen=True)
class RiverExclusion:
    """Coverage must be verified through the study area plus the buffer margin.

    Line datasets measure distance from the centreline. A polygon buffer
    includes the entire mapped water surface and the stated outward margin.
    """

    dataset_id: str
    distance_m: float = 100
    coverage_confirmed: bool = False


@dataclass(frozen=True)
class ConstraintPatch:
    river: RiverExclusion | None = None
    remove_river: bool = False
    roads_within_m: float | None = None
    sort_area_descending: bool | None = None
    slope_max_degrees_exclusive: float | None = None


def _ref(node: str) -> InputRef:
    return InputRef("node", node)


def revise_workflow(
    parent: WorkflowRevision | Workflow, patch: ConstraintPatch, *, context: ProjectContext | None = None,
) -> Workflow:
    """Apply a cumulative patch without editing the parent or its source assets."""
    workflow = workflow_from_payload(parent.workflow) if isinstance(parent, WorkflowRevision) else parent
    if type(patch.remove_river) is not bool or (patch.river is not None and patch.remove_river):
        raise ConstraintPatchError("Choose either an explicit river exclusion or its removal")
    if patch.roads_within_m is not None and not number(patch.roads_within_m, 0, 100_000):
        raise ConstraintPatchError("roads_within_m must be finite and in (0, 100000]")
    if patch.slope_max_degrees_exclusive is not None and not number(patch.slope_max_degrees_exclusive, 0, 90):
        raise ConstraintPatchError("slope_max_degrees_exclusive must be finite and in (0, 90]")
    if patch.sort_area_descending is not None and type(patch.sort_area_descending) is not bool:
        raise ConstraintPatchError("sort_area_descending must be boolean")
    expected = {
        "road_buffer": "buffer", "base_candidates": "difference",
        "validate_candidates": "validate_suitability", "area_summary": "summarize_area",
    }
    if patch.slope_max_degrees_exclusive is not None:
        expected["gentle_slope"] = "slope_mask_to_polygons"
    original = {node.id: node for node in workflow.nodes}
    if any(node_id not in original or original[node_id].operation != operation for node_id, operation in expected.items()):
        raise ConstraintPatchError("The selected parent is not a supported suitability workflow")
    # Historical input files may no longer exist. An explicit removal or
    # rebind should be able to repair that, so validate only the new sources.
    workflow.topological_order()

    datasets = list(workflow.datasets)
    nodes = list(workflow.nodes)
    if patch.river is not None or patch.remove_river:
        branch_ids = {"project_rivers", "river_buffer", "exclude_rivers"}
        river_nodes = [node for node in nodes if node.id in branch_ids]
        if patch.remove_river and not river_nodes:
            raise ConstraintPatchError("The selected parent has no river exclusion to remove")
        river_dataset_ids = {ref.id for node in river_nodes for _, ref in node.inputs if ref.kind == "dataset"}
        nodes = [node for node in nodes if node.id not in branch_ids]
        remaining_dataset_ids = {ref.id for node in nodes for _, ref in node.inputs if ref.kind == "dataset"}
        datasets = [item for item in datasets if item.id not in river_dataset_ids - remaining_dataset_ids]
        base = _ref("base_candidates")
        validation_index = next(index for index, node in enumerate(nodes) if node.id == "validate_candidates")
        validation_node = nodes[validation_index]
        inputs = {
            name: (base if name == "candidate" else ref)
            for name, ref in validation_node.inputs if name not in {"river_exclusion", "base"}
        }
        new_nodes = []
        if patch.river is not None:
            river = patch.river
            if not isinstance(river, RiverExclusion) or type(river.dataset_id) is not str or not river.dataset_id:
                raise ConstraintPatchError("Select an exact river dataset ID")
            if not number(river.distance_m, 0, 100_000):
                raise ConstraintPatchError("River exclusion distance must be finite and in (0, 100000]")
            if river.coverage_confirmed is not True:
                raise ConstraintPatchError("Confirm river coverage through the study area plus the exclusion margin")
            if (
                context is None or context.working_crs != workflow.working_crs
                or context.source_root.resolve() != workflow.source_root.resolve()
            ):
                raise ConstraintPatchError("Provide the selected parent's project context with matching source root and CRS")
            matches = [item for item in context.datasets if item.id == river.dataset_id]
            if len(matches) != 1:
                raise ConstraintPatchError(f"River binding {river.dataset_id!r} must match exactly one dataset")
            dataset = matches[0]
            if dataset.role not in {"river", "rivers"} or dataset.geometry not in {"line", "polygon"}:
                raise ConstraintPatchError("Confirmed river layer must have the river role and line or polygon geometry")
            if any(item.id == dataset.id for item in datasets):
                raise ConstraintPatchError("River layer cannot replace a dataset used by another constraint")
            datasets.append(dataset)
            source = InputRef("dataset", dataset.id)
            if dataset.crs != workflow.working_crs:
                new_nodes.append(Node(
                    "project_rivers", "reproject", (("input", source),), (("target_crs", workflow.working_crs),),
                ))
                source = _ref("project_rivers")
            river_buffer = _ref("river_buffer")
            excluded = _ref("exclude_rivers")
            new_nodes.extend((
                Node(river_buffer.id, "buffer", (("input", source),), (("distance_m", river.distance_m),)),
                Node(excluded.id, "difference", (("input", base), ("overlay", river_buffer))),
            ))
            inputs.update(candidate=excluded, river_exclusion=river_buffer, base=base)
        nodes[validation_index:validation_index + 1] = [*new_nodes, replace(validation_node, inputs=tuple(inputs.items()))]

    updates = {
        "road_buffer": ("distance_m", patch.roads_within_m),
        "gentle_slope": ("max_degrees_exclusive", patch.slope_max_degrees_exclusive),
        "area_summary": ("descending", patch.sort_area_descending),
    }
    updated = []
    for node in nodes:
        if node.id in updates and (update := updates[node.id])[1] is not None:
            parameters = dict(node.parameters)
            parameters[update[0]] = update[1]
            node = replace(node, parameters=tuple(parameters.items()))
        updated.append(node)
    revised = replace(workflow, datasets=tuple(datasets), nodes=tuple(updated))
    validate_workflow(revised)
    return revised
