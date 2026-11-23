# GeoPilot M0 桌面桥接

## 版本与环境

| 组件 | 本次验证版本 |
| --- | --- |
| QGIS Desktop | 3.44.8 LTR Solothurn，Windows |
| GDAL / PROJ | 3.12.2 / 9.8.0 |
| QGIS MCP 插件与服务 | `nkarasiak/qgis-mcp` v0.15.3，提交 `8a23eb05449d5dcdadaa0df032b6a17b2c859443` |
| MCP Python SDK | 1.26.0 |
| GeoPilot CLI | Python 3.13.9；QGIS MCP 服务要求 Python 3.12 或以上 |

本次离线验证使用固定标签的源码，按 Git 对象哈希核对后加载。常规部署可按下方步骤安装同版本。

## 安装和复现

1. 下载并解压 [qgis-mcp v0.15.3 源码包](https://github.com/nkarasiak/qgis-mcp/archive/refs/tags/v0.15.3.zip)。记下包含 `pyproject.toml` 和 `qgis_mcp_plugin` 的解压目录。
2. 在 GeoPilot 根目录通过独立 Python 环境安装。以下命令供 Windows PowerShell 使用，两个路径按本机情况填写。

   ```powershell
   $qgisRoot = 'D:\software\QGIS'
   $mcpSource = 'D:\downloads\qgis-mcp-0.15.3'
   python -m venv .venv
   $geoPython = Join-Path $PWD '.venv\Scripts\python.exe'
   & $geoPython -m pip install -e '.[desktop]' $mcpSource
   $env:PATH = (Join-Path $PWD '.venv\Scripts') + ';' + $env:PATH
   ```

3. 运行独立计算检查，再执行真实桌面集成测试。测试生成临时工程、独立 QGIS 配置、合成数据和随机令牌，并启动、关闭自己的 QGIS Desktop 进程。

   ```powershell
   & $geoPython scripts/qgis_smoke.py --qgis-root $qgisRoot
   $env:GEOPILOT_M0_QGIS_ROOT = $qgisRoot
   $env:GEOPILOT_M0_PLUGIN_PARENT = $mcpSource
   & $geoPython -m tests.integration.test_desktop_mcp -v
   ```

4. 手动联调时在 QGIS 的独立用户配置中安装 [v0.15.3 插件 ZIP](https://github.com/nkarasiak/qgis-mcp/releases/download/v0.15.3/qgis_mcp_plugin_v0-15-3.zip)。从同一个 PowerShell 环境启动 QGIS 和 GeoPilot，令两者继承相同的 `QGIS_MCP_PORT` 与 `QGIS_MCP_TOKEN`。在 QGIS 中打开测试工程，单击插件的 **Run MCP**，然后运行：

   ```powershell
   & $geoPython -m geopilot desktop
   ```

CLI 返回当前工程路径、标题、CRS、图层数和图层明细。图层明细含 ID、可见性、类型、有效性、数据源、提供器及适用的几何类型和字段。

## 接口契约

| GeoPilot 操作 | 固定版本接口 | 行为 |
| --- | --- | --- |
| 初始化桥接 | `tools/list`、`resources/templates/list`、`diagnose` | 检查工具参数、图层资源模板和桌面插件／服务版本 |
| `inspect_project()` | `get_project_info` | 读取路径、标题、CRS 和图层总数 |
| `list_layers()` | `get_layers`，`qgis://layers/{layer_id}/info` | 每页 50 层，按 ID 读取字段、数据源及 CRS。矢量几何类型保留 QGIS 枚举值，线为 1、面为 2 |
| `publish_layer(...)` | `add_vector_layer` | 校验用户确认、活动工程、成果目录与已验证 SHA-256，然后加载 GeoPackage 并返回图层 ID |

`get_project_info` 的摘要最多包含 10 层，完整清单由单独的分页接口提供。`get_layers` 的摘要缺少字段和数据源，详情通过 MCP 资源读取。`add_vector_layer` 返回 JSON 文本及图层资源链接，适配器从 JSON 文本取图层 ID。MCP 初始化报告的版本来自 SDK，插件和服务的版本配对以 `diagnose` 中的 `version_match` 为准。

CLI 提供只读入口。发布由受信任的运行时传入成果路径、验证时的摘要、目标工程和明确的用户确认。发布仅加载图层，保存工程由 QGIS 用户操作。发布调用中断时，先按图层 ID 或名称核对活动工程，再决定是否重试。

## 当前验收记录

| 验收点 | 结果 |
| --- | --- |
| 工作流回归 | 7 项单元测试通过 |
| 独立空间检查 | 100 米河流排除后保留 800,000.00 m²，EPSG:32650，与缓冲区无面重叠 |
| QGIS Desktop 插件处理器 | 真实 QGIS Desktop 以独立配置启动。直接调用固定版本插件处理器连续执行三轮读取、分页和 GeoPackage 加载，图层数从 52 增至 55。错误令牌被插件拒绝，合成源数据和成果的 SHA-256 一致 |
| GeoPilot 适配器契约 | 使用固定版本服务生成的工具模式和资源模板对照插件返回的数据，检查分页、字段、资源链接和发布校验 |
| 完整 MCP 回环验收 | 2026-11-23 通过。先前执行环境曾返回 WinSock 10013；本次本机回环探测成功，随后完整 stdio MCP → TCP 插件路径在隔离 QGIS Desktop 中通过，单项 33.677 s。三次加载均返回独立图层 ID，最终达到 55 层；错误令牌被拒绝，合成源数据、成果和保存工程的 SHA-256 不变 |

完整回环验收通过的判据是同一隔离工程中三轮发布均返回新图层 ID，最终可读取 55 层，错误令牌被拒绝，工程文件、源数据和成果文件的摘要与测试前一致。
