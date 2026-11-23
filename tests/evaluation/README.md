# GeoPilot-Bench：本地可复现验收

本入口复用现有单元测试、QGIS 集成测试和运行清单，不替换测试或参考几何。它按开发计划 T01–T08 报告；每个要求列出证据入口和 pass、fail 或 skipped 三种状态。一个用例只有全部要求都通过才为 pass；缺少证据和环境跳过不会算作通过。fail 或读取计时证据失败时，命令退出码为 1。存在 skipped 并不意味着命令失败，也不代表达到 M5 退出条件。

从项目根目录运行：

```powershell
$env:PYTHONPATH = 'src;.'
python -B -m tests.evaluation.run_bench
python -B -m tests.evaluation.run_bench --qgis-root 'D:\software\QGIS' --repeats 3 --evidence-dir build/bench --output build/bench/report.json --verbose
```

第一条不要求 QGIS，只运行可用检查并输出 JSON。第二条运行实际 QGIS，并将合成数据、缓存、运行清单与 SQLite 血缘库保存在指定证据目录的新子目录中。输出不会覆盖既有报告，重跑请改 JSON 文件名。可以用 --repeats 1 快速检查本机链路，此时只报告成对时间、不提供中位数。默认三次顺序、独立合成夹具；V2、V3 分别记录已复用与禁用缓存的工作流调度耗时，包含预检、源快照与空间校验。未清除 OS 文件缓存，未比较外部项目、不推断普遍加速比。

T08 包括独立 QGIS 子进程中断与 CLI 提交后回执丢失；二者均不代表 QGIS 侧栏支持安全取消，也不覆盖操作系统断电。独立 GDAL Python 绑定缺失时，绑定依赖场景按 unittest 规则标为 skipped。报告只代表本机软件版本和合成基准，不应视为完整性能、真实数据或在线模型评测。

## T02：主要道路和设施覆盖

使用独立的 EPSG:32650 合成夹具：一条主要道路、相距 1,000 m 的次要道路，以及九个带唯一 ID 的设施。真实 QGIS 筛选主要道路、生成 100 m 缓冲并提取相交点。预期选中六个 ID，包含缓冲线两侧以及道路末端圆弧的三个精确边界点；距离超出 1 m 或仅邻近次要道路的三个设施应排除。测试同时核对选中的道路 ID、成果 CRS 和源文件字节均符合预期。这是固定任务的 QGIS 对照测试，不会向 GeoPilot 的规划器新增设施覆盖操作。

```powershell
$env:PYTHONPATH = 'src;.'
$env:GEOPILOT_QGIS_ROOT = 'D:\software\QGIS'
python -B -m unittest tests.evaluation.test_facility_coverage -v
```

## T07：参数、约束与源数据修订

在同一合成 DEM 上，从保留道路和河流约束的 V2 修订坡度阈值为严格小于 45°。预期仅增加一列 100 m 像元，恰好 45° 的像元仍不纳入。随后单独撤销河流排除。两版分别从意图独立编译并关闭缓存作为对照，核对面积、双向几何差异、复用节点、版本血缘和源文件指纹。

```powershell
$env:PYTHONPATH = 'src;.'
$env:GEOPILOT_QGIS_ROOT = 'D:\software\QGIS'
python -B -m unittest tests.test_constraint_patch tests.evaluation.test_slope_revision tests.evaluation.test_source_change -v
```

源数据用例只移动合成河流中心线，原路径、数据版本号、计划和参数保持一致。候选面积应由 470,000 m² 变为 570,000 m²，增量执行应仅重算 4 个受影响节点并复用其余 7 个。验证新旧源快照、历史成果和修订血缘；新结果与独立禁用缓存重算比较两向面积差。传入 --evidence-dir 时，源更新用例的原始证据保存在报告证据目录的 t07-source-* 下。


Windows 运行完整基准时，请将 --evidence-dir 指到有写权限的短路径，避免深层临时目录导致缓存测试失真。对于命令中仍由系统分配的临时目录，可在当前 PowerShell 会话为 TEMP 和 TMP 选择一个已存在的短路径；不要修改操作系统全局设置。
