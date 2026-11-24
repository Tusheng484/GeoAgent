# GeoPilot 架构设计

GeoPilot 将地理分析目标转成结构化空间约束，再将约束编译为有向无环图（DAG）。运行时负责检查计划、调度 GIS 算法并验证结果。用户可在同一任务中新增、删除或调整约束，每次成功运行留下独立的版本记录。

## 系统职责

```mermaid
flowchart TD
    Desktop[QGIS 桌面侧栏]
    Runtime[GeoPilot 运行时]
    Planner[结构化模型规划]
    Processing[QGIS Processing]
    Revision[SQLite 与 GeoPackage]
    Desktop -->|用户目标和工程上下文| Runtime
    Runtime -->|预览、事件与待发布成果| Desktop
    Runtime -->|约束与图层清单| Planner
    Planner -->|候选计划或修订| Runtime
    Runtime -->|经校验的算法参数| Processing
    Processing -->|阶段结果| Runtime
    Runtime -->|版本、成果与质量报告| Revision
```

| 模块 | 职责 | 接入阶段 |
| --- | --- | --- |
| `domain` | 表示数据、引用、节点、工作流和执行前的结构校验 | 已有工作流骨架，M1 扩展契约 |
| `agent` | 确定目标与图层绑定，生成或修改工作流，解释结果 | 已有固定模板与修订预演，M1–M2 接入模型与真实缓存 |
| `tools` | 维护逻辑操作白名单，将参数映射给 `qgis_process` 或 QGIS MCP | M0–M1 |
| `execution` | 按拓扑序运行、分配暂存路径、记载节点事件并决定缓存命中 | M1–M3 |
| `validation` | 校验 CRS、空间单位、输入几何、栅格属性和输出约束 | M1 建立前置检查，M3 完成发布校验 |
| `storage` | 保存版本、产物、输入快照、数据血缘及发布状态 | M2–M3 |
| `apps/qgis_plugin` | 采集项目上下文，展示任务、结果、质量报告和历史版本 | M4 |

运行时与 QGIS Desktop 使用独立 Python 环境。桌面项目读取和成果加载走 MCP，GIS 批处理走 `qgis_process`。QGIS 插件操作 `QgsProject` 和图层对象时切回主线程。独立 Python 的 CLI 保持可用，便于重放、测试和故障定位。运行时采用普通 Python 编排起步，保留适配 LangGraph 检查点与人工确认的边界，在 M2 依据恢复需求验证后决定是否引入。模型通过 OpenAI-compatible 接口提交结构化意图，算法实现由已注册工具提供。

浏览器工作台由 `geopilot.web` 提供回环 HTTP 会话、方案预览和异步作业接口。操作经人工确认后进入同一工作流检查和 QGIS 调度。Sentinel-2 地块任务由 QGIS 安装内的 GDAL 分窗执行。模型问答与分析响应见[浏览器模型与 QGIS 工具架构](model-tool-composition.md)。

## 工作流与修订契约

| 类型 | 当前字段 | 后续要求 |
| --- | --- | --- |
| `Dataset` | `id`、`geometry`、`version` | 工程图层 ID 或资产 ID、快照、CRS、字段、栅格分辨率和 NoData；加载阶段取得真实内容指纹 |
| `InputRef` | `kind` 为 `dataset` 或 `node`，`id` 指向源数据或节点 | 保持稳定引用，图层显示名称用于交互和解释 |
| `Node` | `id`、`operation`、具名 `inputs`、`parameters` | 注册表声明输入几何与参数模式、输出类型、算法版本及校验约束 |
| `Workflow` | `datasets`、`nodes`、`outputs` | 工作流 JSON 增加 `schema_version`，可序列化、重新读取并校验 |
| `RevisionImpact` | `added`、`changed`、`removed`、`recompute`、`reuse_candidates` | 保持计划差异与实际执行结果均可追溯，缓存命中另外记录 |
| `WorkflowRevision` | M2 实现 | `task_id`、`revision_id`、`parent_revision_id`、计划、输入快照、状态、执行记录和质量报告 |

`Workflow.topological_order()` 拒绝重复 ID、重复端口、未知引用和依赖环。`analyze_revision(previous, current)` 对比逻辑操作、输入端口、参数及数据版本，根据当前 DAG 传播失效。修订按用户选中的父版本生成，节点定义与每次运行的状态独立记录。复用候选在调度前仍需验证缓存指纹、文件存在性及产物完整性。

实际缓存键包含逻辑操作、算法与注册表版本、规范化参数、有序输入端口及输入内容指纹、工作 CRS 和影响结果的运行环境版本。Shapefile 等复合数据按完整文件集合获得指纹。进行中的 GeoPackage 或 QGIS 编辑图层先输出一致快照，再参与计算。持久化采用 SQLite 保存任务、版本、节点运行和成果索引，GeoPackage 保存矢量成果，GeoTIFF 保存栅格中间结果。每次运行使用独立暂存路径，校验通过后写入版本目录并提交 SQLite 记录与活动版本指针。崩溃留下的未引用目录由恢复流程识别，历史版本保持可用。

## 选址用例与空间语义

```mermaid
flowchart TD
    Roads[主要道路缓冲]
    Slope[坡度小于 15° 区域]
    Base[研究区内的初始候选区]
    River[河流 100 米缓冲]
    Difference[候选区与河流缓冲作差集]
    Results[校验并统计面积]
    Roads --> Base
    Slope --> Base
    Base --> Difference
    River --> Difference
    Difference --> Results
```

V1 以研究区限制道路和坡度叠加后的候选范围，再扣除已有建设用地并统计面积。道路距离与坡度阈值分别为 500 m 和 15°，坡度使用严格小于条件。主要道路类别通过数据字段映射确认。V2 新增河流缓冲与差集，沿用 V1 的候选区。V3 将道路距离改为 800 m，并对候选面积降序排列，保留河流约束，继续复用有效的坡度、主干道筛选和河流缓冲成果。

| 输入或语义 | 处理要求 |
| --- | --- |
| 河流为线 | 从中心线量取 100 m。向用户说明距离基准 |
| 河流为面 | 排除水面及其外侧 100 m。向用户说明距离基准 |
| 水系图层缺失、多份图层均可能匹配或覆盖不足 | 保留旧结果，要求补齐数据或确认可信来源。水系取数范围需覆盖研究区外侧至少本次排除距离，避免边缘漏算 |
| CRS 缺失或未知 | 暂停并提示确认源 CRS；统一转换到适合研究区的米制投影后计算距离。同一面积校验采用同一度量方式并记录投影和容差来源 |
| DEM | 检查分辨率、栅格对齐、NoData 与水平／高程单位。NoData 单元不进入候选区，坡度输出以度记录 |
| 空结果 | 在全部约束成立时作为有效结果，以零面积和明确状态呈现 |

成果校验检查几何合法性、候选区是否落在研究区内、是否违反道路和坡度条件、是否穿入建设用地或河流缓冲区。V2 在其他条件不变时满足 `Area(V2 − V1) ≤ ε` 且 `Area(V2 ∩ 河流缓冲) ≤ ε`。面边界接触可与正面积重叠分别判定。`ε` 按试验数据精度和计算方法确定并随报告保存。项目初期的合成用例面积容差为 0.01 m²。

## QGIS 与 MCP 接入边界

部署时锁定验证通过的 QGIS 与 MCP 版本。M0 以现有的 `nkarasiak/qgis-mcp` 做桌面桥接验证，运行时通过窄接口读取工程和图层列表，发布时把已验证成果加为新图层。工具名和响应字段以实际固定版本的 `tools/list` 为准。桥接使用回环地址和共享令牌，令牌由运行环境传入。模型仅接收结构化算法目录和所需的图层元数据。GeoPilot 调度器拒绝注册表之外的操作，并将写入限定于任务工作区及用户确认的发布动作。

- [QGIS Processing 命令行文档](https://docs.qgis.org/3.44/en/docs/user_manual/processing/standalone.html)
- [QGIS MCP 项目及配置说明](https://github.com/nkarasiak/qgis-mcp)
- [MCP Python SDK](https://py.sdk.modelcontextprotocol.io/)
