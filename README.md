# GeoPilot 1.3

在源码目录运行 `launch_agent.cmd` 体验当前浏览器工作台。1.3.0 便携包对应发布基线。参阅[浏览器使用和 AI 接入](docs/browser-agent-guide.md)。

GeoPilot 是 GIS 分析助手。它能解释当前工程的图层、分析方法和已有成果，并把自然语言任务转成可核对的方案。用户确认后，QGIS/GDAL 在本机解算并保存运行记录。

| 任务 | 从哪里开始 | 交付成果 |
| --- | --- | --- |
| 工程图层体检 | 浏览器加载本地 QGIS 工程 | 图层类型、坐标系和数据源问题 |
| 矢量与地形分析 | 浏览器对话 | 缓冲、裁剪、相交、差集、重投影、面积统计、DEM 坡度和运行清单 |
| 多条件选址 | 浏览器、QGIS 侧栏或 CLI | 候选 GeoPackage、面积和要素校验、可追溯版本及 A/B 对比 |
| 单景 NDVI 与双期植被变化 | 浏览器「遥感影像」，双期亦可用 CLI | NDVI GeoTIFF、有效像元统计。双期另交付差值、变化分级和质量报告 |
| Sentinel-2 地块分析 | 加载工程并选择分析模型 | SCL 掩膜后的双期 NDVI 差值、地块覆盖与均值、确认记录 |

## 安装与体验

- 本地交付包见 `dist/1.3.0/`，包括浏览器便携 ZIP、Python wheel、QGIS 插件 ZIP 和 SHA-256 清单。
- [浏览器验收清单](docs/browser-agent-acceptance.md)
- [真实数据与真实 API 测试指南](docs/real-data-api-testing.md)
- [浏览器模型与 QGIS 工具架构](docs/model-tool-composition.md)
- [北卡罗来纳开放数据验收](docs/open-data-validation.md)
- [QGIS 侧栏与选址教程](docs/qgis-sidebar.md) · [选址示例生成](examples/suitability/README.md)
- [遥感 NDVI：输入、离线示例与结果解释](docs/remote-sensing.md)

具备 Python 3.11+ 即可预演，无需安装 QGIS。正式空间计算与侧栏要求本机 QGIS；本版验收环境是 Windows QGIS 3.44 LTR。以下在项目根目录执行：

```powershell
$env:PYTHONPATH = (Join-Path $PWD 'src')
python -B -m geopilot --version
python -B -m geopilot demo
python -B -m unittest discover -s tests -v
```

`demo` 生成任务图。真实执行请使用上述教程，提前确认数据的覆盖、CRS、单位及业务口径。

从 Git 检出源码后可用 Python 3.11+、setuptools 68+ 和 wheel 重建本地交付包。构建要求输出目录尚未存在。

```powershell
New-Item -ItemType Directory -Force .\dist | Out-Null
python -B scripts/build_release.py --output .\dist\1.3.0
```

## 工程结构

| 目录 | 用途 |
| --- | --- |
| `src/geopilot/` | CLI、任务图、QGIS/GDAL 后端、缓存、版本、校验 |
| `apps/qgis_plugin/` | QGIS 侧栏与本机 CLI 桥接 |
| `examples/`、`scripts/` | 离线样例、发布构建与工具 |
| `tests/` | 单元、真实 QGIS/GDAL 集成及工程评估 |
| `docs/` | 设计、复现和使用文档 |
| `dist/` | 本地打包结果，可按上面的命令重新构建 |

[架构设计](docs/architecture.md) · [验收与复现](docs/core-validation.md) · [工程能力路线](docs/engineering-roadmap.md) · [可选的 QGIS MCP 联调](docs/qgis-local-setup.md)

