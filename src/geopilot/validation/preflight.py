"""Validate Workflow data/units, paths, and operation contracts before dispatch."""

from pathlib import Path
import re

from geopilot.domain.workflow import Dataset, InputRef, Node, Workflow
from geopilot.tools.registry import OPERATIONS, REMOTE_SENSING_OPERATIONS, SPECTRAL_ROLES, VECTOR, finite, output_kind

VECTOR_EXTENSIONS = frozenset({".geojson", ".gpkg"})
RASTER_EXTENSIONS = frozenset({".tif", ".tiff"})
RESERVED_NAMES = frozenset({"CON", "PRN", "AUX", "NUL"} |
                           {f"{prefix}{idx}" for prefix in ("LPT", "COM") for idx in range(1, 10)})


class PreflightError(ValueError):
    pass


def metric_crs_syntax(value: object) -> bool:
    return type(value) is str and re.fullmatch(r"EPSG:[1-9]\d{3,5}", value, flags=re.ASCII) is not None


def valid_node_id(identifier: str) -> bool:
    return (
        type(identifier) is str
        and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", identifier) is not None
        and identifier.upper() not in RESERVED_NAMES
    )


def check_source(dataset: Dataset, source_root: Path) -> Path:
    if not isinstance(source_root, Path) or not source_root.is_absolute():
        raise PreflightError("Source root must be an absolute local directory")
    if dataset.expected_sha256 is not None and (type(dataset.expected_sha256) is not str or
            not re.fullmatch(r"[a-f0-9]{64}", dataset.expected_sha256)):
        raise PreflightError(f"{dataset.id}: invalid expected source fingerprint")
    path = dataset.path
    if not isinstance(path, Path) or not path.is_absolute() or path.drive.startswith("\\\\"):
        raise PreflightError(f"{dataset.id}: expected an absolute local dataset path under the source root")
    if "|" in str(path) or "\x00" in str(path) or ":" in str(path.relative_to(path.anchor)):
        raise PreflightError(f"{dataset.id}: provider URI and alternate-data-stream paths are unsupported")
    resolved = path.resolve()
    if (
        not resolved.is_relative_to(source_root.resolve())
        or resolved.drive.startswith("\\\\") or "|" in str(resolved)
        or ":" in str(resolved.relative_to(resolved.anchor))
    ):
        raise PreflightError(f"{dataset.id}: path must stay inside the source root")
    suffixes = RASTER_EXTENSIONS if dataset.geometry == "raster" else VECTOR_EXTENSIONS
    if resolved.suffix.lower() not in suffixes or not resolved.is_file():
        raise PreflightError(f"{dataset.id}: missing file or unsupported format; expected {', '.join(sorted(suffixes))}")
    companions = [
        resolved.with_name(resolved.name + ext)
        for ext in ("-wal", "-shm", "-journal", ".aux.xml", ".ovr", ".msk")
    ]
    if dataset.geometry == "raster":
        companions.extend(resolved.with_suffix(ext) for ext in (".tfw", ".tifw", ".tiffw", ".wld", ".tab", ".prj", ".aux"))
    if any(path.exists() for path in companions):
        raise PreflightError(f"{dataset.id}: export a standalone snapshot without sidecars or active edits")
    return resolved


def _validate_raster_lineage(node, inputs, parameters, spectral_sources, emitted):
    """Keep analysis rasters typed even though all are file-backed TIFFs."""
    if node.operation == "ndvi":
        role = spectral_sources.get(inputs["scene"])
        if role not in SPECTRAL_ROLES or parameters["red_band"] == parameters["nir_band"]:
            raise PreflightError(f"{node.id}: NDVI needs a bound spectral scene and distinct red/NIR bands")
        return role
    if node.operation == "ndvi_difference":
        if (
            emitted.get(inputs["a"], (None,))[0] != "scene_a"
            or emitted.get(inputs["b"], (None,))[0] != "scene_b"
        ):
            raise PreflightError(f"{node.id}: NDVI difference must use NDVI from scene A then B (B minus A)")
        return "ndvi_delta"
    if node.operation == "ndvi_threshold":
        if emitted.get(inputs["delta"], (None,))[0] != "ndvi_delta":
            raise PreflightError(f"{node.id}: classification needs an NDVI difference")
        return "ndvi_classes"
    if node.operation == "ndvi_statistics":
        delta = emitted.get(inputs["delta"], (None,))[1:]
        classes = emitted.get(inputs["classes"], (None,))[1:]
        if (
            emitted.get(inputs["delta"], (None,))[0] != "ndvi_delta"
            or emitted.get(inputs["classes"], (None,))[0] != "ndvi_classes"
            or not delta or not classes
            or dict(delta[0].inputs) != {"a": inputs["a"], "b": inputs["b"]}
            or dict(classes[0].inputs) != {"delta": inputs["delta"]}
            or dict(classes[0].parameters)["threshold"] != parameters["threshold"]
        ):
            raise PreflightError(f"{node.id}: NDVI statistics require the same scene pair, difference and threshold")
        return "ndvi_statistics"
    if any(ref in spectral_sources or ref in emitted for ref in inputs.values()):
        raise PreflightError(f"{node.id}: spectral scenes and NDVI products must use registered NDVI operations")
    return None


def validate_workflow(workflow: Workflow) -> tuple[Node, ...]:
    for node in workflow.nodes:
        if not valid_node_id(node.id):
            raise PreflightError(f"{node.id!r}: unsafe identifier; use lowercase alphanumeric and underscore")
    try:
        order = workflow.topological_order()
    except ValueError as exc:
        raise PreflightError(str(exc)) from exc
    if not metric_crs_syntax(workflow.working_crs):
        raise PreflightError("Workflow must declare an EPSG working CRS")
    kinds = {}
    coordinate_systems = {}
    references = {}
    spectral_sources = {}
    emitted = {}
    for dataset in workflow.datasets:
        if not metric_crs_syntax(dataset.crs):
            raise PreflightError(f"{dataset.id}: source CRS is missing or invalid")
        if dataset.geometry not in VECTOR | {"raster"}:
            raise PreflightError(f"{dataset.id}: unsupported dataset geometry")
        if dataset.role in SPECTRAL_ROLES:
            if dataset.geometry != "raster" or dataset.crs != workflow.working_crs:
                raise PreflightError(f"{dataset.id}: spectral scene must be a GeoTIFF in the working CRS")
            if dataset.vertical_unit is not None or dataset.nodata is not None:
                raise PreflightError(f"{dataset.id}: spectral scale, offset and NoData are read from each TIFF band")
        elif dataset.geometry == "raster":
            if dataset.crs != workflow.working_crs or dataset.vertical_unit != "m" or not finite(dataset.nodata):
                raise PreflightError(f"{dataset.id}: DEM requires the working metre CRS, metre elevations and finite NoData")
        path = check_source(dataset, workflow.source_root)
        if path in references:
            raise PreflightError(f"{dataset.id}: source file is already bound to {references[path]!r}")
        references[path] = dataset.id
        ref = InputRef("dataset", dataset.id)
        if dataset.role in SPECTRAL_ROLES:
            spectral_sources[ref] = dataset.role
        kinds[ref] = dataset.geometry
        coordinate_systems[ref] = dataset.crs
    for node in order:
        if node.operation not in OPERATIONS:
            raise PreflightError(f"{node.id}: unknown operation {node.operation!r}")
        operation = OPERATIONS[node.operation]
        inputs = dict(node.inputs)
        expected = set(operation.inputs)
        if not expected - operation.optional_inputs <= inputs.keys() <= expected:
            raise PreflightError(f"{node.id}: wrong input ports; expected {sorted(expected - operation.optional_inputs)}")
        parameters = dict(node.parameters)
        if parameters.keys() != operation.parameters.keys():
            raise PreflightError(f"{node.id}: wrong parameters; expected {sorted(operation.parameters)}")
        for key, validate in operation.parameters.items():
            if not validate(parameters[key]):
                raise PreflightError(f"{node.id}: invalid value for {key}")
        for port, reference in inputs.items():
            if kinds[reference] not in operation.inputs[port]:
                raise PreflightError(f"{node.id}:{port}: wrong input geometry ({kinds[reference]})")
            if node.operation != "reproject" and coordinate_systems[reference] != workflow.working_crs:
                raise PreflightError(f"{node.id}:{port}: first reproject to {workflow.working_crs}")
        if node.operation == "reproject" and parameters["target_crs"] != workflow.working_crs:
            raise PreflightError(f"{node.id}: target CRS must be the working CRS")
        ref = InputRef("node", node.id)
        if spectral_sources or node.operation in REMOTE_SENSING_OPERATIONS:
            product = _validate_raster_lineage(node, inputs, parameters, spectral_sources, emitted)
            if product is not None:
                emitted[ref] = (product, node)
        kinds[ref] = output_kind(node, kinds)
        coordinate_systems[ref] = workflow.working_crs
    return order


