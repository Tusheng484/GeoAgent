# GeoPilot 遥感模块

浏览器工作台支持本地单景 NDVI 和双期 NDVI 变化。点击「遥感影像」，或在对话中指定单景或双期任务。填写本机 GeoTIFF 绝对路径、从 1 开始的红光和近红外波段号，并确认有效掩膜和反射率编码。可以先用「用合成影像体验」检查完整流程。双期任务还需要变化阈值。

生成方案时，GeoPilot 会检查影像能否用于计算，并显示像元网格、波段比例、偏移与 NoData。确认后，本机 QGIS/GDAL 生成结果。单景输出 NDVI 和有效像元统计。双期另外输出 B−A、阈值分级和质量报告，网页显示共同有效像元、缺测和各类计数。双期也可通过下文的 CLI 执行。各任务采用同一套输入快照、运行记录与缓存。

## 输入要求

- 本地多波段 GeoTIFF 需要正北向像元网格及米制投影。双期使用两个已经对齐的独立文件，CRS、尺寸与仿射网格必须一致。错位时需先准备对齐的反射率数据和有效掩膜。
- 用户核对两期红光和近红外波段，从 1 开始编号，两期顺序可以不同。使用可比较的预处理反射率，或保留正确的波段比例、偏移和 NoData 元数据。产品标定以实际资产的编码为准，已经转换为反射率的文件不要重复校正。GDAL 读取裸值时不会代做标定：[GDALRasterBand](https://gdal.org/en/stable/doxygen/classGDALRasterBand.html)。原始 Sentinel-2 L2A 适配待做；其编码参考 [Sentinel-2 产品文档](https://sentiwiki.copernicus.eu/web/s2-products)。
- 云、云影及其他业务排除必须在输入准备阶段落实到 GeoTIFF 的内部有效像元掩膜或 NoData，不自动识别云。外部旁文件、自动下载、跨传感器归一和未经许可的在线数据均不在首版范围。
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

另一个 4×4 合成场景（10 米网格）验收结果：总网格 1,600 m²，共同有效 1,000 m²，未观测 600 m²；按阈值分类，稳定 800 m²、增加 100 m²、减少 100 m²。此历史样例保留在项目旁 `GeoPilot-Archive/pre-1.0.0/build/remote-sensing-jaikenql/change_products`。这些数值只核对计算，不能解释成真实地区的植被面积变动。
