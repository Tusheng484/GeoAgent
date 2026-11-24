# GeoPilot 1.3

**浏览器入口**：解压 `dist/1.3.0/GeoPilot-Portable-1.3.0.zip` 后双击 `launch_agent.cmd`。在源码目录也可以直接运行启动器。参阅[浏览器使用和 AI 接入](docs/browser-agent-guide.md)。

GeoPilot 在本机把结构化空间分析任务交给 QGIS/GDAL，保存可复现的运行清单，并在修订时复用已经校验且未失效的计算成果。

| 任务 | 从哪里开始 | 交付成果 |
| --- | --- | --- |
| 工程图层体检 | 浏览器加载本地 QGIS 工程 | 图层类型、坐标系和数据源问题 |
| 矢量与地形分析 | 浏览器对话 | 缓冲、裁剪、相交、差集、重投影、面积统计、DEM 坡度和运行清单 |
| 多条件选址 | 浏览器、QGIS 侧栏或 CLI | 候选 GeoPackage、面积和要素校验、可追溯版本及 A/B 对比 |
| 单景 NDVI 与双期植被变化 | 浏览器「遥感影像」，双期亦可用 CLI | NDVI GeoTIFF、有效像元统计。双期另交付差值、变化分级和质量报告 |

## 安装与体验

- 本地交付包见 `dist/1.3.0/`，包括浏览器便携 ZIP、Python wheel、QGIS 插件 ZIP 和 SHA-256 清单。
- [浏览器验收清单](docs/browser-agent-acceptance.md)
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

