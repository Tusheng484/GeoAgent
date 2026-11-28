# GeoPilot 遥感模块

## 在线影像与地点变化

接入模型后，发送「看看武汉东湖 2023 和 2024 年 10 月的卫星影像变化」。GeoPilot 提取地点和时间，检索 Earth Search Sentinel-2 L2A Collection 1，并优先推荐同一瓦片内云量较低的两景。只有年份时，工作台会建议同一月份供用户核对，历史年份默认 10 月。可在指令中给出完整日期窗口（如 `2024-07-12 至 2024-07-15`）、WGS84 矩形、场景云量上限和 10 米或 20 米网格。分别指定两期的年月时，各自使用对应的月份。工作台显示实际检索日期、场景、范围和处理参数，确认后开始计算。使用离线规则时，工作台提供检索表单。公开地名通过 Photon 查找候选，重名地点需要选择。点状地点默认取周边约 6 × 6 km，也可填写 WGS84 矩形。 [Earth Search 集合文档](https://github.com/Element84/earth-search/blob/main/docs/collections/sentinel-2-l2a.md) · [Photon](https://github.com/komoot/photon)

每期读取 B02、B03、B04、B08、B11、B12 和 SCL 的研究区 COG 区块。GDAL 按首期 UTM 投影生成共同 10 m 或 20 m 网格。最近邻重采样保留原始光谱样本和 SCL 分类。10 m 输出中的 20 m 波段保持原生 20 m 的空间信息。工作台限每次最多两景及 200 万目标网格像元。整景下载通过独立工具执行。 [GDAL Warp 参数](https://gdal.org/en/stable/api/python/utilities.html#osgeo.gdal.WarpOptions)

反射率按每个 STAC 资产的 `DN × scale + offset` 解码，SCL 只保留植被（4）、裸地（5）和水体（6）。真彩色使用 B04/B03/B02，假彩色使用 B08/B04/B03。指数包括 NDVI `(B08−B04)/(B08+B04)`、NDWI `(B03−B08)/(B03+B08)`、MNDWI `(B03−B11)/(B03+B11)` 和 NDBI `(B11−B08)/(B11+B08)`。指数排除负反射率和近零分母。变化为后期减前期，每个指数独立统计共同有效覆盖。结果适用于比较两次观测中的指数变化。水体面积、地物分类和长期变化趋势需要另外确定分析方法。

成果目录含逐期反射率、SCL、两种彩色合成、各指数与双期差值，以及 `imagery.json` 和 `imagery.qgz`。`.qgz` 使用相对路径，移动时请保留同目录中的 GeoTIFF。

| Python 工具 | CLI 子命令 | 输入与成果 |
| --- | --- | --- |
| `search_imagery` | `imagery search` | WGS84 范围、起止日期和整景云量上限，返回候选场景 |
| `inspect_imagery` | `imagery inspect` | 场景 ID，返回日期、瓦片云量、EPSG、波段原生分辨率、比例、偏移和 NoData |
| `download_bands` | `imagery download` | 场景 ID 与波段列表，下载指定完整 COG |
| `read_cog_subset` | `imagery subset` | 场景、波段及 WGS84 范围，输出带原始标定的 GeoTIFF |
| `prepare_imagery` | `imagery prepare` | 一至两景与 WGS84 范围，生成公共网格、掩膜和变化结果 |
| `load_to_qgis` | `imagery load` | 本机 GeoTIFF 目录，生成加载了影像的 `.qgz` |

```powershell
$env:PYTHONPATH = (Join-Path $PWD 'src')
$qgis = 'D:\software\QGIS'
python -m geopilot imagery search --bbox 114.34 30.52 114.44 30.59 --start 2023-10-01 --end 2023-10-31 --max-cloud 20
python -m geopilot imagery inspect S2B_T50RKU_20231016T030832_L2A
python -m geopilot imagery prepare S2B_T50RKU_20231016T030832_L2A S2A_T50RKU_20241025T030422_L2A --bbox 114.34 30.52 114.44 30.59 --qgis-root $qgis --qgis-project --output outputs/east-lake-run
```

要从已下载的完整波段读取，可把 `imagery download` 的输出设为 `下载根目录/<场景 ID>`，然后为 `subset` 或 `prepare` 指定 `--source-dir 下载根目录`。

## 本地影像与批量导入

在浏览器点击「上传空间数据」，可一批选择 GeoTIFF、GeoJSON 或单图层 GeoPackage。单个会话最多 20 个文件，单文件最多 256 MiB，合计 1 GiB。GeoPilot 把文件保存到本机工作区，建立独立工程并核对空间图层。API 模型根据图层名、类型、字段、波段和 CRS 等有限元数据安排任务。

本地影像支持单景 NDVI 和双期 NDVI 变化。有明确的 B04/B08 波段描述时，可自动填入波段编号。有两个日期时按日期排序。针对未预处理数据，在预览前确认波段、反射率编码和有效掩膜。也可通过「用合成影像体验」复现完整流程。

生成方案时，GeoPilot 会检查影像能否用于计算，并显示像元网格、波段比例、偏移与 NoData。确认后，本机 QGIS/GDAL 生成结果。单景输出 NDVI 和有效像元统计。双期另外输出 B−A、阈值分级和质量报告，网页显示共同有效像元、缺测和各类计数。双期也可通过下文的 CLI 执行。各任务采用同一套输入快照、运行记录与缓存。

## 本地 NDVI 输入要求

- 本地多波段 GeoTIFF 需要正北向像元网格及米制投影。双期使用两个已经对齐的独立文件，CRS、尺寸与仿射网格必须一致。错位时需先准备对齐的反射率数据和有效掩膜。
- 核对两期红光和近红外波段，从 1 开始编号，两期顺序可以不同。输入使用可比较的反射率，或保留正确的波段比例、偏移和 NoData 元数据。GeoPilot 先按元数据标定，再计算指数。 [GDALRasterBand](https://gdal.org/en/stable/doxygen/classGDALRasterBand.html) · [Sentinel-2 产品文档](https://sentiwiki.copernicus.eu/web/s2-products)
- 本地 NDVI 读取 GeoTIFF 内部有效掩膜或 NoData。云、云影及其他业务排除需要写入输入影像的有效掩膜。通过公开 Sentinel-2 工具获取的结果可使用该流程生成的 SCL 掩膜与对齐反射率产品。
- 假设 A 为早期、B 为后期。程序按角色执行，不从文件名推断日期。正差是 NDVI 增长，负差是 NDVI 减少；这不等于土地用途、地类或行政范围变化。

## 一次本机复现

从工程根目录执行。生成器完全离线，准备两幅 4×4 合成影像、任务配置和独立预期值 expected.json。同名样例目录已存在时请另外起名。计算工作区与输入目录分离，QGIS 根目录按本机安装位置调整。

```powershell
$env:PYTHONPATH = 'src;.'
$sample = "$env:TEMP\geopilot-1.0-ndvi-inputs"
$work = "$env:TEMP\geopilot-1.0-ndvi-work"
python -B scripts/demo_remote_sensing.py $sample --qgis-root 'D:\software\QGIS'
python -B -m geopilot remote-sensing plan --context "$sample/context.json" --intent "$sample/intent.json"
python -B -m geopilot remote-sensing run --context "$sample/context.json" --intent "$sample/intent.json" --workspace $work --qgis-root 'D:\software\QGIS' --cache
```

两份 JSON 都可以复制后编辑。Context 绑定 `scene_a` 与 `scene_b` 两个 raster 角色、相对于 Context 的本地路径、CRS 和数据版本；Intent 指定数据 ID、两个波段号和变化阈值。发行版样例的波段顺序及阈值见生成的 intent.json。下列是另一种两期波段顺序不同的结构示意，应用时核对实际资产。

```json
{
  "task": "ndvi_change",
  "scene_a": {"dataset_id": "early", "red_band": 1, "nir_band": 2},
  "scene_b": {"dataset_id": "late", "red_band": 2, "nir_band": 1},
  "threshold": 0.3
}
```

每次运行产生独立的 `run.json`，其中列有五项成果的文件位置和摘要。验证报告说明实际的波段比例、偏移、掩膜、共同有效像元、未知像元及类别统计。先剔除无效观测，再做逐像元比较；保留有效的零变化，不拿它填缺测。接受的 NDVI 定义是 (NIR−Red)/(NIR+Red)；近零分母和不合格反射率被标记为无效。运行失败时依据清单查原因，不使用未列入成果的中间文件。

直接运行下列独立集成测试可重新生成源影像并检查实际产物及缓存：

```powershell
$env:GEOPILOT_RS_QGIS_ROOT = 'D:\software\QGIS'
python -B -m unittest tests.test_remote_sensing_demo -v
python -B -m unittest tests.integration.test_remote_sensing_workflow -v
```

发行版离线样例预期有 12 个共同有效像元（1200 m²）、4 个未知像元；减少、稳定、增加分别为 3、6、3 个。真实 GDAL 合成验证还覆盖：相同反射率用不同编码解码后差值为零；两期各有 13/16 个有效像元、共同有效 10/16；网格偏移不能参与比较。任务工作流的 2×2 样例有 3 个共同有效像元和 1 个未知像元，分类为 2 个减少、1 个增加；第二次复算复用四幅栅格，仍重新通过质量校验。输入文件摘要保持不变。

## 投影网格面积

在已确认线性单位的投影网格上，另提供投影平面网格面积：每像元面积为仿射变换的面积行列式绝对值乘单位到米的转换系数平方，再乘各类像元数。它不是实地或椭球面积；经纬度栅格不报平方米。双期无共同观测时状态为 `no_valid_overlap`，不报告测得的增减。
