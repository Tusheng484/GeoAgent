from dataclasses import dataclass

from geopilot.domain.workflow import Dataset, InputRef, Node, Workflow


@dataclass(frozen=True)
class DemoTurn:
    revision: str
    prompt: str
    workflow: Workflow


def suitability_demo() -> tuple[DemoTurn, ...]:
    study_area = InputRef("dataset", "study_area")
    roads = InputRef("dataset", "roads")
    dem = InputRef("dataset", "dem")
    built_up = InputRef("dataset", "built_up")
    rivers = InputRef("dataset", "rivers")
    base = InputRef("node", "base_candidates")
    excluded = InputRef("node", "exclude_rivers")
    checked = InputRef("node", "validate_candidates")

    datasets = (
        Dataset(study_area.id, "polygon", "demo-1"),
        Dataset(roads.id, "line", "demo-1"),
        Dataset(dem.id, "raster", "demo-1"),
        Dataset(built_up.id, "polygon", "demo-1"),
        Dataset(rivers.id, "line", "demo-1"),
    )

    turns = []
    for revision, prompt, road_distance, exclude_rivers, sort_area in (
        ("V1", "在研究区内筛选坡度小于 15°、距主要道路 500 米以内且避开建设用地的区域。", 500, False, False),
        ("V2", "进一步排除距离河流 100 米以内的区域。", 500, True, False),
        ("V3", "将道路距离改为 800 米，并按候选区域面积降序排列。", 800, True, True),
    ):
        nodes = (
            Node("major_roads", "select_major_roads", (("input", roads),)),
            Node("road_buffer", "buffer", (("input", InputRef("node", "major_roads")),),
                 (("distance_m", road_distance),)),
            Node("slope", "slope", (("input", dem),)),
            Node("gentle_slope", "slope_mask_to_polygons", (("input", InputRef("node", "slope")),),
                 (("max_degrees_exclusive", 15),)),
            Node("road_slope_overlap", "intersection", (("input", InputRef("node", "gentle_slope")),
                 ("overlay", InputRef("node", "road_buffer")))),
            Node("clip_to_study", "clip", (("input", InputRef("node", "road_slope_overlap")),
                 ("overlay", study_area))),
            Node(base.id, "difference", (("input", InputRef("node", "clip_to_study")),
                 ("overlay", built_up))),
        )
        checks = (("candidate", base),)
        if exclude_rivers:
            river_buffer = InputRef("node", "river_buffer")
            nodes += (
                Node(river_buffer.id, "buffer", (("input", rivers),), (("distance_m", 100),)),
                Node(excluded.id, "difference", (("input", base), ("overlay", river_buffer))),
            )
            checks = (("candidate", excluded), ("river_exclusion", river_buffer), ("base", base))
        nodes += (
            Node(checked.id, "validate_suitability", checks),
            Node("area_summary", "summarize_area", (("input", checked),),
                 (("descending", sort_area),)),
        )
        workflow = Workflow(datasets, nodes, (checked.id, "area_summary"))
        turns.append(DemoTurn(revision, prompt, workflow))
    return tuple(turns)
