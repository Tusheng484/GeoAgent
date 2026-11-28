# GeoPilot 2.0

解压 Windows 便携包后运行 `launch_agent.cmd`。首页可连接本机 QGIS 并配置分析模型。参阅 [快速开始](START_HERE.md)。

GeoPilot 是 GIS 分析助手。它能解释当前工程的图层、分析方法和已有成果，并把自然语言任务转成可核对的方案。用户确认后，QGIS/GDAL 在本机解算并保存运行记录。

| 任务 | 从哪里开始 | 交付成果 |
| --- | --- | --- |
| 工程图层体检与批量导入 | 加载本地 QGIS 工程或上传空间数据 | 自动生成上传数据工程，核验图层类型、坐标系、字段和波段 |
| 矢量与地形分析 | 浏览器对话 | 缓冲、裁剪、相交、差集、重投影、面积统计、DEM 坡度和运行清单 |
| 多条件选址 | 浏览器、QGIS 侧栏或 CLI | 候选 GeoPackage、面积和要素校验、可追溯版本及 A/B 对比 |
| 单景 NDVI 与双期植被变化 | 浏览器「遥感影像」，双期亦可用 CLI | NDVI GeoTIFF、有效像元统计。双期另交付差值、变化分级和质量报告 |
| Sentinel-2 地块分析 | 加载工程并选择分析模型 | SCL 掩膜后的双期 NDVI 差值、地块覆盖与均值、确认记录 |
| 公开影像与地点变化 | 对话描述地点与年份，或使用 `imagery` CLI | STAC 候选、研究区 COG 子集、SCL 掩膜、真／假彩色、四种指数、双期差值和 QGIS 工程 |

## 2.0.0 更新

- 公开影像保留明确指定的 WGS84 矩形、完整日期或年月、云量上限和 10 米或 20 米网格。修改单项检索条件时沿用已明确的其他条件。
- 查询工程特征可直接读取本地图层清单、CRS、字段、采集日期、波段及像元尺寸。中英文可查询面积度量及最近成果。
- 对话输入区可查看工程概览、解释最近成果、返回待确认方案或取消方案。工程图层可追加到草稿中引用。
- Sentinel-2 地块方案对明确要求的早期减晚期和跨期 SCL 错配给出澄清。支持更多只修改阈值的说法，按需复用已验算的差值栅格。
- 三名测试子智能体模拟 GIS 初学者、矢量分析和遥感用户，以真实模型 API、公开数据和本机 QGIS 验证工作流。详细用例与复算见 [2.0.0 真实场景验收](docs/v2-release-validation.md)。

## 1.5.0 更新

- Sentinel 地块阈值修订支持「其他条件保持不变」等同义表述，继承已校验方案。
- 作业完成后直接显示本机结果与统计。输入「解释上次结果」可请模型补充解读，失败后可重试并继续查看成果。
- 投影与 QGIS 面积表达式问答采用本机参考答案。超出 NDVI 能力或要求回写时，说明分类方法和源图层的只读限制。

## 1.5.0 源码评审修订

- 预览前核对明确的缓冲距离、裁剪及面积依赖；同期 SCL、地块字段和阈值与请求不符时先澄清。查看结果或插问不会消耗原待确认方案。
- 历史矢量成果可在同一会话内按编号引用。运行失败会给出恢复建议，重新生成的方案仍需确认。在线影像先核对时段与研究区，预览中的场景外框不等同于有效像元覆盖。
- 结果解读保留模型选择与本机数值校验。真实 API 对照确认，增加明确的 JSON 输出提示后，矢量和遥感合成解读不再返回 HTTP 400。
- 40 项模型与表单独立盲测已准备，尚未产生实测通过率。见 [评审整改与回归](docs/agent-review-remediation.md) 和 [第二阶段操作与验收](docs/agent-review-stage2.md)。

## 安装与体验

- 2.0.0 提供浏览器便携 ZIP、Python wheel、QGIS 插件 ZIP 和 SHA-256 清单。从源码按下方命令生成到 `dist/2.0.0/`。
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
python -B scripts/build_release.py --output .\dist\2.0.0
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
| `outputs/` | 本机工程输入、分析运行和导出的成果 |

[架构设计](docs/architecture.md) · [验收与复现](docs/core-validation.md) · [工程能力路线](docs/engineering-roadmap.md) · [可选的 QGIS MCP 联调](docs/qgis-local-setup.md)

