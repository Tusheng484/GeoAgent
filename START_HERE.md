# 先从这里开始

在 Windows 完整解压便携包，双击 `launch_agent.cmd`，并保持命令窗口打开。GeoPilot 复用本机 QGIS 3.44 LTR 自带的 Python。已有 Python 3.11 或以上版本时，也可先启动工作台，再连接 QGIS。[下载 QGIS](https://qgis.org/download/)

分析成果默认保存到启动器同级的 `outputs/` 目录。启动窗口会显示实际路径。

1. 点击「连接本地 QGIS」。核对自动识别的安装目录，或填写包含 `apps` 与 `bin` 的目录，再点击「检查并连接 QGIS」。
2. 点击「接入模型 API」。填入兼容 Chat Completions 的地址、模型名和密钥。测试通过后选择「应用到当前对话」。需要重启后继续使用时，选择「记住此配置」，再将保存的配置应用到当前对话。
3. 点击「看武汉东湖两年变化」，也可以输入「比较武汉东湖 2023 和 2024 年 10 月的水体与植被指数」。核对研究区、影像日期和云掩膜，确认执行后，在成果面板打开 QGIS 工程。
4. 有自己的数据时，点击「上传空间数据」并多选 GeoTIFF、单图层 GeoPackage 或 GeoJSON。导入后直接描述任务，例如「对道路做 300 米缓冲，用研究区裁剪并统计面积」。

公开影像检索需要联网。上传文件保存在本机。模型使用任务文字、筛选后的图层元数据和所需的成果汇总指标。使用离线规则时，可体验合成工程和公开影像检索表单。

QGIS 装在自定义目录且系统没有可用 Python 时，可以在 PowerShell 中指定安装目录再启动。

```powershell
$env:GEOPILOT_QGIS_ROOT = 'C:\你的安装目录\QGIS'
.\launch_agent.cmd
```

- [模型配置和排查](docs/browser-agent-guide.md)
- [公开影像工具与处理口径](docs/remote-sensing.md)

