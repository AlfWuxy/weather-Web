# 都昌公共起点到卫生院的往返核查

**优先核对起点，再核桥涵。** 在固定两端道路接入偏移最多 200 米的条件下，1,606 个可比格只有 326 个格心能算同院往返。保持道路筛选不变，另有 81 格至少一个公开聚落参考点能算。若保持格心不变，把所有待核涉水段都纳入，增加的是 13 格。

这一层适合安排查访。选点前还需实际核对从哪里上路、能否往返、卫生院是否开门和是否提供所需服务。没有个人起点、现场通行记录或实时接诊资料，无法估算漏报率、误报率或个人所需时间。它与两张老年人口对照图独立，缺路程不会从图上删去一个格。

## 四个涉水情景

待核段指普通道路与任一版历史永久水域有正长度的重叠，且道路缺少本次认可的桥、堤或隧道标记。下表只改变单次连续重叠长度的限制。两端接入规则、道路方向和机构清单固定。30 米、100 米用于敏感性比较，不用它们推断沟渠、跨湖、桥涵是否存在或今天能否通过。

|情景|格心可算 / 1,606|聚落点可算 / 439|有结果的聚落所在格 / 391|仅聚落有结果的格|任一起点有结果的格 / 1,606|
|---|---:|---:|---:|---:|---:|
|排除待核段 `strict`|326|215|192|81|407|
|单次小于 30 米 `short`|337|226|200|81|418|
|单次最多 100 米 `medium`|339|231|205|84|423|
|全部保留 `all`|339|231|205|84|423|

- 仅用格心、排除待核段时，起点接入偏移上限改成 100、200、250、500 米分别得到 171、326、384、661 格。机构端始终限制在 200 米，19 个卫生院参考点有 13 个通过。这一步在路段筛选之前完成。
- 中档与全部保留的可算数量相同，5 个格心和 3 个聚落点的最短往返仍发生变化。短段情景也需复查。格 `h28v06-r0102-c0196` 从排除到允许短段，最短往返从约 33.94 公里变成 12.01 公里。后者路径上最长连续待核重叠约 13.45 米。
- 格 `h28v06-r0056-c0135` 的格心距接入点约 682 米，公开聚落点约 192 米，后者在 200 米且排除待核段的条件下可算约 9.30 公里往返。整个网格没有共用的出发地。格 `h28v06-r0066-c0169` 两种起点都能算，各自最短往返分别约 33.91 和 20.17 公里，各自选择的机构可能不同。
- 格 `h28v06-r0054-c0159` 放宽至 500 米后，两端接入同一路网节点，路上段为 0。两端偏移约 487 和 18 米，实际如何接入仍未知。路上里程不含这些偏移。

## 数据和许可

本次网格沿用仓库 2,593 个原生 MODIS 多边形。先搁置没有正人口模型支持的 872 格，再把正人口格中水面占比至少 50% 的 115 格留待核查。无正人口支持不能解释为无人居住。原生边界共边时按格号排序取第一格。

- 地名和设施来自固定提交 `c13fb7663446cf756e2e1e411419dcc2bb4863f5` 的 `data/gis/duchang_settlements.geojson` 和 `data/gis/duchang_resources.geojson`，汇集日期 2026-09-27。公开聚落 486 条，含 [GeoNames](https://www.geonames.org/) 413 条和 OpenStreetMap 73 条。剔除 38 条疑似重复及 9 条不在可比格内的记录后，保留 385 和 54 条，分布在 391 格。原服务另有的 16 个旧位置未加入。GeoNames 按 CC BY 4.0 署名。19 个卫生院近似点中 18 条沿用项目记录的百度地图公共机构事实，1 条来自 OpenStreetMap。只取现有文件内已转换为 WGS84 的几何，保留原始来源的权利说明。导出不含机构名、精确位置、联系人或个人路径。
- 道路 © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright)，派生路网按 [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/) 保留署名。[Geofabrik 江西归档](https://download.geofabrik.de/asia/china/jiangxi/) 中的 `jiangxi-261201.osm.pbf` 内置时间为 2026-12-01 20:58:13 UTC。
- 水域取 Zanaga 等 [ESA WorldCover 2020 v100](https://doi.org/10.5281/zenodo.5571936) 与 [2021 v200](https://doi.org/10.5281/zenodo.7254221)，按 [CC BY 4.0 及数据使用说明](https://esa-worldcover.org/en/data-access) 署名，裁剪后联合检查类别 80。产品的分类算法不同，不能直接把两期差异当成水位变化。该数据也不表示当日积水。

© ESA WorldCover project 2020 / Contains modified Copernicus Sentinel data (2020) processed by ESA WorldCover consortium

© ESA WorldCover project 2021 / Contains modified Copernicus Sentinel data (2021) processed by ESA WorldCover consortium

## 计算和接口

1. 以共享 OSM 节点连接道路，保留通行限制和方向。裁剪后 192,420 个节点、202,546 条去重物理边。遇无法解析的转向限制时宁可排除相邻边，这可能漏掉合法转弯。固定县外缓冲区和县内名录，图外备选不在比较范围。
2. 在县域中纬度等距平面上，先找最近合格路段再求垂足，不因是否连得通而改点。里程按球面计算。原点、道路接入点及两者间连线碰到两期永久水域并集时暂不接入。接入偏移上限是位置误差情景，无步行能力含义。
3. 按原生栅格边界切分，沿像元边行进取两侧，仅擦角不计长度。跨路网节点且仍在待核段时继续累计，不把一条边上由普通路段隔开的重叠相加。只有真正经过正长度的普通或已有结构标记路段，才结束一次累计。入选路径会展开到原始有向弧上复核方向、路程和最长连续重叠，拒绝绕圈重置。
4. 对每一个目标分别计算去、回程。只在同一出发点和同一家卫生院间，两程都可算时，按未舍入总里程最小选取。与另一机构相差不超过 1 毫米会中止复算，不用行号决定。这是数值检查，实际位置精度远低于此。
5. `--check-solver` 用未压缩的有向图另做逐弧优先队列搜索，同时追踪总里程与当前连续交叠。完整核对 1,007 个在 500 米条件下有合格接入的起点 × 13 目标 × 两个方向 × 四个情景，共 104,728 项。有向图内的一致性不能验证现实桥涵。

文件 `static/data/gis/duchang_route_evidence.json` 的 `schema` 为 `duchang-route-evidence/v1`。固定摘要见 `tests/test_integrated_route_evidence.py`。

|字段|读取规则|
|---|---|
|`cells[格号].status`|`eligible`、`water_review` 或 `no_population`。后两类的 `center` 为 null，`settlements` 为空。|
|`center`、`settlements[]`|分别对应格心和公开聚落。多点显示数量与范围，不把最快的一点赋给全格。|
|`access`、`offset_m`|仅当 `clear` 且起点偏移不超过选定半径时读取里程。`water` 表示接入遇历史水域。偏移向上取整到米，保留各档边界。|
|`routes[情景]`|null 表示该条件下没有同院往返参考。情景另见 `outbound_only` 时有去程、未核得同院返程。不得用零替代空值。|
|`out_m`、`back_m`、`facility_offset_m`、`max_wet_m`|单位为米，分别为去程、回程、机构端偏移和两程中最长单次连续待核重叠。小数位用于复核。|

## 离线复算

在仓库根运行。可从 JSON 的 `source.road_url`、`source.coverage[].url` 取三个原件，按 `source` 内的 SHA-256 逐一核对。令 `$INPUT` 指向独立本地数据目录。原名路网放在 `geofabrik/`，两个 WorldCover 图幅 N27E114 分别放为 `worldcover/wc20.tif`、`worldcover/wc21.tif`。两份缓存已制备时跳过前两步。脚本不写入已有缓存，现有网页数据只逐字节核对。浅克隆若缺公开点所在提交，可用 `--repo` 指向含该版本的仓库。也可以把同一提交的[聚落文件](https://github.com/AlfWuxy/weather-Web/blob/c13fb7663446cf756e2e1e411419dcc2bb4863f5/data/gis/duchang_settlements.geojson)与[设施文件](https://github.com/AlfWuxy/weather-Web/blob/c13fb7663446cf756e2e1e411419dcc2bb4863f5/data/gis/duchang_resources.geojson)按原名保留在独立本地目录中，在第三条命令末尾添加 `--snapshot "$POINTS"`。两种读取路径使用完全相同的 SHA-256 验证，不接收本地家庭或个人位置。

```bash
python3 -m scripts.gis.route_evidence_sources roads "$INPUT/geofabrik"
python3 -m scripts.gis.route_evidence_sources cover "$INPUT/worldcover"
python3 -m scripts.gis.route_evidence "$INPUT" --check-solver
python3 -m pytest -q tests/test_integrated_route_evidence.py tests/test_integrated_walk_graph.py
```

道路缓存用 Python 3.13 与 osmium 4.4.0。分类缓存用 Python 3.12 与 tifffile 2023.4.12。路径用 NumPy、SciPy，复算脚本不依赖网页账号或天气凭据。仅在本地保留原件和中间缓存，提交文件限脚本、测试、说明及汇总 JSON。

## 单独复核旧格心对照

七个参考目标包括一个卫生院点、一个县城与五个乡镇代表点。其权重是供需比较假设。水面占比达到 50% 的格不接入，也不参与两步浮动搜寻法的需求分母。1,967 个低水节点间有 13,934 条有向弧。1,606 个正人口低水格中，1,602 个能在格心代理图上算到参考目标，4 个未连通。此数不能与实际道路资料层中 326 个格心直接比较。

对每个目标分别反向展开车行、电动车和步行时间最短路，步行坡度随行进方向变号。`nearest_facility_*_min` 指到车行首选目标的各方式独立最短时间。`fastest_by_mode` 允许各自选择目标，电动车和步行分别有 19、46 格与车行首选不同。需求仍用建成比例和中心邻近度代理，只用于该供需对照。这里不输出驾车或步行建议。

以下调用只在内存复核，依赖 NetworkX，本轮用 3.6.1。无需运行旧文件的写出命令。

```python
import json
from scripts import build_duchang_spatial_accessibility as proxy

features = json.loads(proxy.DEFAULT_GEOJSON_PATH.read_text(encoding="utf-8"))["features"][1:]
cells = [dict(cell_id=f["properties"]["cell_id"], properties=f["properties"]) for f in features]
sites = json.loads(proxy.DEFAULT_FACILITIES_OUT.read_text(encoding="utf-8"))["facilities"]
rows, summary = proxy._compute_network_metrics_and_e2sfca(
    cells, sites, *proxy._build_road_proxy_graph(cells)
)
```
