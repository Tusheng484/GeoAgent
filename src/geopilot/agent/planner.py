"""Decode a narrow model-response contract; compile a deterministic suitability DAG."""

from dataclasses import dataclass
import json
from pathlib import Path

from geopilot.domain.workflow import Dataset, InputRef, Node, Workflow
from geopilot.tools.registry import classification_field, classification_values, number
from geopilot.validation.preflight import check_source, metric_crs_syntax, validate_workflow

ROLES = {"study_area": "polygon", "roads": "line", "dem": "raster", "built_up": "polygon"}
LABELS = {"study_area": "study area", "roads": "main roads", "dem": "DEM", "built_up": "existing development"}
REQUIRED = {"task", "slope_max_degrees_exclusive", "roads_within_m", "road_class_field",
            "primary_road_classes", "exclude_existing_development"}


class PlanningError(ValueError):
    pass


@dataclass(frozen=True)
class SuitabilityIntent:
    slope_max_degrees_exclusive: float
    roads_within_m: float
    road_class_field: str
    primary_road_classes: tuple[str, ...]
    exclude_existing_development: bool = True
    bindings: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ProjectContext:
    datasets: tuple[Dataset, ...]
    working_crs: str
    source_root: Path


def _unique_object(items):
    result = {}
    for key, value in items:
        if key in result:
            raise PlanningError(f"Duplicate JSON field: {key}")
        result[key] = value
    return result


def _decode(payload: str, limit: int) -> dict:
    if type(payload) is not str or len(payload) > limit:
        raise PlanningError(f"Expected JSON text up to {limit} characters")
    try:
        parsed = json.loads(payload, object_pairs_hook=_unique_object)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise PlanningError("Invalid JSON object") from exc
    if not isinstance(parsed, dict):
        raise PlanningError("Expected a JSON object")
    return parsed


def _validate_intent(intent: SuitabilityIntent) -> dict[str, str]:
    if not number(intent.slope_max_degrees_exclusive, 0, 90):
        raise PlanningError("slope_max_degrees_exclusive must be finite and in (0, 90]")
    if not number(intent.roads_within_m, 0, 100_000):
        raise PlanningError("roads_within_m must be finite and in (0, 100000]")
    if not classification_field(intent.road_class_field) or not classification_values(intent.primary_road_classes):
        raise PlanningError("A valid road_class_field and nonempty primary_road_classes are required")
    if intent.exclude_existing_development is not True:
        raise PlanningError("M1 requires exclude_existing_development=true")
    try:
        bindings = dict(intent.bindings)
    except (ValueError, TypeError) as exc:
        raise PlanningError("Invalid layer bindings") from exc
    if len(bindings) != len(intent.bindings) or not set(bindings) <= ROLES.keys() or not all(
        type(value) is str and 0 < len(value) <= 128 for value in bindings.values()
    ):
        raise PlanningError("bindings must map supported roles to exact dataset IDs")
    return bindings


def decode_suitability_intent(payload: str) -> SuitabilityIntent:
    value = _decode(payload, 8192)
    if not REQUIRED <= value.keys() or value.keys() - REQUIRED - {"bindings"} or value["task"] != "suitability":
        raise PlanningError("Expected the suitability intent fields; arbitrary tools, expressions and paths are unsupported")
    classes = value["primary_road_classes"]
    bindings = value.get("bindings", {})
    if type(classes) is not list or type(bindings) is not dict:
        raise PlanningError("primary_road_classes must be a list and bindings an object")
    intent = SuitabilityIntent(
        value["slope_max_degrees_exclusive"], value["roads_within_m"],
        value["road_class_field"], tuple(classes), value["exclude_existing_development"],
        tuple(sorted(bindings.items())),
    )
    _validate_intent(intent)
    return intent


def load_project_context(path: Path) -> ProjectContext:
    """Read user-owned assets metadata. The model does not supply paths or CRS."""
    path = path.resolve(strict=True)
    value = _decode(path.read_text(encoding="utf-8-sig"), 65_536)
    if value.keys() != {"working_crs", "datasets"} or type(value["datasets"]) is not list:
        raise PlanningError("Context requires working_crs and datasets")
    datasets = []
    required = {"id", "geometry", "version", "path", "crs", "role"}
    allowed = required | {"fields", "vertical_unit", "nodata"}
    for item in value["datasets"]:
        if type(item) is not dict or not required <= item.keys() or not item.keys() <= allowed:
            raise PlanningError("Invalid dataset metadata fields")
        fields = item.get("fields", [])
        if not all(type(item[key]) is str and item[key] for key in required) or not (
            type(fields) is list and all(type(field) is str for field in fields)
        ):
            raise PlanningError("Invalid dataset fields or values")
        relative = Path(item["path"])
        if relative.is_absolute() or relative.anchor or ".." in relative.parts:
            raise PlanningError("Context paths must be relative to the source root")
        datasets.append(Dataset(item["id"], item["geometry"], item["version"], path.parent / relative,
                                item["crs"], item["role"], tuple(fields), item.get("vertical_unit"),
                                item.get("nodata")))
    return ProjectContext(tuple(datasets), value["working_crs"], path.parent)


def plan_suitability(intent: SuitabilityIntent, context: ProjectContext) -> Workflow:
    bindings = _validate_intent(intent)
    if not metric_crs_syntax(context.working_crs):
        raise PlanningError("Set a suitable local projected metre CRS by EPSG identifier")
    if len({item.id for item in context.datasets}) != len(context.datasets):
        raise PlanningError("Project datasets have duplicate IDs")
    selected = {}
    for role, geometry in ROLES.items():
        identifier = bindings.get(role)
        matches = [
            item for item in context.datasets
            if (item.id == identifier if identifier else item.role == role)
        ]
        if not matches:
            detail = f" (requested dataset {identifier!r})" if identifier else ""
            raise PlanningError(f"{role}: missing {LABELS[role]} layer{detail}; bind an existing {geometry} dataset")
        if len(matches) != 1:
            names = ", ".join(sorted(item.id for item in matches))
            raise PlanningError(f"{role}: ambiguous {LABELS[role]} layers ({names}); choose an exact dataset ID")
        dataset = matches[0]
        if dataset.geometry != geometry:
            raise PlanningError(f"{role}: {dataset.id!r} must be {geometry}, received {dataset.geometry!r}")
        try:
            check_source(dataset, context.source_root)
        except ValueError as exc:
            raise PlanningError(str(exc)) from exc
        if not metric_crs_syntax(dataset.crs):
            raise PlanningError(f"{role}: unknown source CRS on {dataset.id!r}; set its EPSG before planning")
        selected[role] = dataset
    if len({item.id for item in selected.values()}) != len(selected):
        raise PlanningError("Distinct layer bindings are required")
    if intent.road_class_field not in selected["roads"].fields:
        raise PlanningError(f"roads: classification field {intent.road_class_field!r} is missing")
    if selected["dem"].crs != context.working_crs:
        raise PlanningError("dem: align the DEM to the projected metre working CRS before executing")

    refs = {}
    nodes = []
    def ref(node_id: str) -> InputRef:
        return InputRef("node", node_id)

    for role, dataset in selected.items():
        source = InputRef("dataset", dataset.id)
        if dataset.crs != context.working_crs:
            node_id = f"project_{role}"
            nodes.append(Node(node_id, "reproject", (("input", source),),
                              (("target_crs", context.working_crs),)))
            source = ref(node_id)
        refs[role] = source
    study, roads, dem, built_up = (refs[role] for role in ROLES)
    nodes.extend((
        Node("major_roads", "select_major_roads", (("input", roads),),
             (("class_field", intent.road_class_field), ("classes", tuple(sorted(intent.primary_road_classes))))),
        Node("road_buffer", "buffer", (("input", ref("major_roads")),), (("distance_m", intent.roads_within_m),)),
        Node("slope", "slope", (("input", dem),)),
        Node("gentle_slope", "slope_mask_to_polygons", (("input", ref("slope")), ("source_dem", dem)),
             (("max_degrees_exclusive", intent.slope_max_degrees_exclusive),)),
        Node("road_slope_overlap", "intersection", (("input", ref("gentle_slope")), ("overlay", ref("road_buffer")))),
        Node("clip_to_study", "clip", (("input", ref("road_slope_overlap")), ("overlay", study))),
        Node("base_candidates", "difference", (("input", ref("clip_to_study")), ("overlay", built_up))),
        Node("validate_candidates", "validate_suitability",
             (("candidate", ref("base_candidates")), ("study_area", study), ("roads", ref("road_buffer")),
              ("slope_mask", ref("gentle_slope")), ("built_up", built_up))),
        Node("area_summary", "summarize_area", (("input", ref("validate_candidates")),), (("descending", False),)),
    ))
    workflow = Workflow(tuple(selected.values()), tuple(nodes), ("validate_candidates", "area_summary"),
                        context.working_crs, context.source_root.resolve())
    try:
        validate_workflow(workflow)
    except ValueError as exc:
        raise PlanningError(str(exc)) from exc
    return workflow

