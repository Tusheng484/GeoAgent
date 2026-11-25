"""Local rendering for model-selected result metrics. No model prose becomes a result."""
import math
import re


SYSTEM = """Select verified metrics that answer the latest question about the completed GIS run.
Return exactly {"metrics":["metric_01"]} with up to five IDs from verified_metrics. The program supplies values, units
and definitions. Do not write prose, include numerical values, infer absent results or add other keys. Output JSON."""


def render(label, value, meaning):
    formatted = f"{value:,}" if type(value) is int else f"{value:,.10g}" if type(value) is float else value
    return f"{label}：{formatted}。" + (meaning + "。" if meaning else "")


def catalog(result):
    rows = []

    def add(label, value, meaning=""):
        if type(value) is float and not math.isfinite(value):
            return
        if type(value) is str and not re.fullmatch(r"[+\-]?\d[\d.,%+\- ]*(?:/\s*\d[\d,. ]*)?", value):
            return
        if type(value) in (int, float, str):
            rows.append((label, value, meaning))

    add("候选面积（m²）", result.get("area_m2"), "为当前选址版本的候选面积")
    delta = result.get("delta_m2")
    add("相对上一版的面积变化（m²）", delta,
        ("候选面积增加" if delta > 0 else "候选面积减少" if delta < 0 else "候选面积不变")
        if type(delta) in (int, float) else "")
    for label, value in result.get("metrics", {}).items():
        if not isinstance(label, str) or not re.fullmatch(r"[\w ·/（）、Δ²+%-]+", label):
            continue
        notes = ""
        if "面积（m²）" in label:
            notes = "按本机统计口径汇总的投影平面面积"
        if "共同覆盖率" in label or "共同有效 / 研究区" in label:
            notes = "分母为研究区像元，分子为两期均有效的像元"
        if "低覆盖地块" in label:
            notes = "分母为可评估地块，不含无格网支持的地块"
        if "ΔNDVI" in label or "平均变化" in label:
            notes = "差值方向为晚期减早期，仅计共同有效像元"
        add(label, value, notes)
    quality = result.get("quality", {})
    valid, total = quality.get("common_valid_pixels"), quality.get("pixel_count")
    if type(valid) is int and type(total) is int:
        add("共同有效 / 总像元", f"{valid} / {total}", "分子为两期均有效的像元")
    fraction = quality.get("common_valid_fraction")
    if type(fraction) in (int, float) and math.isfinite(fraction):
        add("共同覆盖率", f"{fraction:.2%}", "共同有效像元除以总像元")
    coverage = result.get("parcel_coverage", {})
    for key, label, explanation in (
        ("total", "地块总数", ""), ("no_grid", "无格网支持地块数", "这类地块没有可用像元中心，覆盖率无定义"),
        ("assessed", "可评估地块数", ""), ("below_cutoff", "低覆盖地块数", "仅统计可评估地块"),
    ):
        add(label, coverage.get(key), explanation)
    for key, label in (("decrease", "下降像元"), ("stable", "稳定像元"), ("increase", "上升像元")):
        add(label, result.get("pixel_classes", quality.get("class_counts", {})).get(key), "按本机运行阈值分组")
    return {f"metric_{i:02d}": row for i, row in enumerate(rows[:48], 1)}
