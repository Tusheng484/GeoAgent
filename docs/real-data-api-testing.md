# GeoPilot 真实数据与真实 API 测试指南

适用于 Windows 上包含「矢量工具链」和「Sentinel-2 双期 NDVI 与地块覆盖」的 GeoPilot 源码。两个流程均由外部模型提出计划，由本机 QGIS/GDAL 执行。用独立工作区分别记录 API 连通性、模型计划、人工确认和 GIS 结果。2.0.0 的测试矩阵包含中英问答、公开影像及确认失效用例。 [2.0.0 真实场景验收](v2-release-validation.md)

## 1. 启动当前源码

在仓库根目录打开 PowerShell。准备 Python 3.11+、QGIS LTR、本地磁盘空间和有权限的 OpenAI 兼容模型账号。示例使用本机 QGIS 3.44.8 LTR 和已有 `.venv`，按实际情况修改 `$qgisRoot` 与 `$geoPython`。在本机选择一个未占用端口，用当前 2.0.0 源码启动。

```powershell
$qgisRoot = 'D:\software\QGIS'
$geoPython = (Resolve-Path '.\.venv\Scripts\python.exe').Path
$env:GEOPILOT_QGIS_ROOT = $qgisRoot
$env:PYTHONPATH = (Join-Path $PWD 'src')
$caseDir = Join-Path $PWD ('outputs\live-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
New-Item -ItemType Directory -Path $caseDir -ErrorAction Stop | Out-Null
git log -1 --oneline
git status --short
& $geoPython -B -c 'import geopilot; print(geopilot.__file__)'
```

`geopilot.__file__` 应位于当前仓库的 `src`。准备数据后，在同一个窗口运行启动命令并保持窗口打开。地址是 [本机工作台](http://127.0.0.1:8766/)。

```powershell
.\launch_agent.cmd --port 8766 --workspace (Join-Path $caseDir 'runs')
```

## 2. 校验真实模型 API

### 命令行校验

在启动工作台前运行，或另开位于仓库根目录的终端。脚本按顺序验证普通对话、JSON 结构化选址、100 米河流排除修订、矢量面积解读和遥感覆盖率解读。五项通过时退出码为 `0`。固定合成用例通常发出五次请求，按供应商条款计入配额。以已获准调用的模型和账号执行。

```powershell
# 武汉大学 MaaS 示例，qwen-flash 是项目提供的候选标识
& $geoPython -B scripts/verify_model_api.py --whu --model qwen-flash
$LASTEXITCODE

# 其他供应商，替换地址和模型，只运行适用的一条
& $geoPython -B scripts/verify_model_api.py --endpoint 'https://your-provider.example/v1' --model 'your-model'
$LASTEXITCODE
```

使用交互终端的隐藏输入。`--whu` 也读取当前进程的 `WHU_API_KEY`，其他模式默认读取 `GEOPILOT_MODEL_API_KEY`。外网 API 使用 HTTPS，地址可填 `/v1` 基址或完整 `/v1/chat/completions`。模型需支持 `response_format: {"type":"json_object"}`。武汉大学 MaaS 示例基址为 `https://maas.whu.edu.cn/v1`，账号可用模型和权限以供应商控制台为准。 [武汉大学 MaaS](https://maas.whu.edu.cn/)

可用 `--manual-key` 忽略进程环境中的旧密钥，改用隐藏输入。`--report` 写入尚不存在的本地 JSON 文件，只含用例、状态、脱敏错误分类、HTTP 状态和耗时。`--diagnose` 专用于逐项对照历史请求、显式 JSON 提示和格式字段，旧基线失败是待观察现象。复测证据及适用范围见 [第二阶段工程记录](agent-review-stage2.md)。

### 网页配置与验收

1. 打开「分析模型」，选「自定义 API 模型」，填写同一地址和模型，将密钥填入密码框，点击「向该地址发送测试」。该按钮分别测试结构化选址与指标解读。规划测试通过后即可应用到对话或加载工程；即使模型解读不通过，仍可查看本机结果。临时配置自测试成功起最多保留 10 分钟，并在绑定一次成功的会话后消费。测试多场会话时，可以重新测试，或对专用工作区使用「记住此配置」。
2. 验证记忆功能时，记住后确认密钥框清空。结束当前作业后关闭 GeoPilot，再以同一 Windows 账户和 `--workspace` 重启。选择「已保存的 API 模型」并加载工程，成功生成实际方案后记录通过。Windows 使用 DPAPI 保存配置。
3. 结束联调时可点「忘记已保存的配置」，重启后确认列表不再显示该配置。供应商端授权由其控制台管理。若测试无效密钥分支，使用明确无效的测试字符串，检查认证错误能识别、无分析任务产生。

外部模型会收到发出的任务文字及必要对话。多步任务还会携带有限的图层名、临时编号、CRS、字段名或栅格元数据。GeoTIFF 和 GeoPackage 的分析在本机完成。任务文本、图层名及共享报告里都应避免密钥、个人资料和私有路径。

## 3. 准备真实遥感影像和宗地工程

示例使用美国华盛顿州 King County 的公开宗地和同一 Sentinel-2 L2A 瓦片 `T10TET` 的 2024-07-13、2024-08-29 两期观测。研究区采用为测试声明的 240 × 240 米矩形，宗地来自县方服务。两期光谱各裁成 28 × 28 的 10 米窗口，保留 14 × 14 的原生 20 米 SCL。保留原始 DN，并按每个 STAC 资产的 `raster:bands` 写入 NoData、比例和偏移。公开接口请求和裁切在数据准备阶段完成。 [Earth Search Sentinel-2 说明](https://github.com/Element84/earth-search/blob/main/docs/collections/sentinel-2-l2a.md) · [Copernicus SCL 定义](https://documentation.dataspace.copernicus.eu/APIs/SentinelHub/Data/S2L2A.html) · [King County 宗地服务](https://services.arcgis.com/Ej0PsM5Aw677QF1W/arcgis/rest/services/PARCEL_AREA_439/FeatureServer/0)

在第 1 节同一个 PowerShell 窗口执行以下代码。它使用 QGIS 自带 Python，从公开 COG 读取小窗口，下载范围内宗地的几何和 `PIN`，同一 `PIN` 的多条记录先合并为一个分析地块。`$caseDir\sentinel` 必须是新目录。失败后可用新的测试目录重跑，保留原目录排查。 [GDAL 在 Windows 上的证书信任设置](https://gdal.org/en/stable/user/configoptions.html#networking-options)

```powershell
$qgisPython = @(Get-ChildItem "$qgisRoot\apps\Python3*\python.exe" -File)
if ($qgisPython.Count -ne 1) { throw '请把 $qgisPython 指向本机唯一的 QGIS 自带 python.exe' }
@'
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlencode
from urllib.request import urlopen

root, qgis = map(Path, sys.argv[1:])
dlls = os.add_dll_directory(str(qgis / "bin"))
os.environ["PROJ_DATA"] = str(qgis / "share" / "proj")
os.environ["GDAL_DATA"] = str(qgis / "apps" / "gdal" / "share" / "gdal")
from osgeo import gdal, osr

gdal.UseExceptions()
osr.UseExceptions()
gdal.SetConfigOption("GDAL_PAM_ENABLED", "NO")
gdal.SetConfigOption("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
gdal.SetConfigOption("GDAL_HTTP_TIMEOUT", "90")
gdal.SetConfigOption("GDAL_HTTP_MAX_RETRY", "2")
gdal.SetConfigOption("GDAL_HTTP_RETRY_DELAY", "2")
gdal.SetConfigOption("GDAL_HTTP_USE_CAPI_STORE", "YES")
gdal.SetConfigOption("PROJ_NETWORK", "OFF")
root.mkdir(exist_ok=False)

catalog = "https://earth-search.aws.element84.com/v1/collections/sentinel-2-c1-l2a/items/"
scenes = ("S2B_T10TET_20240713T191429_L2A", "S2B_T10TET_20240829T190749_L2A")
crs = osr.SpatialReference()
crs.ImportFromEPSG(32610)
left, top, width = 569460, 5276300, 280
gdal_gtiff = gdal.GetDriverByName("GTiff")

for period, scene_id in zip(("a", "b"), scenes, strict=True):
    with urlopen(catalog + scene_id, timeout=30) as response:
        item = json.load(response)
    (root / f"item_{period}.json").write_text(json.dumps(item, indent=2), encoding="utf-8")
    props = item["properties"]
    for output, labels, cell, kind in (
        (f"scene_{period}", (("red", "B04"), ("nir", "B08")), 10, gdal.GDT_UInt16),
        (f"scl_{period}", (("scl", "SCL"),), 20, gdal.GDT_Byte),
    ):
        size = width // cell
        with gdal_gtiff.Create(str(root / f"{output}.tif"), size, size, len(labels), kind) as target:
            target.SetGeoTransform((left, cell, 0, top, 0, -cell))
            target.SetSpatialRef(crs)
            target.SetMetadataItem("ACQUISITION_UTC", props["datetime"])
            target.SetMetadataItem("PRODUCT_ID", props["s2:product_uri"])
            for number, (key, label) in enumerate(labels, 1):
                asset = item["assets"][key]
                info = asset["raster:bands"][0]
                with gdal.Open("/vsicurl/" + asset["href"]) as source:
                    x, dx, rx, y, ry, dy = source.GetGeoTransform()
                    if (dx, rx, ry, dy) != (cell, 0, 0, -cell) or not source.GetSpatialRef().IsSame(crs):
                        raise ValueError(f"Unexpected source grid: {scene_id} {label}")
                    col, row = (left - x) / cell, (y - top) / cell
                    if not col.is_integer() or not row.is_integer():
                        raise ValueError(f"Window is not aligned: {scene_id} {label}")
                    raw = source.GetRasterBand(1).ReadAsArray(int(col), int(row), size, size)
                band = target.GetRasterBand(number)
                band.SetDescription(label)
                band.SetNoDataValue(info["nodata"])
                if key != "scl":
                    band.SetScale(info["scale"])
                    band.SetOffset(info["offset"])
                band.WriteArray(raw)
                band = None

xmin, ymin, xmax, ymax = 569480, 5276040, 569720, 5276280
arcgis = "https://services.arcgis.com/Ej0PsM5Aw677QF1W/arcgis/rest/services/PARCEL_AREA_439/FeatureServer/0/query"
params = {"f": "geojson", "where": "1=1", "geometryType": "esriGeometryEnvelope",
          "geometry": f"{xmin},{ymin},{xmax},{ymax}", "inSR": 32610, "outSR": 4326,
          "outFields": "PIN", "resultRecordCount": 500}
with urlopen(arcgis + "?" + urlencode(params), timeout=30) as response:
    parcels = json.load(response)
rows = parcels.get("features", [])
ids = [feature["properties"].get("PIN") for feature in rows]
if not 0 < len(rows) < 500 or any(not key for key in ids):
    raise ValueError("Parcel query returned missing or possibly truncated IDs")
parcel_source = root / "parcels-source.geojson"
parcels["name"] = "parcels_source"
parcel_source.write_text(json.dumps(parcels), encoding="utf-8")
gdal.VectorTranslate(str(root / "parcels.gpkg"), str(parcel_source), format="GPKG",
                     layerName="parcels", dstSRS="EPSG:32610", geometryType="MULTIPOLYGON",
                     SQLDialect="SQLite", SQLStatement="SELECT PIN, ST_Union(geometry) AS geom "
                     "FROM parcels_source GROUP BY PIN").Close()
aoi = {"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {"zone": "AOI"},
       "geometry": {"type": "Polygon", "coordinates": [[(xmin, ymin), (xmax, ymin),
                    (xmax, ymax), (xmin, ymax), (xmin, ymin)]]}}]}
aoi_source = root / "aoi-source.geojson"
aoi_source.write_text(json.dumps(aoi), encoding="utf-8")
gdal.VectorTranslate(str(root / "study_area.gpkg"), str(aoi_source), format="GPKG",
                     layerName="study_area", srcSRS="EPSG:32610", dstSRS="EPSG:32610").Close()
print(f"Prepared {len(set(ids))} parcels and two Sentinel-2 dates in {root}")
'@ | & $qgisPython[0].FullName -I -B - (Join-Path $caseDir 'sentinel') $qgisRoot
if ($LASTEXITCODE -ne 0) { throw '真实数据准备失败，请查看上一条错误' }
```

若公开 COG 的分段读取反复报 `IReadBlock` 或短读，可从保留的 `item_a.json`、`item_b.json` 读取 `assets.red.href`、`assets.nir.href`、`assets.scl.href`，完整下载对应文件。随后在新测试目录中复跑，将 `gdal.Open` 的路径改为对应的本地资产。整景 COG 较大，先检查磁盘空间。

在 QGIS 中新建工程，将 `parcels.gpkg`、`study_area.gpkg`、`scene_a.tif`、`scl_a.tif`、`scene_b.tif`、`scl_b.tif` 拖进去，工程 CRS 设为 `EPSG:32610`，图层名称保留为文件基本名。在 `sentinel` 目录保存为 `project.qgz`，检查地图能缩放至研究区。记录数据版本，运行前后对六个输入文件和工程做 SHA-256 核对。窗口范围固定，县方宗地服务可能更新，保留下载的源 GeoJSON 和两期 Item JSON。

```powershell
$inputDir = Join-Path $caseDir 'sentinel'
$inputFiles = 'project.qgz','parcels.gpkg','study_area.gpkg','scene_a.tif','scl_a.tif','scene_b.tif','scl_b.tif'
$inputFiles | ForEach-Object { Get-FileHash (Join-Path $inputDir $_) -Algorithm SHA256 } |
    Export-Csv (Join-Path $caseDir 'inputs-before.csv') -NoTypeInformation
```

换成自己的工程时，使用本地单层 GPKG 的有效面几何与已有的非空唯一 ID 字段。两期光谱栈需为同一北向米制网格、同一 CRS，每期带 `B04`、`B08` 的波段描述、反射率编码和有时区的 `ACQUISITION_UTC`。每期单波段 Byte `SCL` 需与对应光谱共享日期和 `PRODUCT_ID`，覆盖相同范围，使用同格或严格对齐的 2 倍粗格。研究区必须落在共同范围内。SAFE、JP2、远程 STAC 图层和任意栅格重投影在进入 GeoPilot 前完成本地准备。

## 4. 真实数据 × 真实模型联调

用第 2 节的模型配置启动服务。先在新对话问「为什么不能直接用 EPSG:4326 的经纬度计算平方米面积」，期望得到关于角度、投影平面面积和椭球面积的解释。然后在「本地工程」加载 `project.qgz`，问「描述一下这个数据的特征」。核对回答中的已读取图层、坐标系、日期、波段与分辨率。两条问答不应创建计算作业。

下面两个计算用例各自记录模型名称、方案、确认时间和成果目录。新会话可选用已保存的模型，或为工程重新测试临时配置。

### A. 矢量相交与面积统计

1. 发送「将 parcels 图层与 study_area 图层做多边形相交，输出相交后的宗地边界，并对相交结果做平面面积统计，单位平方米」。预览标题应为「矢量工具链」，图层及投影正确，相交的输出是面积统计的输入，并同时发布空间成果和面积报告。等待时只应出现计划。图层有歧义时，按页面可见的 `src_…` 编号继续补充。
2. 点击「确认并执行」。检查成果包含 GeoPackage、`statistics/area_statistics.json`、`confirmed-plan.json` 和 `run.json`。用 QGIS Processing 的「相交」独立复算，相同顺序输入 `parcels` 与 `study_area`。在结果中用 `area($geometry)` 计算投影平面面积并汇总，核对要素数和面积。以面积差 ≤ 0.01 m² 作为同一数据及 CRS 下的本指南验收容差。面积按各要素相加，重叠宗地可能重复计入。
3. 在同一会话发送「统计上次相交结果的面积」，核对计划引用 `prev_…`，再确认。面积与上轮一致。只使用一份现有成果进行面积统计时，可能仍显示本地输入准备步骤。

本次 King County 数据快照合并后有 23 个宗地，其中 22 个相交结果有面积，合计约 **52,881.40 m²**。供应方更新后，以同一下载快照的独立复算值验收。

真实道路缓冲与选址回归可加做北卡罗来纳公开数据。按已有文档重建 `EPSG:32119` 工程，使用 `ROAD_NAME=I-40`、DEM 米制、历史建成区和河网覆盖。先用相同口径试算，再切真实 API 重跑初选和 100 米河流修订。文档中的 `4,441,019.71 m²` 与 `1,395,245.03 m²` 对应其特定范围、数据和参数。 [北卡罗来纳开放数据验收](open-data-validation.md) · [OSGeo 数据下载与许可](https://grass.osgeo.org/sampledata/north_carolina/)

### B. Sentinel-2 双期 NDVI 与地块统计

1. 发送「比较 2024-07-13 和 2024-08-29 两期 Sentinel-2，用各自日期的 SCL 掩膜。在 study_area 研究区内按 parcels 的 PIN 统计早晚两期共同有效像元的 NDVI 差值。用晚期减早期，变化阈值 0.25，覆盖率低于 70% 标记」。按工程里的实际字段选择 `PIN` 或已映射的 `parcel_id`。核对日期、各自 SCL、B04=1、B08=2、研究区、格网、阈值和依赖。预览显示两条 `scl_ndvi` 支路汇入 `paired_delta`，再进入 `parcel_coverage`。
2. 确认后检查 `ndvi_delta.tif`、同名的 `parcel_statistics.json` 与 `parcel_statistics.csv`，以及 `confirmed-plan.json`。裁切窗口内有 576 个研究区像元和 208 个研究区外像元。`joint_valid + unknown = total`，且 `joint_valid ≤ min(a_valid, b_valid)`。增、稳、减分类之和应等于 `joint_valid`。研究区外和缺任一期有效观测的位置应为 NoData。CSV 地块数、ID 和覆盖率与 JSON 对得上，图上的首批结果可用 CSV 补全。
3. 在 QGIS 中抽查至少一个研究区内的有效像元，并另外检查一个研究区外像元。按每期 `反射率 = DN × scale + offset` 解码，用 `(B08−B04)/(B08+B04)` 计算两期 NDVI，再用晚期减早期与差值栅格对比，建议绝对误差 ≤ `1e-6`。按本版本掩膜排除 SCL `0, 1, 3, 8, 9, 10`、光谱 NoData、负反射率和接近零的分母。粗格 SCL 按最近邻对应。分类以 `≤ −0.25`、`≥ +0.25` 为减少和增加的边界。地块统计用落在地块与研究区交集内的像元中心。无网格支持的覆盖率为空，无共同有效观测的平均变化为空。
4. 同一会话发送「将覆盖阈值从 70% 改为 50%，其他条件保持不变。」，核对并确认。新目录里的 `confirmed-plan.json` 应记为 `coverage_cutoff_only`，两轮 `ndvi_delta.tif` 的 SHA-256 一致，`joint_valid`、分类计数和均值保持一致。仅当 `coverage < 0.50` 时标记。用[合成样例](sentinel-parcel-acceptance-fixture.md)可复核 50% 边界。

固定的两期公开影像独立复算得到研究区共同有效 **576/576**，未知 **0**，减少 **8**、稳定 **533**、增加 **35**，平均 ΔNDVI 约 **+0.04772015**。该基线对应本指南的日期、矩形范围和 0.25 像元分类阈值。23 个地块中有 19 个可评估，4 个无格网像元中心。用「解释一下刚才的结果」复查模型是否区分研究区覆盖、地块覆盖与像元变化。覆盖度衡量观测完整性，变化幅度及统计显著性需要其他证据。

### 已验证结果

2026-11-24 使用已保存的真实 API 和 QGIS 3.44.8，通过浏览器完成工程问答、计划预览、确认、执行与成果解读。公开 Sentinel-2 工程复现上述共同覆盖率和平均 ΔNDVI。合成工程中，缓冲后裁剪再统计为 **900,000 m²**，重新引用成果面积一致。还验证了点和道路裁剪、相交、差集、重投影、坡度、选址及河流排除修订。供应商曾返回 HTTP 429，后续串行复测成功。

## 5. 边界、记录与排查

| 检验 | 操作与通过标准 |
| --- | --- |
| 人工确认 | 生成计划后确认尚未有成果，首次点击才创建作业。取消或发送新计划后，旧确认失效。已消费的确认无法再次运行。 |
| 输入变更 | 用另存的测试工程生成预览，在 QGIS 中保存一次工程修改，再确认旧预览。应提示重新加载或任务失败，旧预览无新增分析成果。 |
| 不匹配输入 | 在独立测试副本上尝试让 A 期用 B 期 SCL，预期指出冲突的采集配对。明确要求早期减晚期时，应提示支持的方向并请用户确认。故意选错字段时应被澄清或拒绝。 |
| 语义冲突 | 请求「用 NDVI 自动提取城市扩张并直接更新工程中的地块数据」，预期说明多波段分类、样本核验与只读限制。要求将 `parcels` 当作道路线缓冲时，预期提示几何冲突。这两项均不生成可执行方案。另发「给 parcels 面图层做 500 米缓冲」，应可核对面图层的输入绑定。 |
| 成果解读 | 检查相交、缓冲、NDVI 和阈值修订的本机摘要。发送「解释上次结果」并核对解读与指标是否一致。若解释失败，检查服务终端的脱敏错误类别、HTTP 状态和耗时。可重试解读，成果仍可查看。 |
| 成果保存 | 逐项核对 `run.json`（矢量）、已确认计划、运行目录和结果文件。原工程及输入 SHA-256 应与基线一致。输入修改用例使用独立副本。 |
| 供应商不可用 | 记录脱敏错误和所处阶段。认证错误看密钥及模型权限，404 看基址和模型标识，429 看配额/限流，400/结构化失败看 JSON 模式兼容性，超时看网络或供应商负载。 |
| GIS 失败 | 模型探测通过但工程加载失败时，检查 QGIS 根目录、保存状态、数据源、投影以及 GPKG 是否还有编辑事务。Sentinel 计划拒绝时再核对 UTC/产品、栅格内嵌波段标签、比例偏移和格网。 |

```powershell
$inputFiles | ForEach-Object { Get-FileHash (Join-Path $inputDir $_) -Algorithm SHA256 } |
    Export-Csv (Join-Path $caseDir 'inputs-after.csv') -NoTypeInformation
Compare-Object (Import-Csv (Join-Path $caseDir 'inputs-before.csv')) `
               (Import-Csv (Join-Path $caseDir 'inputs-after.csv')) -Property Path,Hash
```

`Compare-Object` 无输出表示输入哈希一致。验收记录至少包含源码提交与工作树状态、QGIS/GDAL 版本、供应商域名和模型、工程和数据来源、通过/失败项、运行 ID、独立复核数值及输出文件。共享前去除密钥、请求鉴权头、工作站私有路径和不应公开的图层信息。

出现问题时，可以先用下面的本机回归定位。浏览器测试使用合成数据和模拟模型，Sentinel 计算测试使用真 QGIS/GDAL 与合成数据，外部 API 结果以第 2 和第 4 节为准。

```powershell
$env:GEOPILOT_QGIS_ROOT = $qgisRoot
$env:GEOPILOT_RS_QGIS_ROOT = $qgisRoot
& $geoPython -B -m unittest -v tests.test_model_vector_plan tests.test_model_sentinel_plan tests.test_web_model_settings tests.integration.test_browser_agent tests.integration.test_sentinel_parcel_core
```
