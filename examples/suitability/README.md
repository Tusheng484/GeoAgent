# GeoPilot 合成选址用例

本例完全由脚本生成，不含真实地理要素或第三方数据。GeoJSON 坐标是整米人工构造的 EPSG:32650 工程输入，目的是验证空间计算，不要把文件当作以 WGS 84 经纬度编码的通用 GeoJSON。高程格网为单波段、100 m 正方形像元，单位米，NoData 为 -9999；原始 ASCII 格网与 GeoTIFF 同时保留以供检查。曲线缓冲使用每四分之一圆 64 段的 QGIS 圆弧近似；本基准的道路与河流边界是直线。

从工程根目录在 PowerShell 运行：

```powershell
$env:PYTHONPATH = Join-Path $PWD 'src'
python -m examples.suitability.generate build/suitability/fixtures --qgis-root 'D:\software\QGIS'
python -m geopilot plan --context build/suitability/fixtures/context.json --intent build/suitability/fixtures/intent.json
python -m geopilot run --context build/suitability/fixtures/context.json --intent build/suitability/fixtures/intent.json --workspace build/suitability/workspace --qgis-root 'D:\software\QGIS' --tolerance-m2 0.01 --tolerance-source '整米坐标合成基准' --cache
$env:GEOPILOT_QGIS_ROOT = 'D:\software\QGIS'
python -m unittest tests.integration.test_suitability_qgis -v
```

生成器拒绝覆盖已有目录；重建请指定新目录。`context.json` 是本地可信的、由用户管理的输入绑定，数据路径相对于该文件。意图 JSON 是离线固定响应，不会访问模型端点。未指定图层 ID 时按 `role` 匹配，候选不唯一时要求绑定明确的 ID。运行创建 `workspace/runs/<run_id>/`，其中包含候选 GeoPackage、面积 JSON、空间校验 JSON 和运行记录 `run.json`。没有写入或修改 QGIS 桌面工程。

主要道路位于 X=500600 且纵向延长到研究区外，500 m 的西界为 X=500100。DEM 西部平坦、东部坡度大，连续的缓坡区最东达到 X=500800。理论保留矩形面积为 700,000 m²，再扣除 20,000 m² 建设用地及 10,000 m² 原始 NoData 像元，参考结果是 670,000 m²。测试对照独立构造的矩形和扣除区检查双向几何差异，还用已知坡度值检验边界 15° 会被剔除。河流线与河流面都提供，便于核对不同距离基准。

M1 直接接受独立的单图层 `.geojson` / `.gpkg` 和单波段 `.tif` / `.tiff`。GeoPackage 有活动 WAL 或存在会影响栅格含义的旁文件时，先导出独立快照。业务数据请为研究区选择合适的当地投影并在清单中确认 DEM 高程单位和 NoData；DEM 必须事先对齐到工作 CRS。向量源 CRS 与工作 CRS 不同时会生成显式重投影节点。合成例的 0.01 m² 容差不可直接套到实测数据。

## 多轮修订验收

CLI 的 plan/run 子命令当前只接收 V1 意图。V1→V2→V3 的中心线、面语义和缓存验收使用单独的真实 QGIS 回归入口。从项目根目录执行：

```powershell
$env:PYTHONPATH = 'src;.'
$env:GEOPILOT_M2_QGIS_ROOT = 'D:\software\QGIS'
$env:GEOPILOT_M2_EVIDENCE_ROOT = (Resolve-Path .\build).Path
python -B -m unittest tests.integration.test_revision_execution -v
```

保留证据目录是可选的；去掉 GEOPILOT_M2_EVIDENCE_ROOT 即使用临时目录。普通计划和跑链路不会修改原输入：运行开始将已绑定的数据复制到独立工作目录，并在接纳结果前复核原始文件的内容指纹。

