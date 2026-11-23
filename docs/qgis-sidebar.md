# GeoPilot QGIS 侧栏：安装与使用

适用 QGIS 3.44 LTR。侧栏负责准备任务、提交后台选择性重算和对比结果，计算仍由本机 GeoPilot 和 QGIS Processing 执行。本版使用结构化任务文件，不联系在线模型。目录中的源数据、版本成果和当前 QGIS 工程不会被后台任务替换。

## 安装与准备

1. 建议先在 QGIS 的独立测试配置文件中选择「插件 → 管理并安装插件 → 从 ZIP 安装」，选择 `dist/1.2.0/GeoPilot-QGIS-1.2.0.zip`，启用 GeoPilot。
2. 打开 GeoPilot 侧栏的工作流页。**Python** 选择可信的本地 Python 3.11+ 可执行文件；**GeoPilot src** 选择本项目的 `src`，如果对应 Python 环境已安装本项目可留空；**QGIS root** 选择 QGIS 安装根目录，例如 `D:\software\QGIS`。ZIP 只包含插件代码。使用 wheel 时，在所选 Python 环境运行 `python -m pip install --no-index --no-deps .\dist\1.2.0\geopilot-1.2.0-py3-none-any.whl`。
3. 准备可信的 `context.json` 和 `intent.json`。想先试玩合成例，可使用[样例生成说明](../examples/suitability/README.md)生成。另外建一个空的输出目录作为 **Workspace**，不要选数据目录。合成样例可填 0.01 m² 及原因「合成米制基准」；真实数据应按其精度另行设定。
4. **Mark the validated result active** 只决定是否把成功版本设为当前工作区的活动版本，不会切换或保存 QGIS 工程。

## 从当前工程生成选址 Context

在独立测试配置中打开并保存一个工程。于工作流面板选择 **Bind from current QGIS project…**，明确指定研究区、道路、DEM 和已建区图层，核对 CRS 与高程米制单位，查看预览后确认。保存得到的 Context JSON 会自动填回面板；分析意图仍须单独提供。选用的本地文件应位于清单所在目录树内。当前仅支持独立的 GeoJSON、单层 GeoPackage 与独立 GeoTIFF；未保存、图层子集、内存层、多层数据库等不自动转换。此按钮只为选址生成绑定，不代理遥感波段选择。

## 从初选到两轮修订

| 轮次 | 工作流页操作 | 合成案例的本机验收结果 |
| --- | --- | --- |
| V1 | 选择 **Start baseline**，填写任务名和修订名 V1，选择 Context 与 Baseline intent，点击 **Run suitability job** | 坡度 <15°、主要道路 ≤500 m、排除已建地和无数据区；670,000 m² |
| V2 | 选择 **Revise an existing run**，选父版本 V1、新版本 V2。选择 **Set river exclusion**、中心线数据、100 m；核对覆盖后勾选确认 | 排除河流中心线周围，470,000 m²；7 个节点复用 |
| V3 | 选父版本 V2、新版本 V3；保持河流设置，勾选修改主要道路距离并填 800 m，面积排序选 **Largest area first** | 570,000 m²；4 个节点复用 |

版本历史可刷新。选中通过校验的记录送到对比页 A 或 B，可查看面积、要素数与差值。载入地图时会重新核对成果与校验报告，只有确认后才按只读图层添加，不自动保存工程。真实河流数据必须覆盖研究区及外侧缓冲距离，软件不会代替人工确认其数据来源和覆盖。

## 验证与已知限制

- 锁定受信的本机解释器和 GeoPilot 源码位置，插件不接受由分析任务选择解释器。不运行外部 Shell 命令，不访问在线模型。
- 已在隔离的 QGIS Qt 环境通过从侧栏触发的 V1→V2→V3、版本历史、A/B 对比和图层加载。各轮实际调用本机计算，运行时 Qt 事件循环继续响应。
- 本版没有安全的运行中取消功能。等待任务完成后再退出 QGIS 或卸载插件；不要把隐藏侧栏当作取消。仍未验收实际在线模型、自然语言自动改任务或在用户日常配置安装运行。
- 一般操作和验收证据见[核心流程验收记录](core-validation.md)，基准复现见 [GeoPilot-Bench](../tests/evaluation/README.md)。
