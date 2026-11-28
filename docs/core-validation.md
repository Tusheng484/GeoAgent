# GeoPilot 核心流程验收记录

当前交付版本为 2.0.0。本机基准使用 Windows、QGIS 3.44.8 LTR、GDAL 3.12.2、PROJ 9.8.0。以下选址结果来自米制投影的合成工程。真实数据和供应商的结果及复现流程见 [2.0.0 验收](v2-release-validation.md) 与 [联调指南](real-data-api-testing.md)。

## 已验收的路径

- **M0 桌面桥接**：在隔离 QGIS 工程中从 GeoPilot 发出真实 stdio MCP 请求，再连接本机 QGIS 插件。连续三轮通过工程读取、图层分页和成果加载；最终 55 层，错误令牌被拒绝。工程、源文件和已校验成果的 SHA-256 未变化。单项耗时 33.677 s。
- **M1 初始选址**：在固定意图与图层绑定下，从结构化计划运行真实 QGIS Processing，执行坡度小于 15°、主干道 500 m 缓冲及现有建设区排除。合成参考结果为 670,000 m²；用独立参考几何验证双向差异不超过 0.01 m²。另用坡度栅格验证 0°、14.999°进入，明确排除恰好 15°、15.001°、NoData 和陡坡。检查原 DEM 有效掩膜，防止工具产生的坡度填值误纳入候选区。
- **M2 多轮修订**：以 V1 为父版本增加 100 m 河流中心线排除；以 V2 为父版本把道路距离放宽到 800 m 并按面积降序，保留河流限制。同一合成数据上与禁用缓存的完整重算对照。
- **M3 空间校验**：以米制投影、明确的面积容差校验候选几何与范围，检查道路、坡度掩膜、建设区、河流排除及 V2 父版本子集关系。合法空候选可通过；不通过则拒绝激活，保留诊断。
- **QGIS 侧栏**：隔离 QGIS 已验证从结构化文件发起 V1、使用显式父版本运行 V2 和 V3、在后台处理期间继续操作 Qt 界面，以及对比并加载两份已验证的只读成果。侧栏也能从当前已保存的工程生成选址 Context。见[侧栏安装和使用](qgis-sidebar.md)。
- **浏览器工作台**：回归覆盖模型澄清、方案确认、批量上传、缓冲、相交、面积复算，以及引用上一轮几何结果。1.5 的回归还覆盖本机完成摘要、模型解释遇到 HTTP 429 或无效 JSON、重试解释、投影与面积问答、分类和回写边界。模型响应使用模拟服务，GIS 计算使用本机 QGIS。
- **遥感**：本地 NDVI 验证反射率编码、共同有效像元、分级和错位网格。Sentinel 地块样例验证各期 SCL、复查过期方案、带「其他条件保持不变」的阈值修订和差值哈希复用。公开影像检索与处理另按[遥感指南](remote-sensing.md)验收。

1.5 使用联调指南中的 King County 公开宗地和两期 Sentinel-2 本地快照复测。覆盖阈值从 70% 调整为 50% 后，两轮差值栅格的 SHA-256 一致，研究区有 576 个共同有效像元，源工程与输入文件的 SHA-256 保持一致。模型使用模拟响应，GIS 运算由本机 QGIS/GDAL 完成。

| 修订 | 候选面积 | 工作流节点 | 实际复用 | 实际执行 | 与禁用缓存重算的对称差 |
| --- | ---: | ---: | ---: | ---: | ---: |
| V1 · 初选 | 670,000 m² | 9 | 0 | 9 | 与独立参考对比，见上文 |
| V2 · 排除河流 100 m | 470,000 m² | 11 | 7 | 4 | 0.00000000 m² |
| V3 · 道路 800 m | 570,000 m² | 11 | 4 | 7 | 0.00000000 m² |

V2、V3 的面积摘要与完整重算逐项相同。缓存命中引用原始运行和节点，并复核完整摘要；源数据哈希保持一致。以上面积及复用节点数只描述此合成测试，不代表通用精度或性能。V2 验收数据为河流中心线；河流面语义以水面及外侧距离为基准，勿互用。

## 本机复现

从项目根目录运行 PowerShell，按实际路径填写 QGIS 安装根目录：

```powershell
$env:PYTHONPATH = "$PWD\src;$PWD"
$env:GEOPILOT_QGIS_ROOT = 'D:\software\QGIS'
$env:GEOPILOT_M2_QGIS_ROOT = $env:GEOPILOT_QGIS_ROOT
$env:GEOPILOT_TEST_QGIS_ROOT = $env:GEOPILOT_QGIS_ROOT
$env:GEOPILOT_RS_QGIS_ROOT = $env:GEOPILOT_QGIS_ROOT

python -B -m unittest discover -s tests -v
```

若要留存三轮的候选图层、运行清单及 SQLite 版本库，另设已存在的目录为 `GEOPILOT_M2_EVIDENCE_ROOT`，运行 `python -B -m unittest tests.integration.test_revision_execution -v`。测试将在其下创建独立结果目录。部分直接导入 QGIS 或 GDAL 的测试需要 QGIS 自带的 Python，桌面桥接启用方式见[本地联调指南](qgis-local-setup.md)。报告时分列通过、失败与跳过项。

## CLI 版本化操作

使用合成样例，先在工程根目录生成一份独立的输入，再按顺序运行初始选址、河流排除和道路距离调整。实际运行会生成 GeoPackage、空间校验、面积摘要和 SQLite 版本记录。路径若已存在，建议换名，以免撞到先前的同名任务版本。

```powershell
$env:PYTHONPATH = 'src;.'
$qgis = 'D:\software\QGIS'
$fixture = 'build/suitability-cli-demo/inputs'
python -B -m examples.suitability.generate $fixture --qgis-root $qgis
$common = @('--workspace','build/suitability-cli-demo/workspace','--task','demo',
  '--qgis-root',$qgis,'--tolerance-m2','0.01','--tolerance-source','合成米制基准','--activate')
python -B -m geopilot revision init @common --revision V1 --context "$fixture/context.json" --intent "$fixture/intent.json"
python -B -m geopilot revision apply @common --parent V1 --revision V2 --context "$fixture/context.json" --river-dataset river_centerline --confirm-river-coverage
python -B -m geopilot revision apply @common --parent V2 --revision V3 --roads-within-m 800 --sort-area descending
python -B -m geopilot revision history --workspace 'build/suitability-cli-demo/workspace' --task demo
```

基准数据已知覆盖完整。实测时须检查数据覆盖研究区及外部缓冲距离后再确认。后续修订读取已验证的父版本快照。`--activate` 只切换本地版本库指针。河流面基准结果为 375,000 m²，中心线基准见上表。

## 工程评估

设施边界基准命中预期的 6/9 个点。严格坡度放宽到 <45° 后的候选面积为 570,000 m²，仅移除河流约束时为 770,000 m²，两轮增量结果均与完整重算一致。性能报告应记录环境、冷／热缓存配置和运行次数。见[评估复现指引](../tests/evaluation/README.md)。
