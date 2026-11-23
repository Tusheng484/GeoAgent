# GeoPilot 核心流程验收记录

> 下列 1.0 以前的历史运行和报告中的 build/ 路径，对应项目旁 GeoPilot-Archive/pre-1.0.0/build/ 下的归档。命令中的新建工作区按本机实际路径调整。

日期：2026-11-23。测试在本机 Windows、QGIS 3.44.8 LTR、GDAL 3.12.2、PROJ 9.8.0 运行。数据为程序生成的米制投影合成样例，不对应真实建设审批或实地选址。

## 已验收的路径

- **M0 桌面桥接**：在隔离 QGIS 工程中从 GeoPilot 发出真实 stdio MCP 请求，再连接本机 QGIS 插件。连续三轮通过工程读取、图层分页和成果加载；最终 55 层，错误令牌被拒绝。工程、源文件和已校验成果的 SHA-256 未变化。单项耗时 33.677 s。
- **M1 初始选址**：在固定意图与图层绑定下，从结构化计划运行真实 QGIS Processing，执行坡度小于 15°、主干道 500 m 缓冲及现有建设区排除。合成参考结果为 670,000 m²；用独立参考几何验证双向差异不超过 0.01 m²。另用坡度栅格验证 0°、14.999°进入，明确排除恰好 15°、15.001°、NoData 和陡坡。检查原 DEM 有效掩膜，防止工具产生的坡度填值误纳入候选区。
- **M2 多轮修订**：以 V1 为父版本增加 100 m 河流中心线排除；以 V2 为父版本把道路距离放宽到 800 m 并按面积降序，保留河流限制。同一合成数据上与禁用缓存的完整重算对照。
- **M3 空间校验**：以米制投影、明确的面积容差校验候选几何与范围，检查道路、坡度掩膜、建设区、河流排除及 V2 父版本子集关系。合法空候选可通过；不通过则拒绝激活，保留诊断。
- **M4 侧栏原型**：隔离 QGIS 中查看本地运行、候选面积和质量状态；只在校验和确认后加载 GeoPackage，不写入当前工程文件。支持选择两个通过校验的运行，比较候选面积和要素数，分别以只读图层加载。真实 V1/V2 运行包在隔离 QGIS 中显示 670,000 → 470,000 m²、要素 1 → 2。10 项专项测试通过。完整的侧栏任务发起、连续修订流程仍未验收，未安装到当前用户配置。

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

python -B -m unittest tests.integration.test_suitability_qgis -v
python -B -m unittest tests.integration.test_revision_execution -v
```

若要留存三轮的候选图层、运行清单及 SQLite 版本库，另设已存在的目录为 `GEOPILOT_M2_EVIDENCE_ROOT` 再跑第二条命令。测试将在其下创建唯一临时结果目录。相比重复使用同一个运行目录，独立结果目录更便于对账。部分直接导入 QGIS／GDAL 的测试需使用 QGIS 自带 Python；桌面桥接启用方式见[本地联调指南](qgis-local-setup.md)。跳过项不计为已通过。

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

基准数据已知覆盖完整，因此示例可以确认河流覆盖；实测数据须检查覆盖至研究区外相应距离后才确认。后续修订读取已验证的父版本快照，不拿原始活跃文件静默替代损坏快照。`--activate` 只切换本地版本库指针，不更新 QGIS 工程。真实 CLI 验收记录保存在 `build/cli-m2-96786ffb`；真实缓存对照记录保存在 `build/m2-7xao6xk9`。河流面另行测试得到 375,000 m²，不与中心线口径混用。

## GeoPilot-Bench 初步结果

本机报告：`build/bench/report-20261123-125619.json`，复现指引见 [GeoPilot-Bench](../tests/evaluation/README.md)。T01、T03、T04、T05、T06 通过；T02、T07、T08 因缺少部分场景而未验收，0 项失败。每个修订均做三次成对运行：在本机合成数据上，V2 调度耗时中位数为 3.058 s（复用）与 8.142 s（禁用缓存），V3 为 4.394 s 与 7.877 s。未清除操作系统文件缓存；这些数据仅作本机基线，不代表普遍加速比。

## 0.2.0 侧栏阶段

侧栏已能从可信 Context／Intent 文件发起 V1 初选并以显式父版本运行 V2、V3。真实隔离 QGIS 通过原生表单三轮测试，面积、复用和历史与命令行一致，后台计算期间 Qt 事件循环保持响应；隐藏侧栏再打开能追踪同一运行。A/B 对比可经确认添加两份已校验的只读图层。ZIP 和操作见[侧栏试用指南](qgis-sidebar.md)。历史段落里的侧栏未连通是 0.2.0 之前的状态。

新增 T02 独立合成设施边界用例，真实 QGIS 精确命中预期的 6/9；T07 新增坡度阈值和移除河流约束的真实增量对照。严格坡度从 <15° 放宽到 <45° 后，保留其他条件得到 570,000 m²；仅移除河流后为 770,000 m²，均与完整重算空间一致。本段的坡度修改为结构化 API，尚未加到侧栏。

当前基准：`build/bench/report-t07-20261123-131030.json`，6 项通过，T07 和 T08 尚未覆盖完整场景，0 项失败。普通 Python 发现 87 项，64 项通过、23 项需显式启用或 QGIS 环境而跳过；单独真实 Qt、GIS 套件及 ZIP 的验证按试用记录核对。

## 待验收范围

自然语言适配器已用固定模型回复验证中文初始问法、同义问法及缺项澄清；未对真实模型端点调用，不能据此评价真实模型准确率。还需扩展真实数据及来源覆盖检查、QGIS 编辑图层的快照工作流、故障恢复覆盖、真实模型驱动侧栏分析与修订、安全取消、完整故障恢复、正式对照评测及日常配置中的安装。当前阶段没有执行发布或远程推送。

## 0.3.0 工程接入和遥感

- 侧栏新增从当前已保存 QGIS 工程绑定本地选址图层的入口。两套不同布局与 CRS 的合成工程均可生成 Context 并交给既有规划器；保留用户确认和输入限制。见[侧栏试用指南](qgis-sidebar.md)。
- 正式接入第一项遥感任务：本地对齐 GeoTIFF 红光/近红外计算、双期 NDVI 差、阈值栅格和 QA/统计。共用任务图、快照、缓存及成果验证。命令和能力边界见[遥感模块](remote-sensing.md)。尚未做真实卫星场景验收、自动找图、对齐、遥感侧栏或地类分类；仍需继续推进[工程能力路线](engineering-roadmap.md)。
