# GeoPilot 1.0.0 本地版

本版面向 Windows 上的本地 QGIS/GDAL 工作流。包含选址与修订侧栏、空间成果校验，以及双期 NDVI CLI。版本号用于标记已交付的功能范围，不表示覆盖全部 GIS 工程工作。详见[本版验收记录](acceptance-1.0.md)。

## 安装

1.0.0 安装包原位于 `dist/1.0.0/`，本机归档位置为 `../GeoPilot-Archive/pre-1.2.0/dist/1.0.0/`。在项目根目录下使用 PowerShell，将实测 SHA-256 与归档目录的 `SHA256SUMS.txt` 核对：

```powershell
$releaseDir = Resolve-Path -LiteralPath '..\GeoPilot-Archive\pre-1.2.0\dist\1.0.0'
Get-ChildItem -LiteralPath $releaseDir -File | Where-Object Extension -in '.zip','.whl' | Get-FileHash -Algorithm SHA256
python -m venv C:\path\to\geopilot-venv
$python = 'C:\path\to\geopilot-venv\Scripts\python.exe'
& $python -m pip install --no-index --no-deps (Join-Path $releaseDir 'geopilot-1.0.0-py3-none-any.whl')
& $python -I -m geopilot --version
& $python -I -m geopilot demo
```

将示例里的环境路径替换为自己的路径，选择独立环境，不使用或覆盖 QGIS 自带的 Python。仅浏览任务图或使用核心 CLI 不需要 MCP SDK；实际计算需安装受信的 QGIS 3.44 LTR 本机版本。

安装侧栏时，在 QGIS 的独立配置中通过「从 ZIP 安装」选择归档目录中的 `GeoPilot-QGIS-1.0.0.zip`，启用 GeoPilot。侧栏指向上述可信解释器和本机 QGIS 根目录；wheel 安装成功后，侧栏的 `GeoPilot src` 留空即可。插件 ZIP 不包含解释器、QGIS 或 CLI wheel。升级前等待运行结束，备份任务工作区，使用独立配置验证；旧包与旧成果保留，卸载插件不等于删除工作区。

## 本版边界

- 选址：明确绑定已保存的本地图层，按结构化约束执行，提供已验证版本、选择性重算和确认后只读加入地图。运行提交前核对源图层及范围，含米制单位和河流覆盖；软件不推断数据质量、业务适宜性或监管合规性。
- 遥感：供对齐的、米制投影双期 GeoTIFF 做 NDVI 和阈值变化，不下载数据、不自动配准或判云；用户需提供可比的反射率编码和有效像元掩膜。应用解释请区分植被指数差与地类变化。当前从 CLI 运行，QGIS 侧栏不提供遥感表单。
- 暂无通用自动自然语言执行、网络可达性或在线卫星数据接入。本版不支持安全的运行中取消；后台任务运行时不要退出 QGIS 或关闭插件。
- 产品包是本地交付，不包含开发临时文件、真实用户数据、旧缓存，也没有发布到公共仓库或插件源。仅用于已验证的输入和使用流程。

## 从源码构建

以下命令须在 1.0.0 历史源码目录中运行。需要 Python 3.11+、setuptools 68+ 和 wheel。打包不安装依赖、不使用包索引，不复用旧构建目录。指定一个不存在的新输出目录：

```powershell
New-Item -ItemType Directory -Force .\dist | Out-Null
python -B scripts/build_release.py --output .\dist\1.0.0
```

有同名输出时先换新目录进行复验，脚本不会覆盖已有发行包。常规分析输出请放在独立工作区，和源数据、源码及 `dist/` 分离。Windows 上请优先使用长度较短的绝对路径；过深的目录可能使 GDAL 或缓存读写受到路径长度限制。本机遇到过计算结果正确、但未命中预期缓存的情况。

## 历史构建和报告

1.0.0 发布记录中的旧构建、试运行和可再生缓存曾移到相邻的 `GeoPilot-Archive/pre-1.0.0/`。历史记录引用的 `build/` 系旧目录；其 SQLite 历史和日志可能记有原绝对路径，建议使用发行版示例重新生成工作区，不应将历史成果目录直接作为新版本输入。早期 MCP 联调资料随 1.2.0 验收移至 `../GeoPilot-Archive/pre-1.2.0/.geopilot/m0-vendor/`。重新安装可选依赖见 [QGIS MCP 联调](qgis-local-setup.md)。

