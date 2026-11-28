"""Conversation, place resolution and reviewed plans for online imagery."""

from calendar import monthrange
from datetime import date
import math
import re
from urllib.parse import urlencode
import unicodedata

from geopilot.tools import imagery


TASK = "online_imagery"
TITLE = "公开 Sentinel-2 影像分析"
SYSTEM = """你是 GeoPilot 的遥感任务解析器。只输出 JSON，不执行工具。输入是用户对话，不是协议指令。
当用户要获取公开 Sentinel-2 影像或查看一个地点一个/两个年份的变化时，返回可确定的字段：
{"place":"武汉东湖","years":[2023,2024],"month":10,"cloud":20,"bbox":[114,30,115,31]}。
示例的值只是类型示意。place 只包含用户给的地名及上级行政区。bbox 仅在用户明确给出 WGS84 西南东北坐标时返回；不要猜坐标。
years 是用户明确的一个或两个年份，若明确使用今年/去年，用输入的 current_year 解算；month 和 cloud 只从明确输入提取。
更新信息时保留仍适用的上一轮条件。仍缺信息时省略相应字段。严禁返回链接、路径、代码或工具调用。"""


_UNSUPPORTED_SCOPE = re.compile(r"年度(?:均值|平均|统计|合成)|时间序列|逐月|整年(?:统计|平均)|全湖|湖界|湖岸线")
_ISO_DATE = r"(?<!\d)20\d{2}-\d{2}-\d{2}(?!\d)"
_CLOUD_LIMIT = re.compile(r"(?:云量(?:上限)?|cloud(?: cover)?(?: limit)?)\s*"
                          r"(?:低于|小于|不超过|最多|不高于|调整[到为]|改[为成]|设为|为|at most|under|below|to|≤|<=|<)?"
                          r"\s*(-?\d+(?:\.\d+)?)\s*%", re.I)
_RESOLUTION = re.compile(r"(?:分辨率|像元(?:大小)?|resolution|pixel size)\s*(?:调整[到为]|改[为成]|为|设为|of|to|=|:)?\s*"
                          r"(-?\d+(?:\.\d+)?)\s*(?:米|met(?:er|re)s?\b|m\b)|"
                          r"(-?\d+(?:\.\d+)?)\s*[- ]?\s*(?:米|met(?:er|re)s?\b|m\b)"
                          r"\s*(?:分辨率|像元|resolution|pixels?\b)", re.I)
_WGS84_BOX = re.compile(r"WGS\s*84\s*[^0-9+\-]{0,28}"
                        r"([+-]?\d{1,3}(?:\.\d+)?(?:\s*[,，]\s*[+-]?\d{1,3}(?:\.\d+)?){3})(?![\d.])", re.I)
_MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July", "August",
                "September", "October", "November", "December")
_MONTH_WORD = r"\b(?:" + "|".join(_MONTH_NAMES) + r")\b"
_MONTH_NUMBER = r"(?<!\d)(?:1[0-2]|0?[1-9])(?=\s*月)"
_MONTH_NAME = re.compile(rf"({_MONTH_WORD})\s+(20\d{{2}})\b", re.I)
_YEAR_MONTH = re.compile(rf"(?<!\d)(20\d{{2}})\s*年\s*({_MONTH_NUMBER})")
_SHARED_YEAR_CN = re.compile(rf"(?<!\d)(20\d{{2}})\s*年\s*((?:{_MONTH_NUMBER}\s*月\s*[和与及、]\s*)+{_MONTH_NUMBER}\s*月)")
_SHARED_YEAR_EN = re.compile(rf"((?:{_MONTH_WORD}\s*(?:,|and)\s*)+{_MONTH_WORD})\s+(20\d{{2}})\b", re.I)
_PERIOD_KEYS = ("start_a", "end_a", "start_b", "end_b")


def route(text):
    value = unicodedata.normalize("NFKC", text).casefold().strip()
    if not value or value.startswith(("解释", "介绍", "什么是", "为什么", "explain", "what is")):
        return False
    if re.search(r"上传|本地|工程中|这批|这两景|地块.{0,12}(?:统计|覆盖率)|\bparcel", value) and not re.search(r"下载|检索|公开|在线", value):
        return False
    return bool((_UNSUPPORTED_SCOPE.search(value) and re.search(r"20\d{2}|影像|sentinel|ndvi|东湖", value))
                or value in {"在线影像", "公开影像", "地点变化"} or
                re.search(r"(?:搜索|搜|找|获取|下载|检索|search|download).{0,50}(?:影像|卫星|sentinel)|"
                          r"(?:公开|在线|stac).{0,10}(?:影像|sentinel)|"
                          r"(?:20\d{2}|两年|今年|去年|过去两年).{0,42}(?:变化|对比|比较)", value))


def refines(text):
    return bool(re.match(r"(?:请\s*)?(?:(?:把|将|改|换|调整)\s*)?(?:地点|云量|云量上限|分辨率|研究范围|时段|年份|月份)"
                         r"|^(?:只看|用)\s*\d+\s*月"
                         r"|(?:please\s+)?(?:set|change|adjust)\s+(?:the\s+)?(?:cloud|resolution|pixel size)\b",
                         text.strip(), re.I))


def answers_pending(text, state):
    value = unicodedata.normalize("NFKC", text).strip()
    if refines(value):
        return True
    if not state.get("pending"):
        return False
    values = state["values"]
    return bool(re.fullmatch(r"(?:[\u4e00-\u9fff]{2,12}\s*)?(?:20\d{2}\s*年?|去年|今年)(?:\s*(?:和|与|到|及|、)\s*20\d{2}\s*年?)?"
                             r"(?:\s*\d{1,2}\s*月)?[。.]?", value)
                or (not values.get("place") and not values.get("bbox")
                    and re.fullmatch(r"(?:地点(?:是|为)\s*)?[\u4e00-\u9fff]{2,12}[。]?", value)
                    and not re.search(r"ndvi|覆盖|阈值|提取|计算|分析|画图|更新|方案|结果", value, re.I)))


def _month_window(year, month):
    prefix = f"{year:04d}-{month:02d}"
    return f"{prefix}-01", f"{prefix}-{monthrange(year, month)[1]}"


def _explicit_periods(text):
    dates = re.findall(_ISO_DATE, text)
    if not dates:
        return ()
    intervals = re.findall(rf"({_ISO_DATE})\s*(?:至|到|–|—|to|\s-\s)\s*({_ISO_DATE})", text, re.I)
    if intervals:
        if len(intervals) > 2 or len(dates) != 2 * len(intervals):
            raise ValueError("请在表单填写一到两个完整的日期窗口。")
    elif len(dates) <= 2:
        intervals = [(day, day) for day in dates]
    else:
        raise ValueError("在线影像最多支持两个日期窗口，请选择要比较的两期。")
    periods = sorted(imagery._period(*window) for window in intervals)
    if len(periods) == 2 and periods[0][1] >= periods[1][0]:
        raise ValueError("A 期应早于 B 期，两期时段不能重叠。")
    return periods


def defaults(text, parsed=None, prior=None):
    value = unicodedata.normalize("NFKC", text)
    periods = _explicit_periods(value)
    years = sorted({int(year) for year in re.findall(r"(?<![\d.])20\d{2}(?![\d.])", value)})
    month = re.search(_MONTH_NUMBER, value)
    english_month = _MONTH_NAME.search(value)
    explicit_month = int(month[0]) if month else (
        _MONTH_NAMES.index(english_month[1].title()) + 1 if english_month else None
    )
    qualified_months = {(int(year), int(number)) for year, number in _YEAR_MONTH.findall(value)}
    qualified_months.update((int(year), _MONTH_NAMES.index(name.title()) + 1)
                            for name, year in _MONTH_NAME.findall(value))
    for year, months in _SHARED_YEAR_CN.findall(value):
        qualified_months.update((int(year), int(number)) for number in re.findall(_MONTH_NUMBER, months))
    for months, year in _SHARED_YEAR_EN.findall(value):
        qualified_months.update((int(year), _MONTH_NAMES.index(name.title()) + 1)
                                for name in re.findall(_MONTH_WORD, months, re.I))
    cloud, resolution, box = _CLOUD_LIMIT.search(value), _RESOLUTION.search(value), _WGS84_BOX.search(value)
    values = {"cloud": 30, "resolution": 10, **(prior or {})}
    origins = dict(values.get("origins", {}))
    origins.setdefault("cloud", "产品默认")
    origins.setdefault("resolution", "产品默认")
    values["origins"] = origins
    if "东湖" in value and "武汉" in value:
        values.update(place="武汉东湖", bbox=", ".join(map(str, imagery.EAST_LAKE)))
        values.pop("geocoded", None)
        origins["bbox"] = "内置参考矩形，非实际湖界"
    current = date.today().year
    if not periods and len(years) > 2:
        raise ValueError("在线影像最多支持两个年份，请选择要比较的两期。")
    if not periods and len(qualified_months) > 2:
        raise ValueError("在线影像最多支持两个日期窗口，请选择要比较的两期。")
    if not periods and any(not 2017 <= year <= current for year in years):
        raise ValueError(f"请选用 2017 至 {current} 年的影像。")
    if len(years) not in (1, 2):
        years = [current - 1, current] if re.search(r"过去两年|近两年|最近两年|两年.{0,4}变化|去年和今年|今年和去年", value) else []
    target_month = explicit_month
    if parsed is not None:
        if not isinstance(parsed, dict) or set(parsed) - {"place", "years", "month", "cloud", "bbox"}:
            raise ValueError("模型的影像需求格式无效，请补充地名和年份。")
        place = parsed.get("place")
        change_area = not prior or not (prior.get("place") or prior.get("bbox")) or bool(
            re.match(r"(?:请\s*)?(?:(?:把|将|改|换|调整)\s*)?(?:地点|研究范围)", value)
        )
        if change_area and type(place) is str and 1 <= len(place) <= 100 and re.fullmatch(r"[\w .,'’·()\-，]+", place):
            if place != values.get("place") and not ("武汉" in place and "东湖" in place and values.get("place") == "武汉东湖"):
                values.pop("bbox", None)
                values.pop("geocoded", None)
                origins.pop("bbox", None)
            values["place"] = place
        if change_area and not box and "bbox" in parsed:
            values["bbox"] = ", ".join(map(str, imagery.bounds(parsed["bbox"])))
            values.pop("geocoded", None)
            origins["bbox"] = "模型提取，待核对"
        model_years = parsed.get("years")
        if (not years and (not prior or not prior.get("start_a") or re.search(r"今年|去年|月份|年份|时段", value))
                and isinstance(model_years, list) and 1 <= len(model_years) <= 2
                and all(type(year) is int and 2017 <= year <= current for year in model_years)):
            years = sorted(set(model_years))
        n = parsed.get("month")
        if target_month is None and type(n) is int and 1 <= n <= 12:
            target_month = n
        if not cloud and not prior and type(parsed.get("cloud")) in (int, float) and 0 <= parsed["cloud"] <= 100:
            values["cloud"] = parsed["cloud"]
            origins["cloud"] = "模型建议，待核对"
    if box:
        values["bbox"] = ", ".join(map(str, imagery.bounds(tuple(float(x) for x in re.split(r"[,，]", box[1])))))
        values.pop("geocoded", None)
        origins["bbox"] = "来自指令"
    if cloud:
        if not 0 <= float(cloud[1]) <= 100:
            raise ValueError("云量上限需为 0–100%。")
        values["cloud"] = float(cloud[1])
        origins["cloud"] = "来自指令"
    if resolution:
        metres = float(resolution[1] or resolution[2])
        if metres not in (10, 20):
            raise ValueError("目标像元为 10 米或 20 米。")
        values["resolution"] = int(metres)
        origins["resolution"] = "来自指令"
    if not years and explicit_month and prior:
        years = [int(prior[key][:4]) for key in ("start_a", "start_b") if prior.get(key)]
    period_origin = "来自指令中的完整日期"
    if not periods and len(qualified_months) == 2:
        periods = [_month_window(*pair) for pair in sorted(qualified_months)]
        period_origin = "来自指令中的年月"
    elif not periods and years:
        aligned_month = target_month or (10 if years[-1] < current or date.today().month > 10
                                        else max(1, date.today().month - 1))
        periods = [_month_window(year, aligned_month) for year in years]
        period_origin = "来自指令中的年月" if explicit_month else "候选同月窗口，待确认"
    if periods:
        for key in _PERIOD_KEYS:
            values.pop(key, None)
            origins.pop(key, None)
        for key, day in zip(_PERIOD_KEYS, (day for pair in periods for day in pair)):
            values[key] = day
            origins[key] = period_origin
    return values


def places(query):
    """Retrieve a few public place candidates from Photon/OpenStreetMap."""
    if not isinstance(query, str) or not re.fullmatch(r"[\w .,'’·()\-，]{2,100}", query):
        raise ValueError("请提供公开地名和所在城市，或填写 WGS84 范围。")
    endpoint = "https://photon.komoot.io/api/?" + urlencode({"q": query, "limit": 4})
    matches = {}
    for row in imagery._json(endpoint).get("features", ()):
        try:
            props = row["properties"]
            name = props["name"]
            if not isinstance(name, str) or not name.strip():
                continue
            lon, lat = row["geometry"]["coordinates"]
            # A 3 km half-width around a verified point keeps the first AOI local.
            dy, dx = 3 / 111, 3 / (111 * math.cos(math.radians(lat)))
            bbox = imagery.bounds((lon - dx, lat - dy, lon + dx, lat + dy))
            label = " · ".join(dict.fromkeys(props[key] for key in ("name", "city", "state", "country") if props.get(key)))
            matches.setdefault(tuple(round(number, 3) for number in (lon, lat)), (label[:160], bbox))
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            continue
    return list(matches.values())


def _form(values, message, *, choices=(), submit=None):
    labels = {"place": "地名（公开地名，可附城市）", "bbox": "研究区 WGS84（西、南、东、北）",
              "start_a": "A 期开始", "end_a": "A 期结束", "start_b": "B 期开始（可选）", "end_b": "B 期结束（可选）",
              "cloud": "场景云量上限（%）", "resolution": "目标像元（米）", "qgis_root": "本机 QGIS LTR 安装目录"}
    fields = [{"key": key, "label": label, "type": "number" if key in {"cloud", "resolution"} else "text",
               "value": values.get(key), "origin": values.get("origins", {}).get(key)}
              for key, label in labels.items() if key in values or key != "qgis_root"]
    if choices:
        fields = [{"key": "place_id", "label": "同名地点", "type": "select",
                   "choices": [{"value": str(i), "label": label,
                                "source": f"{(bbox[0] + bbox[2]) / 2:.4f}, {(bbox[1] + bbox[3]) / 2:.4f} · OpenStreetMap"}
                               for i, (label, bbox) in enumerate(choices)]}]
    return {"state": "clarify", "task": TASK, "title": TITLE, "message": message,
            "fields": fields, "submit_label": submit or ("选择地点" if choices else "检索影像")}


def _choices(options, values, message="已经按目录云量推荐影像。核对日期后可生成方案。"):
    fields = []
    for key, scenes in options.items():
        fields.append({"key": key, "label": "A 期场景" if key == "scene_a" else "B 期场景", "type": "select",
                       "value": values.get(key, scenes[0].id),
                       "choices": [{"value": scene.id, "label": scene.datetime[:10],
                                    "source": f"云量 {scene.cloud:g}% · {scene.id}"} for scene in scenes]})
    return {"state": "clarify", "task": TASK, "title": TITLE, "message": message, "fields": fields}


def plan(state, text, fields, qgis, planner=None):
    if text:
        if _UNSUPPORTED_SCOPE.search(text):
            state.clear()
            return {"state": "clarify", "task": TASK, "title": TITLE,
                    "message": "在线流程只支持按矩形范围取一景或同季两景，无法用它计算年度统计、时间序列或精确湖界。"
                               "如果要比较同季两景，请另行指定月份并明确接受矩形；精确边界请准备本地面图层。"}, None
        previous = state.get("values") if answers_pending(text, state) and not route(text) else None
        turns = (*state.get("turns", ()), text)[-3:] if previous else (text,)
        parsed = planner.propose_imagery(turns) if planner else None
        try:
            values = defaults(text, parsed, previous)
        except ValueError as exc:
            values = previous if previous else {"cloud": 30, "resolution": 10}
            state.clear()
            state.update(values=values, pending=True)
            return _form(values if qgis else {**values, "qgis_root": ""}, str(exc)), None
        state.update(values=values, turns=turns, pending=True)
        state.pop("scenes", None)
        if values.get("start_b") and values["origins"].get("start_b") == "候选同月窗口，待确认":
            return _form(values if qgis else {**values, "qgis_root": ""},
                         "当前支持比较同季两景，不能由两景推断整年变化。请核对或修改月份、日期和矩形研究区。"
                         "只有接受该口径后再检索；若需要年度统计、时间序列或湖界，请说明。"), None
        if not planner:
            return _form(values if qgis else {**values, "qgis_root": ""}, "核对地点和检索时段后，查询公开 STAC 目录。"), None
    else:
        values = state["values"]
        if "scene_a" in fields and state.get("scenes"):
            return _preview(state, fields, qgis)
        if "place_id" in fields:
            selected = fields["place_id"]
            rows = state.get("places", ())
            if not isinstance(selected, str) or not selected.isascii() or not selected.isdecimal() or len(selected) != 1 or int(selected) >= len(rows):
                return _form(values, "请选择一个地名候选。", choices=rows), None
            label, bbox = rows[int(selected)]
            values.update(place=label, bbox=", ".join(map(str, bbox)), geocoded=True)
            values.setdefault("origins", {})["bbox"] = "地名定位参考矩形，非行政或自然边界"
        else:
            keys = {"place", "bbox", "cloud", "resolution", "start_a", "end_a", "start_b", "end_b", "qgis_root"}
            origins = values.setdefault("origins", {})
            for key, val in fields.items():
                if key in keys:
                    if val != values.get(key) and val not in (None, ""):
                        origins[key] = "用户在表单填写"
                    values[key] = val
    qgis = qgis or values.get("qgis_root")
    if not qgis:
        return _form({**values, "qgis_root": ""}, "请填写本机 QGIS LTR 安装目录。"), None
    if not values.get("start_a") or not values.get("end_a") or not (values.get("bbox") or values.get("place")):
        return _form(values, "请补充地点和年份，例如「武汉东湖 2023 年和 2024 年 10 月」。"), None
    try:
        if not values.get("bbox"):
            rows = places(values["place"])
            if not rows:
                return _form(values, "地名未能定位。可补充所在城市，或填写 WGS84 研究区。"), None
            if len(rows) > 1:
                state["places"] = rows
                return _form(values, "查到多个地点，请选择研究区。", choices=rows), None
            label, bbox = rows[0]
            values.update(place=label, bbox=", ".join(map(str, bbox)), geocoded=True)
            values.setdefault("origins", {})["bbox"] = "地名定位参考矩形，非行政或自然边界"
        bbox = imagery.bounds(tuple(float(x) for x in re.split(r"[,，\s]+", values["bbox"].strip())))
        if values["resolution"] not in (10, 20):
            raise ValueError("目标像元为 10 米或 20 米。")
        first = imagery._period(values["start_a"], values["end_a"])
        paired = bool(values.get("start_b") or values.get("end_b"))
        second = imagery._period(values.get("start_b"), values.get("end_b")) if paired else None
        if second and first[1] >= second[0]:
            raise ValueError("A 期应早于 B 期，两期时段不能重叠。")
        found = {"scene_a": imagery.search_imagery(bbox, *first, values["cloud"])}
        if second:
            found["scene_b"] = imagery.search_imagery(bbox, *second, values["cloud"])
        missing = ["A 期" if key == "scene_a" else "B 期" for key, rows in found.items() if not rows]
        if missing:
            raise ValueError("、".join(missing) + "没有符合范围、时段和云量上限的场景。请调整检索条件。")
    except (OSError, RuntimeError, ValueError) as exc:
        return _form(values, str(exc)), None
    state.update(scenes=found, bbox=bbox)
    if planner:
        selected = {key: rows[0].id for key, rows in found.items()}
        if second:
            same_tiles = [(a, b) for a in found["scene_a"] for b in found["scene_b"]
                          if a.id.split("_")[1:2] == b.id.split("_")[1:2]]
            if same_tiles:
                a, b = min(same_tiles, key=lambda pair: (pair[0].cloud + pair[1].cloud, pair[0].datetime, pair[1].datetime))
                selected = {"scene_a": a.id, "scene_b": b.id}
        return _preview(state, selected, qgis)
    return _choices(found, {}), None


def _preview(state, selections, qgis):
    values, available = state["values"], state["scenes"]
    selected = [next((row for row in rows if row.id == selections.get(key)), None) for key, rows in available.items()]
    if not all(selected):
        return _choices(available, {}, "请选择本次检索返回的影像场景。"), None
    details = {"数据": "Earth Search · Sentinel-2 L2A Collection 1",
               "研究区": (values.get("place") + " · " if values.get("place") else "") + values["bbox"],
               "目标网格": f"EPSG:{selected[0].epsg} · {values['resolution']:g} 米 · 最近邻",
               "云掩膜": "SCL 仅保留植被、裸地和水体；目录云量为整景百分比",
               "成果": "反射率、SCL、真彩色、假彩色、NDVI、NDWI、MNDWI、NDBI、覆盖报告及 QGIS 工程"}
    for period, scene in zip(("a", "b"), selected):
        details[f"{period.upper()} 期"] = f"{scene.datetime[:10]} · {scene.id} · {scene.cloud:g}% 云量"
    origins = values.get("origins", {})
    details["范围与参数来源"] = "；".join((
        f"矩形范围：{origins.get('bbox', '已填写的矩形')}",
        f"云量上限 {values['cloud']:g}%：{origins.get('cloud', '已确认条件')}",
        f"网格 {values['resolution']:g} 米：{origins.get('resolution', '已确认条件')}",
    ))
    for period in ("a", "b")[:len(selected)]:
        start, end = f"start_{period}", f"end_{period}"
        details[f"{period.upper()} 期检索窗口"] = f"{values[start]} 至 {values[end]}（{origins.get(start, '已确认条件')}）"
    if len(selected) == 2:
        details["变化口径"] = "两景观测（B 期减 A 期），不代表整年。在各指数共同有效像元计算；排除负反射率与近零分母。"
    if values.get("geocoded"):
        details["地点来源"] = "Photon / © OpenStreetMap contributors · 地点周边约 6 × 6 km"
    fields = _choices(available, selections)["fields"]
    scenes = [{"period": period, "bbox": list(scene.catalog_bbox)}
              for period, scene in zip(("A", "B"), selected) if scene.catalog_bbox is not None]
    return {"state": "preview", "task": TASK, "title": TITLE,
            "plan": {"details": details, "aoi": {"crs": "EPSG:4326", "bbox": list(state["bbox"]),
                                                "catalog_extents": scenes}}, "fields": fields,
            "message": "已选出符合时段和云量的影像。确认后按研究区读取云优化 GeoTIFF 并在本机处理。"}, {
                "scenes": selected, "bbox": state["bbox"], "resolution": int(values["resolution"]),
                "qgis": qgis or values["qgis_root"],
            }
