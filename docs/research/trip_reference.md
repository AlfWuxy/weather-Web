# 都昌乡镇出行对照

## 这页回答什么

登录后从七日页进入 `/trip-reference`，分别选择出门和回家从哪个乡镇出发。先查下一整点，或直接看明天 08 时和 16 时。每段可以看 1、2 或 3 个小时。两段不能重叠，已出门可以单查回程。表内气温和体感均保留高低值，湿度、风速和降水分列，便于家属讨论是否调整接送。页面不生成就诊概率、个人危险等级或自动推送，也不判断哪里可以安全通行。

去程与回程可以使用同一乡镇，也可选择两处。只取得一处时，另一处标明资料未核实，停止两地比较。回执经纬度完全相同会提示共用格点。海拔订正等因素仍可能造成数值不同。气温和体感差异示例取自同一个整点，选绝对差最大的那一行，同差值取最早。没有用不同时间的最大值拼接一条记录。

## 两边各传什么

- 页面本身不请求外部天气。查询使用 `GET /api/v1/trip-reference?point=duchang` 这类单一闭码，同一地点每次只取一次。游客只可预览。接口复用天气限流。出行时间只存在当前页面，不进 URL、数据库或浏览器持久存储。
- 服务端只发 24 个预先列出的公共点中一个点的 WGS84 坐标及固定预报参数。请求中没有账号、家庭关系、健康资料、行程时段、私人坐标、原请求头或 Cookie。两处会分别请求，服务器和代理仍可能记录查询的乡镇，不能把访问当作匿名。
- 闭码来自 `core/hourly_reference_points.py`，取自[项目公开乡镇图层](https://github.com/AlfWuxy/weather-Web/blob/c13fb7663446cf756e2e1e411419dcc2bb4863f5/data/gis/duchang_townships_osm.geojson)的 24 个驻地节点。源文件 SHA-256 为 `7863a2dfdef89387fe0813a891dc9a80d38a74095d3c1aa438461823d3bab527`。图层标注取数日期为 2026 年 9 月 26 日。使用 `name_en` 转小写作为闭码，中文名取 `name_zh`，经纬度和节点编号分别取 `seat_lon_wgs84`、`seat_lat_wgs84`、`seat_osm_node`。可按编号查[节点示例](https://www.openstreetmap.org/node/3933373184)。
- 节点数据 © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright/en)，按 [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/) 提供。社区标注的位置仅供对照。页面不把乡镇坐标解释为某人的位置、机构入口或法定边界。
- 逐时预报取自 [Open-Meteo Forecast API](https://open-meteo.com/en/docs)，按 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) 署名，重新对齐时间并按段汇总。当前使用非商业接口，正式启用前应按[服务条款](https://open-meteo.com/en/terms)核算所有进程和其他页面合计用量。

## 时间、单位和可比较范围

使用 `Asia/Shanghai`、UTC+8、`forecast_hours=49`、`cell_selection=land`。以当前整点为起点，49 个整点组成 48 个完整小时区间。总表第一行包含当前小时已过去的部分，选行程时只能从下一整点开始。每个时段的整点气温、湿度、体感、风速都读左端点，降水读右端点。下表以 08 至 09 时为例，取值依据[供应商的小时字段说明](https://open-meteo.com/en/docs#hourly_parameter_definition)。

|页面指标|供应商字段|时标|单位与含义|
|---|---|---|---|
|气温|temperature_2m|08 时|°C，离地 2 米|
|相对湿度|relative_humidity_2m|08 时|%，离地 2 米|
|体感|apparent_temperature|08 时|°C，供应商综合风、湿度、辐射的体感估计|
|风速|wind_speed_10m|08 时|m/s，离地 10 米，未用阵风代替|
|降水量|precipitation|09 时|mm，前一小时累计，含雨雪等|
|降水概率|precipitation_probability|09 时|%，前一小时降水超过 0.1 mm 的概率|

体感温度与气温量纲相同，含义有别。体感不能代替室内实测、个体感受或气象部门预警。表内最高小时降水概率仅为时段内各小时的最大值。降水量与概率的来源和空间尺度可能不同。逐小时采样可能遗漏整点之间的短时变化。

- 服务端校验响应来源、HTTP 时间、时区、单位、预报时间序列、坐标偏移和公开字段。HTTP 应答日期与接收时间差须小于 5 分钟。返回格点距请求点超过 15 公里时拒收。两条均为工程防错线，不能代表模型误差或空间分辨率。
- 一项缺失或单位不匹配时只撤回该项汇总，其余已核数据仍可查。错位时钟、来源矛盾、额外字段、自由文本、地点不符、全空和过期报文直接拒收。上游模式起报时间未知，`fetched_at` 是服务端取回时间。
- 每个应用进程按公开点共享有效版本，取回后 30 分钟或下一整点到期，以较早者为准。上游失败时按点从 60 秒开始倍增重试间隔，上限为 30 分钟。旧资料过期后不再使用。该缓存无法替代多进程总量管理。
- 切换地点、页面重新可见、刷新和时钟变化都会复核版本。当前页面内的换点或刷新可沿用仍在范围内的绝对时刻，时间已超出范围会提示重选。在两端时钟差异、代理改写头部或网络异常时，页面可能需要另查预报。

## 离线验收

```bash
python3 -m pytest -q tests/test_integrated_trip_reference.py
TZ=Asia/Shanghai node --test tests/test_integrated_trip_frontend.js
TZ=UTC node --test tests/test_integrated_trip_frontend.js
TZ=America/Chicago node --test tests/test_integrated_trip_frontend.js
```

测试只在合成报文、临时应用和隔离会话中核对接口与展示。另可登录本地版，选两处和相同地点各查一次，切到跨日回家时段，断开网络再试。查验时段重叠、错点、缺列、换点和到期的显示，确认换时间不会产生新网络请求。这些检查不验证实况误差或照护结果。
