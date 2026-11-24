# 本地双期 Sentinel-2 地块验收样例

这是离线合成数据，用于下一阶段验收研究区、SCL 掩膜、NDVI 和地块统计。它不是 Sentinel-2 真实观测，不验证 SAFE/JP2 读取或 STAC。GeoPilot 网页流程会使用该样例验证本机 GeoTIFF / GeoPackage 分析。

## 生成

使用已装 GDAL 和 NumPy 的 Python，或在 Windows 指定 QGIS 安装目录。目标目录必须不存在，生成后打开其中的 project.qgs 查看六个本地图层。

~~~powershell
$sample = "$env:TEMP\geopilot-sentinel-parcels-sample"
python -B scripts/demo_sentinel_parcels.py $sample --qgis-root 'D:\software\QGIS'
~~~

- scene_manifest.json 记录可在影像中复核的 UTC 日期、B04/B08 波段号、比例、偏移、NoData、投影网格和每一期的 SCL。
- 两期光谱影像位于同一 4×4、10 米 EPSG:32650 网格。波段顺序和反射率编码不同。云 SCL=9 仅在早期，云影 SCL=3 仅在晚期，且分别与各期光谱 NoData 分开，让两种失效路径都能单独被检验。
- study_area.gpkg 取前三列像元；parcels.gpkg 的北、南地块均跨出研究区。按地块与研究区的交集，以像元中心计数。研究区外四个像元不记为缺测。
- scl_native_20m.tif 是独立的 2×2 分类栅格；expected.json 内还记录了它最近邻映射到 4×4 网格的类别矩阵。它不参与主用例的两期计算。

可按[网页验收步骤](browser-agent-guide.md#sentinel-2-双期-ndvi-与地块覆盖)加载此项目并执行。

## 预期结果

先用有效光谱值和对应日期的 SCL 获得每期有效像元，再按两期共同有效像元计算晚期减早期的 NDVI。变化分类阈值为 ±0.25（含边界计为增减），覆盖率低于 70% 才标记。

| 范围 | 像元总数 | 早期有效 | 晚期有效 | 共同有效 | 匹配覆盖率 | 平均 ΔNDVI | 低覆盖 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 研究区 | 12 | 10 | 11 | 9 | 75% | +0.083333… | 不适用 |
| 北地块 N | 6 | 4 | 5 | 3 | 50% | 0 | 是 |
| 南地块 S | 6 | 6 | 6 | 6 | 100% | +0.125 | 否 |

研究区内 3 个未知像元；其余像元减少、稳定、增加各为 1、5、3。如果分别求北地块两期有效像元的平均 NDVI 后再相减，会错误地得到 +0.225。expected.json 是手算验收预期值，不是 GeoPilot 的运行结果。
