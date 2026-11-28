"""Route a conversation to reviewed GIS workflows and ask for missing inputs."""

from dataclasses import dataclass, field
from math import isfinite
from os.path import commonpath
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unicodedata

from geopilot.agent.planner import ProjectContext
from geopilot.agent.remote_sensing_plan import NdviChangeIntent, SpectralBinding, plan_ndvi_change
from geopilot.domain.workflow import Dataset, InputRef, Node, Workflow
from geopilot.tools.processing import ProcessingBackend
from geopilot.tools.registry import OPERATIONS, ndvi_threshold, number, raster_band
from geopilot.validation.preflight import check_source, validate_workflow


TASKS = {
    "inventory": "工程图层体检",
    "buffer": "矢量缓冲",
    "clip": "矢量裁剪",
    "intersection": "矢量相交",
    "difference": "矢量差集",
    "summarize_area": "多边形面积统计",
    "reproject": "矢量重投影",
    "slope": "DEM 坡度",
    "ndvi": "单景 NDVI",
    "ndvi_change": "双期 NDVI 变化",
}
REMOTE_TASKS = {"ndvi", "ndvi_change"}
PATTERNS = {
    "inventory": r"体检|质检|图层(?:清单|检查)|检查.{0,6}(?:工程|图层)|\binventory\b",
    "buffer": r"缓冲|\bbuffer\b",
    "clip": r"裁切|裁剪|裁(?:到|至|在|入)|\bclip\b",
    "intersection": r"相交|交集|\bintersect(?:ion)?\b",
    "difference": r"差集|\bdifference\b",
    "summarize_area": r"(?:统计|汇总|计算).{0,8}面积|面积(?:统计|汇总)|\barea summary\b",
    "reproject": r"重投影|投影转换|坐标转换|\breproject\b",
    "slope": r"(?:计算|生成|提取|输出).{0,12}坡度|坡度(?:图|栅格|分析)|\bslope\b",
}
SUITABILITY = re.compile(
    r"选址|初选|候选(?:区|地块|范围)|排除已建|主要道路.{0,20}(?:以内|改为|改成|距离)|排除.{0,8}河流"
    r"|suitability|built[- ]up|existing development|(?:main|major|primary) roads?.{0,16}distance|(?:exclude|avoid).{0,60}rivers?"
)
GUIDE = "我是 GeoPilot，你的 GIS 分析助手。告诉我想解决的问题，我可以检查工程图层，并为缓冲、裁剪、叠加、面积统计、重投影、坡度、选址和 NDVI 分析准备本地 QGIS 方案。"
VECTOR_STARTERS = (
    ("缓冲", "给道路做 300 米缓冲"),
    ("裁剪", "裁剪多边形"),
    ("相交", "做多边形相交"),
    ("差集", "做多边形差集"),
    ("面积统计", "统计多边形面积"),
    ("重投影", "将图层重投影到工程坐标系"),
)
REMOTE_STARTERS = (("公开 Sentinel-2 影像", "在线影像"), ("单景 NDVI", "计算单景 NDVI"), ("双期变化", "比较双期 NDVI 变化"),
                   ("Sentinel-2 地块覆盖", "比较两期 Sentinel-2 的 SCL 掩膜 NDVI，并统计地块共同覆盖率"))
DISTANCE = r"([+-]?\d+(?:\.\d+)?)\s*(公里|千米|米|km\b|m\b)"
EDIT_VALUE = r"(?:改[为成]|调整[为到]|设(?:置)?为|=|:)"
THRESHOLD_LABEL = rf"阈值\s*(?:{EDIT_VALUE})?\s*"
DECIMAL = r"([+-]?(?:\d+(?:\.\d+)?|\.\d+))"
QUOTED_LAYER = r'[「“"]([^」”"]+)[」”"]'
EXPLANATION = re.compile(
    r"^(?:(?:请|please)\s*)?(?:什么是|为[什甚]么|怎么看待|如何理解|(?:帮我)?(?:解释|介绍|描述)(?:一下)?|"
    r"(?:怎样|怎么|如何)(?:在\s*qgis\s*中|用\s*qgis)|(?:what (?:is|are)|why|explain|interpret)\b)"
)
PROJECT_DESCRIPTION = re.compile(
    r"(?:(?:请|帮我)\s*)?(?:描述|介绍|解释|概述|说说)(?:一下)?\s*"
    r"(?:这个|这份|这些|这批|当前|已加载的)?(?:工程(?:里|中|内)?|数据|图层)"
    r"(?:的?(?:特征|特点|概况|图层|数据|元数据))?"
    r"|(?:please\s+)?(?:describe|summari[sz]e|explain)\s+(?:the\s+|this\s+|current\s+|loaded\s+)*"
    r"(?:project(?: layers| data)?|layers|dataset|data)"
)
RESULT_READ = re.compile(
    r"(?:请\s*)?(?:查看|解释|复核)(?:一下)?(?:上次|刚才|最近|上一轮)的?\s*"
    r"(?:(?:ndvi|遥感|矢量|选址)\s*)?(?:结果|成果)"
    r"|(?:please\s+)?(?:show|view|explain|interpret|review)\s+(?:me\s+)?(?:the\s+)?"
    r"(?:(?:last|latest|previous|most recent)\s+)?(?:(?:ndvi|imagery|vector|analysis)\s+)?"
    r"results?(?:\s+(?:from|in)\s+(?:this|the current)\s+(?:project|session))?"
)
NDVI = re.compile(r"(?<![a-z])ndvi(?![a-z])|归一化植被指数")
URBAN_GROWTH = r"城市扩张|建成区扩张|建设用地扩张|urban (?:expansion|growth)"
UNSUPPORTED_NDVI = re.compile(
    URBAN_GROWTH + r"|土地利用|地类|自动(?:去云|识别云)|时间序列|重采样|云检测|拼接|镶嵌"
    r"|land[- ](?:use|cover) classif|time series"
)
SOURCE_EDIT = re.compile(
    r"(?:直接|原地|就地)?(?:更新|修改|覆盖(?!率|阈值|比例|面积|范围|统计)|删除|编辑)[^，,。；;\n]{0,24}"
    r"(?:原(?:始|有)?(?:图层|数据|文件)|源(?:图层|数据|文件)|(?:当前)?工程中(?:的)?[^，,。；;\n]{0,10}"
    r"(?:图层|数据|属性|(?:地块|宗地)(?:边界|记录|[。.!！]?$)))"
    r"|写回|回写|\b(?:overwrite|edit in place|write back to)\b"
)
REPROJECT_TARGET = re.compile(
    r"(?:重投影\s*(?:到|为|至|成)|(?:坐标|投影)转换\s*(?:到|为|至|成)|\breproject\b[^,.;]{0,40}?\b(?:to|into)\b)"
    r"\s*epsg\s*:\s*(\d+)\b"
)


def wants_explanation(prompt):
    value = unicodedata.normalize("NFKC", prompt).strip().casefold()
    return bool(EXPLANATION.search(value) or
                re.search(r"(?:是什么|是什么意思|有什么用|有什么区别|怎么理解)[?？。]*$", value))


def unsupported_execution(prompt):
    value = re.sub(QUOTED_LAYER, "", unicodedata.normalize("NFKC", prompt).casefold())
    messages = []
    if UNSUPPORTED_NDVI.search(value) and (NDVI.search(value) or re.search(r"sentinel[\s-]*2|哨兵\s*2|影像", value)):
        if re.search(URBAN_GROWTH, value):
            messages.append("NDVI 衡量植被状态，下降也可能来自季节差异、收割或裸地。提取城市扩张需要两期可比的"
                            "多波段影像，分别识别建成区并用样本核验，再叠加两期分类结果统计新增建成区。"
                            "当前工作台可比较两期 NDVI 并统计地块覆盖率。")
        else:
            messages.append("当前工作台支持单景 NDVI、双期变化和地块覆盖统计。请明确需要的指数、变化成果或分类方法。")
    if SOURCE_EDIT.search(value):
        messages.append("工程源图层只读。可将统计或叠加结果另存为独立文件，在 QGIS 中核验后用地块 ID 等唯一标识关联到图层副本。")
    return "\n\n".join(messages) or None


def reprojection_conflict(prompt, working_crs):
    value = unicodedata.normalize("NFKC", prompt).casefold()
    for code in REPROJECT_TARGET.findall(re.sub(QUOTED_LAYER, "", value)):
        requested = f"EPSG:{code}"
        if working_crs and working_crs.upper() != requested:
            return (f"请求的目标坐标系是 {requested}。当前重投影工具输出到工程工作坐标系 {working_crs}。"
                    "可按工程坐标系执行分析，再在 QGIS 中将成果另存为所需的坐标系。请确认要执行的步骤。")
    return None


def route(prompt):
    value = unicodedata.normalize("NFKC", prompt).strip().casefold()
    if re.fullmatch(r"(?:取消(?:任务|本轮|这次分析)?|重置|重新开始|cancel|reset)[。.!！]?", value):
        return "cancel", value
    if re.fullmatch(r"(?:你?能做什么|有哪些(?:任务|能力)|(?:任务|能力)目录|帮助|help|what can you do)[?？。]?", value):
        return "guide", value
    if value in {"矢量工具", "矢量任务"}:
        return "vector_guide", value
    if value in {"遥感任务", "遥感影像"}:
        return "remote_choice", value
    if RESULT_READ.fullmatch(value.rstrip("。.!！?？")):
        return "result", value
    if PROJECT_DESCRIPTION.fullmatch(value.rstrip("。.!！?？")):
        return "inventory", value
    goal = re.sub(QUOTED_LAYER, "", value)
    matches = [kind for kind, pattern in PATTERNS.items() if re.search(pattern, goal)]
    if NDVI.search(goal):
        if UNSUPPORTED_NDVI.search(goal) or matches:
            return "unsupported_remote", value
        if re.search(r"单[期张景幅]|一[景幅张]|\bsingle\b", goal):
            return "ndvi", value
        if re.search(r"两期|双期|变化|比较|对比|差值|阈值|\b(?:change|difference|compare|two)\b", goal):
            return "ndvi_change", value
        return "remote_choice", value
    if SUITABILITY.search(goal) and not (len(matches) == 1 and matches[0] in {"buffer", "clip", "difference"}):
        return "suitability", value
    if len(matches) > 1:
        return "ambiguous", value
    return (matches[0] if matches else None), value


def _field(key, label, kind, **metadata):
    return {"key": key, "label": label, "type": kind, **metadata}


def guide(message, starters=()):
    return {"state": "guide", "message": message,
            "starters": [{"label": label, "prompt": prompt} for label, prompt in starters]}


def _source_root(paths):
    try:
        return Path(commonpath([path.parent for path in paths]))
    except ValueError as error:
        raise ValueError("请将本次任务的源文件放在同一个本地磁盘。") from error


def overview(inventory, prompt=""):
    rows = inventory["layers"]
    available = sum(not row.get("problem") for row in rows)
    english = not re.search(r"[\u3400-\u9fff]", prompt) and bool(prompt)
    crs = inventory["working_crs"]
    if english:
        message = f"Project CRS: {crs}. Checked {len(rows)} layers, with {available} available for analysis."
    else:
        message = f"工程坐标系为 {crs}。已检查 {len(rows)} 个图层，其中 {available} 个可参与当前工具链。"
    geometry_labels = {"point": "点", "line": "线", "polygon": "面", "raster": "栅格"}
    lines = []
    for row in rows[:12]:
        geometry = row.get("geometry")
        details = [geometry if english else geometry_labels.get(geometry, geometry), row.get("crs")]
        if fields := row.get("fields"):
            details.append(("Fields " if english else "字段 ") + ", ".join(fields[:8]))
        if day := row.get("acquisition_date"):
            details.append(day)
        if size := row.get("size"):
            details.append(f"{size[0]} × {size[1]} px")
        if pixel := row.get("pixel_size"):
            details.append((f"Pixel size {pixel[0]:g} × {pixel[1]:g} (CRS units)" if english
                            else f"像元 {pixel[0]:g} × {pixel[1]:g}（图层坐标单位）"))
        if bands := row.get("spectral_bands"):
            details.append(", ".join(f"{label}={number}" for label, number in bands.items()))
        elif count := row.get("band_count"):
            details.append(f"{count} band(s)" if english else f"{count} 个波段")
        if problem := row.get("problem"):
            details.append(problem)
        lines.append(" · ".join(part for part in [row["label"], *details] if part))
    if len(rows) > 12:
        lines.append("Open the layers panel for the full inventory." if english else "展开工程图层可查看完整清单。")
    return {"state": "guide", "message": "\n".join([message, *lines]), "action": "layers"}


@dataclass
class EngineeringDialogue:
    kind: str | None = None
    values: dict = field(default_factory=dict)
    road_buffer: bool = False

    def reset(self):
        self.kind = None
        self.values.clear()
        self.road_buffer = False

    def update(self, task, prompt, provided, inventory, *, road_buffer=False):
        if task is not None and task != self.kind:
            self.reset()
            self.kind = task
        if task == "buffer":
            self.road_buffer = road_buffer
        if type(provided) is not dict:
            raise ValueError("任务参数必须是 JSON 对象。")
        self.values.update(provided)
        parsed = False
        if self.kind not in REMOTE_TASKS and set(OPERATIONS[self.kind].inputs) == {"input"}:
            matches = re.findall(QUOTED_LAYER, prompt)
            layer_reply = re.fullmatch(rf"(?:使用|选择|用|输入图层(?:是|为))?\s*{QUOTED_LAYER}[。.]?", prompt)
            if len(matches) == 1 and (task or layer_reply):
                rows = [row for row in inventory["layers"] if not row.get("problem") and row.get("path")
                        and row["geometry"] in OPERATIONS[self.kind].inputs["input"]
                        and (not self.road_buffer or row["geometry"] == "line")
                        and (self.kind != "slope" or not row.get("dem_problem"))
                        and unicodedata.normalize("NFKC", row["label"]).casefold() == matches[0]]
                if len(rows) != 1:
                    self.values.pop("input", None)
                    return "未找到唯一且适用的同名图层，请在任务卡中选择。"
                self.values["input"] = rows[0]["id"]
                parsed = True
        if self.kind == "buffer":
            amounts = re.findall(DISTANCE, re.sub(QUOTED_LAYER, "", prompt)) if task else []
            distance_reply = rf"(?:请?\s*(?:把|将)?\s*(?:缓冲)?距离\s*)?(?:{EDIT_VALUE}\s*)?{DISTANCE}[。.]?"
            if not task and (match := re.fullmatch(distance_reply, prompt)):
                amounts = [match.groups()]
            if len(amounts) == 1:
                value, unit = amounts[0]
                self.values["distance_m"] = float(value) * (1000 if unit in {"公里", "千米", "km"} else 1)
                parsed = True
            elif len(amounts) > 1:
                self.values.pop("distance_m", None)
                return "检测到多个缓冲距离，请为本轮选择一个距离。"
        elif self.kind == "ndvi_change":
            amounts = re.findall(THRESHOLD_LABEL + DECIMAL, prompt) if task else []
            if not task and (match := re.fullmatch(rf"(?:请?\s*(?:把|将)?\s*{THRESHOLD_LABEL})?{DECIMAL}[。.]?", prompt)):
                amounts = [match[1]]
            if len(amounts) == 1:
                self.values["threshold"] = float(amounts[0])
                parsed = True
            elif len(amounts) > 1:
                self.values.pop("threshold", None)
                return "检测到多个 NDVI 阈值，请为本轮选择一个阈值。"
        if prompt and not task and not parsed:
            return "可以在下方修改参数、点击「生成方案」，或发送另一个 GIS 任务。"
        return None

    def form(self, inventory, needs_qgis, demo_available):
        if self.kind in REMOTE_TASKS:
            pair = self.kind == "ndvi_change"
            periods = ("a", "b") if pair else ("a",)
            fields = [_field("path_a", "A 期（较早）GeoTIFF 绝对路径" if pair else "影像 GeoTIFF 绝对路径", "path")]
            if pair:
                fields.append(_field("path_b", "B 期（较晚）GeoTIFF 绝对路径", "path"))
            for period in periods:
                prefix = period.upper() + " 期" if pair else ""
                for name, label in (("red", "红光"), ("nir", "近红外")):
                    fields.append(_field(f"{name}_{period}", f"{prefix}{label}波段", "number", min=1, step=1))
            if pair:
                fields.append(_field("threshold", "NDVI 变化阈值（0 < 阈值 ≤ 2）", "number", min=0, max=2, step="any"))
            fields.append(_field("mask_confirmed", "已核对波段与反射率编码，并通过内部掩膜或 NoData 排除云、云影及其他无效观测", "checkbox"))
            if needs_qgis:
                fields.insert(0, _field("qgis_root", "QGIS 安装目录（本机绝对路径）", "path"))
        else:
            spec = OPERATIONS[self.kind]
            roles = {"input": "输入图层", "overlay": "叠加图层"}
            fields = [_field(port, roles[port], "select", choices=[
                {"value": row["id"], "label": row["label"], "source": Path(row["path"]).name}
                for row in inventory["layers"] if not row.get("problem") and row.get("path")
                and row["geometry"] in geometries
                and (not self.road_buffer or row["geometry"] == "line")
                and (self.kind != "slope" or not row.get("dem_problem"))
            ]) for port, geometries in spec.inputs.items()]
            if self.kind == "buffer":
                fields.append(_field("distance_m", "缓冲距离（米）", "number", min=0, max=100000, step="any"))
            if self.kind == "slope":
                fields.append(_field("metres", "确认 DEM 高程为米", "checkbox"))
        allowed = {item["key"] for item in fields}
        if self.values.keys() - allowed:
            raise ValueError("收到当前任务不支持的参数。")
        for item in fields:
            value = self.values.get(item["key"])
            if type(value) in (str, int, bool) or type(value) is float and isfinite(value):
                item["value"] = value
        return {"task": self.kind, "title": TASKS[self.kind], "fields": fields,
                "demo": self.kind in REMOTE_TASKS and demo_available}

    def missing(self, fields):
        for definition in fields:
            key = definition["key"]
            value = self.values.get(key)
            kind = definition["type"]
            if kind == "path" and (type(value) is not str or not value.strip()):
                return f"请填写{definition['label']}。"
            if kind == "checkbox" and value is not True:
                return f"请确认「{definition['label']}」。"
            if kind == "select":
                if not definition["choices"]:
                    return f"当前工程没有可用的{definition['label']}。请准备对应类型的本地图层。"
                if type(value) is not str or not any(value == choice["value"] for choice in definition["choices"]):
                    return f"请从工程中明确选择{definition['label']}。"
            if kind == "number":
                check = {"distance_m": lambda x: number(x, 0, 100_000), "threshold": ndvi_threshold}.get(key, raster_band)
                if not check(value):
                    return f"请填写有效的{definition['label']}。"
        return None


def plan_engineering(task, values, inventory):
    crs = inventory["working_crs"]
    rows = {row["id"]: row for row in inventory["layers"]}
    datasets, nodes, bindings, details = [], [], [], {"工作坐标系": crs}
    for port in OPERATIONS[task].inputs:
        row = rows[values[port]]
        path = Path(row["path"]).resolve()
        raster = row["geometry"] == "raster"
        if raster and row.get("dem_problem"):
            raise ValueError(row["dem_problem"])
        datasets.append(Dataset(port, row["geometry"], inventory.get("review_token") or "project",
                                path, row["crs"], fields=tuple(row.get("fields") or ()),
                                vertical_unit="m" if raster else None, nodata=row.get("nodata")))
        ref = InputRef("dataset", port)
        area_conversion = task == "summarize_area" and path.suffix.lower() != ".gpkg"
        if task != "reproject" and (row["crs"] != crs or area_conversion):
            node_id = f"project_{port}"
            nodes.append(Node(node_id, "reproject", (("input", ref),), (("target_crs", crs),)))
            ref = InputRef("node", node_id)
        bindings.append((port, ref))
        details["输入图层" if port == "input" else "叠加图层"] = row["label"]
    if task == "summarize_area" and nodes:
        details["输入准备"] = "以工程坐标系的 GeoPackage 计算面积"
    elif nodes:
        details["投影处理"] = "先将输入矢量转到工程坐标系"
    parameters = ()
    if task == "buffer":
        parameters = (("distance_m", values["distance_m"]),)
        details.update({"缓冲距离": f"{values['distance_m']:g} 米", "融合": "合并相互重叠的缓冲区"})
    elif task == "reproject":
        parameters = (("target_crs", crs),)
        details["源坐标系"] = datasets[0].crs
    elif task == "summarize_area":
        parameters = (("descending", True),)
        details["面积口径"] = "工程投影平面面积（m²），逐要素统计后求和"
    elif task == "slope":
        details["计算口径"] = "坡度单位为度，采用 QGIS 默认邻域处理"
    output = {"summarize_area": "逐要素面积与总面积 JSON", "slope": "坡度 GeoTIFF"}.get(task, "矢量 GeoPackage")
    details["成果"] = output + "、运行清单"
    nodes.append(Node(task, task, tuple(bindings), parameters))
    workflow = Workflow(tuple(datasets), tuple(nodes), (task,), crs, _source_root([ds.path for ds in datasets]))
    validate_workflow(workflow)
    return workflow, details


def plan_remote(values, paths, qgis):
    pair = len(paths) == 2
    if pair and paths[0] == paths[1]:
        raise ValueError("A 期和 B 期必须是两个独立的影像文件。")
    root = _source_root(paths)
    details = {"差值方向": "B 期 NDVI − A 期 NDVI",
               "变化阈值": f"±{values['threshold']:g}（含边界计为增减）"} if pair else {
                   "计算公式": "(近红外 − 红光) / (近红外 + 红光)"}
    datasets, bindings, grids = [], [], []
    backend = ProcessingBackend(qgis, timeout_seconds=15)
    with TemporaryDirectory(prefix="gp-ndvi-review-") as directory:
        scratch = Path(directory)
        for period, path in zip(("a", "b") if pair else ("a",), paths, strict=True):
            label = period.upper() + " 期" if pair else ""
            role = "scene_" + period
            dataset = Dataset(role, "raster", "local", path, role=role)
            check_source(dataset, root)
            info = backend._spectral_info(path, scratch)
            crs = backend._epsg(backend._crs(str(path), scratch))
            backend.inspect_working_crs(crs, scratch)
            grids.append((crs, info["size"], info["geoTransform"]))
            red, nir = values[f"red_{period}"], values[f"nir_{period}"]
            if red == nir or max(red, nir) > len(info["bands"]):
                raise ValueError(f"{label}影像共有 {len(info['bands'])} 个波段，请填写两个不同且在范围内的波段号。")
            details[label + "影像"] = path.name
            for name, index in (("红光", red), ("近红外", nir)):
                band = info["bands"][index - 1]
                if band.get("colorInterpretation") == "Alpha" or str(band.get("type", "")).startswith(("CInt", "CFloat")):
                    raise ValueError(f"{label}{name}波段 {index} 是透明度波段或复数数据，不能用于 NDVI。")
                scale, offset = band.get("scale", 1), band.get("offset", 0)
                if not isfinite(scale) or scale <= 0 or not isfinite(offset):
                    raise ValueError(f"{label}{name}波段 {index} 的比例或偏移无效。")
                nodata = band.get("noDataValue", "未声明")
                details[label + name] = f"波段 {index} · 比例 {scale} · 偏移 {offset} · NoData {nodata}"
            datasets.append(Dataset(role, "raster", "local", path, crs, role))
            bindings.append(SpectralBinding(role, red, nir))
    if pair and grids[0] != grids[1]:
        raise ValueError("A 期和 B 期的坐标系、像元网格或尺寸不同。请先用统一网格准备两期反射率和有效掩膜。")
    crs, (width, height), grid = grids[0]
    details["像元网格"] = f"{width} × {height} 像元 · {grid[1]:g} × {-grid[5]:g} 米 · {crs}"
    if not pair:
        spectral = bindings[0]
        node = Node("ndvi", "ndvi", (("scene", InputRef("dataset", spectral.dataset_id)),),
                    (("red_band", spectral.red_band), ("nir_band", spectral.nir_band)))
        workflow = Workflow(tuple(datasets), (node,), (node.id,), crs, root)
        validate_workflow(workflow)
        details["成果"] = "NDVI GeoTIFF、有效像元统计与运行清单"
        return workflow, details
    details["观测范围"] = "仅在两期共同有效像元上比较，缺测单独记录"
    details["成果"] = "两期 NDVI、差值、变化分级 GeoTIFF、质量报告与运行清单"
    context = ProjectContext(tuple(datasets), crs, root)
    return plan_ndvi_change(NdviChangeIntent(*bindings, values["threshold"]), context), details


def clarify_remote_method():
    return guide("请选择单景 NDVI，或比较已对齐的双期 NDVI 并生成差值、分级和质量报告。", REMOTE_STARTERS)
