# 都昌县参考点预警怎样进入家庭的出行决策

同一个早晨可能同时出现三件事。气象台已经发布大风预警，当前气温缺测，门诊估计也暂不可用。首页和小程序仍要把大风原文、适用地点、发布时间及生效时间交给家属。用户可以重新核对去程、返程和接送安排，也可以直接求助。

## 先认清范围和来源

- 服务只请求站点配置的都昌县参考点。当地不同村庄共用这个点，无法据此声称某户、某段道路或湖岸已被精确覆盖。未知地点和明确异地需要查看当地发布。家庭地点、病史和联系方式不传给气象服务。
- 旧版 `/v7/warning/now` 已列入 [QWeather 英文停用清单](https://dev.qweather.com/en/docs/deprecated/)，日期为 2026-10-01。服务按 [Weather Alert v1](https://dev.qweather.com/en/docs/api/warning/weather-alert/) 从 `GET /weatheralert/v1/current/{latitude}/{longitude}` 读取消息。站点原有的经度、纬度配置需要在构造路径时换序。
- 上游如提供 `metadata.attributions`，在展示和转述中保留完整内容。见 [QWeather 署名说明](https://dev.qweather.com/en/docs/terms/attribution/)。发布单位或预计发生时刻可以缺失，不编造。命中疑似私人联系方式或证件号码时整条资料停止流转，日志仅记录闭合原因。
- 站内天气行动提示、气象部门原文和就诊模型估计分别判断。35°C 和 5°C 是本站高低温参考线。它们没有个人疾病风险概率的含义，也不决定官方颜色。

## 如何认定一条消息可用

| 字段 | 用途 |
| --- | --- |
| `issuedTime` | 原消息生成时间。晚于本次核对时刻时，停止使用该批消息。 |
| `effectiveTime` | 消息生效时间。此前单列“尚未生效”，到达后才允许参与当前行动等级。 |
| `onsetTime` | 预计天气开始时间。可能早于消息生成时间，也可能没有。 |
| `expireTime` | 到此刻停止使用该消息。天气影响是否结束仍需核对当地发布。 |
| `checked_at`、`expires_at` | 本站成功核对时刻和快照使用上限，不能代替以上四个时间。 |
| `served_at` | 服务器对本次客户端响应提供的时间锚点，避免横跨零点或手机时钟偏移时沿用旧结果。 |

时间语义参见 [About Alerts](https://dev.qweather.com/en/docs/api/warning/alert-guide/)。只认有时区的消息时间，按北京时间展示。严重性、紧迫性、确定性采用上游 CAP 字段，缺失或无法识别时保留 `Unknown` 及来源标记。颜色不能补算任何 CAP 值。

按 [Alert Changes](https://dev.qweather.com/en/docs/api/warning/alert-changes/) 的 `messageType.supersedes` 先解析替换关系，再处理到期。即使撤销条目已过期，本批中被撤销的旧消息也不能复活。乱序、连续更新与多条被替换消息按引用关系处理。同一编号对应冲突内容、环或相互矛盾的最终版本时返回不可用。

| 快照状态 | 解释与界面处理 |
| --- | --- |
| `active` | 有待生效或已生效消息。列表逐条看 `phase`，只有 `active` 条目参与当前等级。 |
| `ended` | 原始结果有消息，当前已没有可用警报。还在展示期内的撤销通知单列于 `changes`。 |
| `empty` | 上游明确返回 `metadata.zeroResult=true` 且无消息。只代表该点本次查询未返回预警。 |
| `unavailable` | 网络、鉴权、预算、时间、地点或内容不足以核验。提示查看当地发布，不能推断安全。 |

## 网站、小程序和家庭推送

1. `services/warning_service.py` 按配置点与协议版本隔离缓存。站内配置 `QWEATHER_WARNING_CACHE_TTL_MINUTES` 限制在 10 至 20 分钟，每次读取重新核对消息时间。共享缓存刷新时加锁，不使用已过期副本兜底。新发布或撤销可能要等下次成功拉取才能反映。只配进程内缓存时，多进程之间没有一致性保证。
2. 普通首页与长辈首页从同一快照展示原文。旧数据库的官方消息不能恢复成当前预警。当前实况、日预报、小时提示和空气质量分别核验。没有可靠分数时保留可确认的天气事实与求助入口，隐藏缺证据的数值。页面达到有效期或从浏览器的往返缓存恢复时提示重新核对。
3. `POST /api/v1/alert/comprehensive` 与兼容路径 `/api/alert/comprehensive` 用 `official_snapshot`、`weather_actions` 和 `estimate_status` 分开传递结果。部分资料可用时返回 HTTP 200 和 `partial=true`。全无资料才返回 503。站内行动等级明确标为 `is_official=false`。就诊估计所需证据不足时不显示相对风险或默认分数。
4. 小程序使用 `GET /mp/api/v1/alerts?snapshot=v1&pair_id=…`。旧客户端仍能看到查询状态卡，建议与服务端同步升级以正确处理失效及撤销。切换家庭、退出和后台恢复后丢弃不再适用的响应。
5. 推送按照护人和消息版本去重，默认六小时。常规通道优先转述尚未发送的气象消息，其次核对当日温度和明后两个日历日的备勤条件。旧内部类别名的 `48h` 不能解读为精确小时预报。静默期只对已生效的红色或 CAP `Extreme` 消息保留例外。版本变化可触发新提醒，单纯到达生效时间不重复同一版本。撤销在查询中单列，不主动发送解除通知。
6. 发送前复查归属、订阅、静默时段、参考范围和时间。测试家庭不外发。SQLite 文件模式需所有进程共用应用实例目录并支持文件锁，内存模式只做进程内互斥。PostgreSQL 使用会话锁，其他数据库或锁不可用时停止发送。渠道受理仅记录通道状态，不能推断家属已读、已行动或求助得到响应。发送成功后若进程在本地记账前中断，仍有重复投递可能。

## 本地复核

使用固定时钟、合成气象响应、临时数据库及替代发送函数。以下命令应在项目测试环境执行。

```sh
python3 -m pytest -q tests/test_alert*.py tests/test_warning_service.py tests/test_push_dispatch.py tests/test_mp*.py tests/test_integrated_alert*.py
for zone in UTC Asia/Shanghai America/Chicago
do
  TZ="$zone" node --test tests/test_miniprogram_alerts.js tests/test_integrated_alert_web.js
done
```

覆盖有效期边界、撤销乱序、空结果与失败区分、跨日、异地、部分资料、重复发送、静默、求助及迟到响应。PostgreSQL 的锁测试使用替身。没有调用真实气象或消息服务，也没有在微信真机验证。正式启用前还需在隔离环境核对账号实际返回字段、署名、共享锁、配额和客户端恢复行为。这些测试衡量规则执行的一致性，无法据此报告预警召回率、精确率或人群健康效果。
