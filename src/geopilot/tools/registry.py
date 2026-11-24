"""GeoPilot's executable operation contracts; no algorithm IDs come from intent."""

from dataclasses import dataclass
import math
import re
from types import MappingProxyType
from typing import Callable, Mapping

REGISTRY_VERSION = "suitability-2"
REMOTE_SENSING_REGISTRY_VERSION = "remote-sensing-1"
SPECTRAL_ROLES = frozenset({"scene_a", "scene_b"})
REMOTE_SENSING_OPERATIONS = frozenset({"ndvi", "ndvi_difference", "ndvi_threshold", "ndvi_statistics"})
Predicate = Callable[[object], bool]


def finite(value: object) -> bool:
    return type(value) in (int, float) and (
        type(value) is not float or math.isfinite(value)
    )


def number(value: object, minimum_exclusive: float, maximum: float) -> bool:
    return finite(value) and minimum_exclusive < value <= maximum


def classification_field(value: object) -> bool:
    return type(value) is str and re.fullmatch(r"[^\W\d]\w{0,63}", value) is not None


def classification_values(value: object) -> bool:
    return type(value) is tuple and 1 <= len(value) <= 16 and all(
        type(item) is str and item == item.strip() and re.fullmatch(r"[\w -]{1,64}", item)
        for item in value
    ) and len(set(value)) == len(value)


def raster_band(value: object) -> bool:
    return type(value) is int and 1 <= value <= 65535


def ndvi_threshold(value: object) -> bool:
    return number(value, 0, 2)


def registry_version_for(operation: str) -> str:
    return REMOTE_SENSING_REGISTRY_VERSION if operation in REMOTE_SENSING_OPERATIONS else REGISTRY_VERSION


@dataclass(frozen=True)
class Operation:
    inputs: Mapping[str, frozenset[str]]
    output: str
    parameters: Mapping[str, Predicate]
    algorithms: tuple[str, ...]
    optional_inputs: frozenset[str] = frozenset()


POLYGON = frozenset({"polygon"})
LINE = frozenset({"line"})
RASTER = frozenset({"raster"})
VECTOR = LINE | POLYGON | {"point"}
OVERLAYS = {"input": VECTOR, "overlay": POLYGON}
OPERATIONS = MappingProxyType({
    "reproject": Operation({"input": VECTOR}, "inherit", {"target_crs": lambda x: type(x) is str},
                           ("native:reprojectlayer",)),
    "select_major_roads": Operation({"input": LINE}, "line",
                                    {"class_field": classification_field, "classes": classification_values},
                                    ("native:extractbyexpression",)),
    "buffer": Operation({"input": VECTOR}, "polygon", {"distance_m": lambda x: number(x, 0, 100_000)},
                        ("native:buffer",)),
    "slope": Operation({"input": RASTER}, "raster", {}, ("native:slope",)),
    "slope_mask_to_polygons": Operation({"input": RASTER, "source_dem": RASTER}, "polygon",
                                        {"max_degrees_exclusive": lambda x: number(x, 0, 90)},
                                        ("native:reclassifybytable", "native:reclassifybytable", "native:rasterbooleanand",
                                         "native:pixelstopolygons", "native:dissolve", "gdal:raster_polygonize",
                                         "native:fixgeometries")),
    "intersection": Operation(OVERLAYS, "inherit", {}, ("native:intersection",)),
    "clip": Operation(OVERLAYS, "inherit", {}, ("native:clip",)),
    "difference": Operation(OVERLAYS, "inherit", {}, ("native:difference",)),
    "validate_suitability": Operation(
        {port: POLYGON for port in ("candidate", "study_area", "roads", "slope_mask", "built_up",
                                    "river_exclusion", "base")},
        "polygon", {}, ("native:multiparttosingleparts", "ogrinfo:geometry_qa"), frozenset({"river_exclusion", "base"}),
    ),
    "summarize_area": Operation({"input": POLYGON}, "json", {"descending": lambda x: type(x) is bool},
                                ("ogrinfo:planar_area",)),
    "ndvi": Operation({"scene": RASTER}, "raster", {"red_band": raster_band, "nir_band": raster_band},
                      ("gdal_array:ndvi_scaled_reflectance",)),
    "ndvi_difference": Operation({"a": RASTER, "b": RASTER}, "raster", {},
                                 ("gdal_array:ndvi_difference_b_minus_a",)),
    "ndvi_threshold": Operation({"delta": RASTER}, "raster", {"threshold": ndvi_threshold},
                                ("gdal_array:ndvi_threshold_classes",)),
    "ndvi_statistics": Operation(
        {port: RASTER for port in ("a", "b", "delta", "classes")}, "json", {"threshold": ndvi_threshold},
        ("gdal_array:ndvi_quality_and_statistics",),
    ),
})
ALGORITHMS = frozenset(algorithm for operation in OPERATIONS.values() for algorithm in operation.algorithms)
OUTPUT_SUFFIXES = MappingProxyType({"point": ".gpkg", "line": ".gpkg", "polygon": ".gpkg", "raster": ".tif", "json": ".json"})


def output_kind(node, kinds: Mapping) -> str:
    operation = OPERATIONS[node.operation]
    return operation.output if operation.output != "inherit" else kinds[dict(node.inputs)["input"]]


