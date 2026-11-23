"""Decode local structured NDVI intent into a deterministic GeoPilot DAG."""

from dataclasses import dataclass

from geopilot.agent.planner import PlanningError, ProjectContext, _decode
from geopilot.domain.workflow import InputRef, Node, Workflow
from geopilot.tools.registry import ndvi_threshold, raster_band
from geopilot.validation.preflight import validate_workflow


@dataclass(frozen=True)
class SpectralBinding:
    dataset_id: str
    red_band: int
    nir_band: int


@dataclass(frozen=True)
class NdviChangeIntent:
    scene_a: SpectralBinding
    scene_b: SpectralBinding
    threshold: float


def _validate_binding(binding: SpectralBinding, role: str) -> None:
    if (
        not isinstance(binding, SpectralBinding)
        or not isinstance(binding.dataset_id, str) or not binding.dataset_id.strip() or len(binding.dataset_id) > 128
        or not raster_band(binding.red_band) or not raster_band(binding.nir_band)
        or binding.red_band == binding.nir_band
    ):
        raise PlanningError(f"{role}: provide an exact dataset ID and two distinct positive red/NIR band indices")


def _validate_intent(intent: NdviChangeIntent) -> None:
    _validate_binding(intent.scene_a, "scene_a")
    _validate_binding(intent.scene_b, "scene_b")
    if intent.scene_a.dataset_id == intent.scene_b.dataset_id:
        raise PlanningError("Scene A and B must bind different datasets")
    if not ndvi_threshold(intent.threshold):
        raise PlanningError("NDVI threshold must be finite and in (0, 2]")


def decode_ndvi_change_intent(payload: str) -> NdviChangeIntent:
    source = _decode(payload, 8192)
    if source.keys() != {"task", "scene_a", "scene_b", "threshold"} or source["task"] != "ndvi_change":
        raise PlanningError("Expected ndvi_change with scene_a, scene_b and threshold; no paths or tool IDs")
    bindings = []
    for role in ("scene_a", "scene_b"):
        item = source[role]
        if not isinstance(item, dict) or item.keys() != {"dataset_id", "red_band", "nir_band"}:
            raise PlanningError(f"{role}: expected dataset_id, red_band and nir_band only")
        bindings.append(SpectralBinding(**item))
    intent = NdviChangeIntent(*bindings, threshold=source["threshold"])
    _validate_intent(intent)
    return intent


def plan_ndvi_change(intent: NdviChangeIntent, context: ProjectContext) -> Workflow:
    _validate_intent(intent)
    ids = {dataset.id: dataset for dataset in context.datasets}
    if len(ids) != len(context.datasets):
        raise PlanningError("Project datasets have duplicate IDs")
    scenes = []
    nodes = []
    for role, node_id, request in (("scene_a", "ndvi_a", intent.scene_a), ("scene_b", "ndvi_b", intent.scene_b)):
        selected = ids.get(request.dataset_id)
        if selected is None:
            raise PlanningError(f"{role}: dataset {request.dataset_id!r} is absent from the source context")
        if selected.role != role or selected.geometry != "raster":
            raise PlanningError(f"{role}: exact binding must point to a raster with this role")
        scenes.append(selected)
        nodes.append(Node(
            node_id, "ndvi", (("scene", InputRef("dataset", selected.id)),),
            (("red_band", request.red_band), ("nir_band", request.nir_band)),
        ))
    a, b, delta, classes = (InputRef("node", name) for name in ("ndvi_a", "ndvi_b", "ndvi_delta", "ndvi_classes"))
    nodes.extend((
        Node(delta.id, "ndvi_difference", (("a", a), ("b", b))),
        Node(classes.id, "ndvi_threshold", (("delta", delta),), (("threshold", intent.threshold),)),
        Node("ndvi_statistics", "ndvi_statistics",
             (("a", a), ("b", b), ("delta", delta), ("classes", classes)), (("threshold", intent.threshold),)),
    ))
    result = Workflow(tuple(scenes), tuple(nodes), tuple(node.id for node in nodes),
                      context.working_crs, context.source_root.resolve())
    try:
        validate_workflow(result)
    except ValueError as error:
        raise PlanningError(str(error)) from error
    return result
