"""Reference answers for projection and QGIS area measurement questions."""

import re
import unicodedata


_PROJECTION = re.compile(
    r"等积|等面积投影|等角投影|\butm\b|高斯[-‐‑–—· ]?克[吕呂]格|gauss[-‐‑–— ]kr[uü]ger|equal[-‐‑–— ]area|conformal"
)
_AREA = re.compile(r"\$area|\barea\s*\(|qgis.{0,18}(?:面积|椭球|area)")
_ANGULAR = re.compile(r"\b4326\b|经纬度|geographic crs|longitude and latitude")
_AREA_UNITS = re.compile(r"面积|平方米|\barea\b|\bsquare met(?:er|re)s?\b")
_QUESTION = re.compile(
    r"[?？]|什么是|是什么|是不是|有哪些|如何|怎么|为何|为什么|区别|请问|解释|介绍"
    r"|\b(?:what|why|how|explain|compare|is|are)\b"
)
_ANALYSIS_AND_EXPLANATION = re.compile(
    r"^(?:(?:请|帮我|please)\s*)*(?:(?:把|将|对|给).{1,32}?)?"
    r"(?:计算|统计|汇总|重投影|缓冲|裁[剪切]|求交|\b(?:calculate|compute|summari[sz]e|reproject|buffer|clip)\b)"
    r".+?(?:(?:并(?:且)?|再|同时|然后|顺便)\s*(?:解释|说明)|\b(?:and|then)\s+explain\b)"
)
MODEL_GUIDANCE = (
    "UTM and Gauss–Krüger are conformal Transverse Mercator variants. Albers is an equal-area projection. "
    "EPSG:4326 coordinates are angular. In QGIS, $area uses the project's ellipsoid and area units. "
    "With no ellipsoid it measures planimetrically. area(geometry) always measures planar area "
    "in the geometry CRS's squared units. Distinguish these from GeoPilot's planar area in the working CRS."
)


def answer(prompt):
    value = unicodedata.normalize("NFKC", prompt).strip().casefold()
    if not _QUESTION.search(value) or _ANALYSIS_AND_EXPLANATION.search(value):
        return None
    english = not re.search(r"[\u3400-\u9fff]", value)
    paragraphs = []
    if _PROJECTION.search(value):
        paragraphs.append(
            "UTM and Gauss–Krüger are conformal Transverse Mercator variants. Their area distortion varies by "
            "location. For area comparisons, use an equal-area CRS suited to the region, such as a regional Albers CRS."
            if english else
            "UTM 和高斯-克吕格都是等角横轴墨卡托投影，面积变形会随位置变化。需要比较面积时，"
            "可选适合研究区的等积坐标系，例如为该区域配置的 Albers 等积投影。"
        )
    if _AREA.search(value):
        paragraphs.append(
            "In QGIS, $area respects the project ellipsoid and area units. With an ellipsoid it calculates ellipsoidal "
            "area. With no ellipsoid selected it calculates planar area. area($geometry) always calculates planar "
            "area in the geometry's own CRS, in squared coordinate units."
            if english else
            "QGIS 的 $area 遵循项目椭球和面积单位设置。设定椭球时计算椭球面积，未设椭球时计算平面面积。"
            "area($geometry) 始终按几何自身 CRS 计算平面面积，单位是该坐标单位的平方。"
        )
    if _ANGULAR.search(value) and (paragraphs or _AREA_UNITS.search(value)):
        paragraphs.append(
            "EPSG:4326 coordinates are angular. For square metres, use ellipsoidal measurement with the area unit "
            "set to square metres, or calculate planar area in an appropriate metre-based projected CRS."
            if english else
            "EPSG:4326 的坐标单位是度。要得到平方米，可启用椭球测量并将面积单位设为平方米，"
            "也可先转到适合研究区的米制投影坐标系再计算平面面积。"
        )
    return "\n\n".join(paragraphs) or None
