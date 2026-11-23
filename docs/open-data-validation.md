# 北卡罗来纳开放数据验收

GeoPilot 1.2.0 在 Windows、QGIS 3.44.8 LTR 和 GDAL 3.12.2 上，用 OSGeo 北卡罗来纳教学数据跑通了从真实 QGIS 工程载入、两轮中文指令和人工确认到生成候选 GeoPackage 的流程。数据集由 Markus Neteler、Helena Mitasova 等整理，按 CC BY-SA 提供。 [数据下载与许可](https://grass.osgeo.org/sampledata/north_carolina/) · [图层说明](https://www.grassbook.org/wp-content/uploads/grasslocations/nc_spm_08_contents.html)

## 数据与参数

- 从 [Shapefile 包](https://grass.osgeo.org/sampledata/north_carolina/nc_shape.zip) 取 `swwake_10m`、`roadsmajor` 和 `streams`，从 [GeoTIFF 包](https://grass.osgeo.org/sampledata/north_carolina/nc_rast_geotiff.zip) 取 `elevation` 和 `landclass96`。按下载文件的 NAD83 定义使用米制 `EPSG:32119`。
- 在 `swwake_10m` 内选取 30 km² 的矩形，坐标范围为东向 634000–640000 m、北向 218000–223000 m。筛选与外扩 900 m 范围相交的道路和河网，并将矢量导出为单层 GeoPackage。完整 DEM 保持原 1,500 × 1,350 的 10 m 网格，高程单位按 USGS NED 的米制说明确认。 [USGS 高程数据说明](https://www.usgs.gov/publications/national-map-elevation)
- 把 `landclass96` 的 `developed` 类别（值 `1`）转成建成区多边形。该图层反映历史土地分类。在保存的 QGIS 工程中绑定各角色，道路字段选 `ROAD_NAME`，类别值填 `I-40`。面积拓扑检核使用 1 m² 容差，作为本次流程测试的数值阈值。 [GRASS 类别说明](https://grass.osgeo.org/grass-stable/manuals/r.category.html)

## 结果

| 版本 | 条件 | 候选面积 | 要素 | 复用节点 |
| --- | --- | ---: | ---: | ---: |
| V1 | 坡度小于 15°、距 I‑40 不超过 500 m、排除开发用地 | 4,441,019.71 m² | 30 | 0 |
| V2 | 在 V1 基础上排除距河网 100 m 以内区域 | 1,395,245.03 m² | 63 | 7 |

两轮均通过空间校验并生成网页地图。V2 减少 3,045,774.68 m²。人工确认前的执行请求被拒绝，修订需确认河网覆盖，输入工程、图层及下载包的 SHA-256 在运行前后相同。面积和候选范围用于软件验收。

首次使用完整 DEM 时，逐像元转面生成了约 200 万个中间要素，合并阶段超过了 120 秒限制。GDAL 3.11+ 路径把同值相邻像元直接转为区域面，并由 QGIS 修复几何。同一 DEM 的坡度掩膜中间层降为 29 个要素，复测 V1 和 V2 分别约 24 秒和 15 秒。旧 GDAL 环境沿用 QGIS 逐像元流程，处理高分辨率 DEM 时宜先按研究范围裁切并保留计算缓冲。
