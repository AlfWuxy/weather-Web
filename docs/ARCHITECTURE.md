# 宜老天气通架构

本图描述本次检出版本的模块和状态所有权。浏览器、微信公众号入口与微信小程序共享 Flask 和 SQLAlchemy。公开行动页按短码或行动链接识别照护关系，登录用户、游客和小程序各有自己的身份与数据边界。

```mermaid
flowchart LR
    Web[浏览器 / 公众号] --> Views[Jinja 页面蓝图]
    MP[小程序页面] --> Request[utils/request.js] --> API[mp_api 蓝图]
    Web --> APIWeb[Web API]
    Factory[core.app.create_app] --> Views & API & APIWeb
    Views & API & APIWeb --> Care[照护 / 社区 / 游客服务]
    Views & APIWeb --> Risk[健康预测 / GIS / 分析]
    Care & Risk --> Weather[天气来源校验与缓存]
    Weather --> Cache[实况与逐日缓存] --> DB
    Weather --> Values[实况及严格预报校验]
    Weather --> ProviderAPI[供应商请求与额度] --> Providers[和风 / Open-Meteo]
    ProviderAPI --> Daily[逐日标准化与集合统计] --> Values
    Care & Weather --> DB[(SQLAlchemy / SQLite)]
    Care --> Links[配对归属与行动链接] --> DB
    Care & API --> Trigger[日极值提醒]
    Jobs --> Push[按地点组织推送] --> Dispatch[预警选择与推送去重] --> Delivery[WxPusher]
    Dispatch -->|优先| Official[官方预警]
    Dispatch -->|后备| Trigger
    Push --> DB & Providers
    Cache & ProviderAPI --> Redis[(可选 Redis)]
    Jobs[CLI / pipelines] --> Weather & DB
    APIWeb & API --> Usage[core.usage 客户端事件] --> DB
    Factory & Maintenance[备份 / 管理员维护] --> Paths[core.database_paths 文件定位]
    Risk --> Assets[版本化模型 / GIS 静态数据]
    Risk --> Ranking[社区排名] --> History[历史负担与热点]
    Views --> User[services.user 公开入口]
    User --> Assessment[个人自评] --> Risk
    Assessment --> Snapshot[正式评估 / 游客快照]
    Snapshot --> Summary[展示字段解码] --> Result[自评详情 / 老人行动]
    Views --> Admin[后台日期及权限] --> Aggregates[病例聚合和社区目录] --> DB
    Views --> Reports[预警筛选与本地日投影] --> DB
    Reports --> Samples[就诊样本与单条预警]
    Views --> Accuracy[准确率与校准] --> Evaluation[按基线核验] --> Samples
    Accuracy --> Statistics
    Views --> Exposure[热图与滞后分析] --> Statistics[统计函数]
```

运行 `python scripts/architecture_graph.py --dot` 可生成具体到模块的有向图，`--all --dot` 同时包含脚本、迁移和测试。不带参数可查看处于环中的有向边。图包含 Python 源码中的相对、绝对、条件和延迟导入。加上 `--ui` 会从 Python 视图连接到 Jinja 模板、宏、静态文件，以及小程序清单和 CommonJS 字面量引用。`--all --ui` 还解析本地 Shell 与 hook 中明确写出的 `source`、Python 文件和 `exec -m` 命令。远端命令、生成的服务配置和拼接路径不作静态推断。框架注册、包初始化副作用、动态字符串查找和 HTTP 调用需要从下表的入口追踪。

## 入口、状态所有权与验证

| 修改对象 | 权威来源和接口 | 状态范围与主要契约 |
| --- | --- | --- |
| 应用、路由、CLI | `app.py` 导出 WSGI 应用与历史模型名，`core/app.py` 装配扩展、蓝图、CLI | URL、HTTP 方法、endpoint、登录与限流装饰器以注册后的 `app.url_map` 和路由测试为准 |
| 配置 | `core/config.py:configure_app`、`core/constants.py` 的静态默认值（根 `config.py` 保留导入契约）、`.env.example` | 应用配置与部署环境分开。应用工厂复用刚验证的 URI。`resolve_engine_options` 统一生成连接池参数，SQLite 不沿用其他驱动的参数 |
| 身份与权限 | `core/auth.py` 加载用户，`core/security.py` 管 CSRF、哈希和限流键，`core/client_ip.py` 解析可信代理来源，`core/community_access.py` 判定患者资料范围 | 正式账号和照护关系保存在数据库。游客以独立会话身份访问临时体验数据。小程序验证 Bearer token |
| 业务数据 | `core/db_models.py`、`core/resource_budget.py` 定义表，`migrations/` 管已有数据升级 | 配对、每日确认、家庭成员、通知、投递和额度有各自的主键与事务边界。空库建表并 stamp，旧库走 Alembic |
| 游客状态 | `core/guest.py`、`services/guest_experience.py` | 会话只持有身份等小量信息。服务负责临时存储、有效期、容量及不可用响应 |
| 天气与预报 | `core/weather.py` 组织应用天气源与调用策略，`core/weather_cache.py:WeatherCacheEntry` 管实况和预报缓存。`core/weather_values.py` 校验来源和数值 | `services/weather_service.py` 请求供应商，`services/daily_weather_forecast.py` 整理气象预报，`services/forecast_service.py` 据此生成健康预报。三者各有输入契约 |
| 风险与研究模型 | `heat_action_service.py`、`chronic_risk_service.py`、`dlnm_risk_service.py`、`ml_prediction_service.py` 和 `services/pipelines/` | 热行动、慢病风险、DLNM 相对风险、分类概率有不同输入与输出。模型配置、特征顺序和单位与发布产物配套 |
| 社区与 GIS | `community_risk_service.py` 与 `community_risk_cache.py` 计算及缓存社区指标。`heat_exposure_gis_service.py`、`heat_risk_workbench_service.py`、`heat_risk_poi_service.py` 分别负责旧版图层、每日决策与点位。共用 `heat_risk_grid.py` 读取底图并定位 | 版本化 GeoJSON/JSON、预报日和核验日期各有时效。候选点位、营业状态、设施核验和空间位置须分别保留 |
| 预警与投递 | `warning_service.py` 读取官方预警。`services/push/dispatch.py` 决定触发、去重和记录。`services/push/wxpusher.py` 发送 | 投递行记录结果。重试、并发和费用按供应商及投递规则处理。告警颜色、CAP 严重度、热行动等级各用自己的语义 |
| 日志与错误 | `core/hooks.py` 管请求标识和输入边界。`core/audit.py:write_audit_entry` 在调用方事务内写保存点，`utils/audit_log.py` 负责结构化安全日志。`core/usage.py`、`analytics_privacy.py` 管埋点。`utils/error_handlers.py` 管通用 API 异常 | 数据库审计、结构化安全日志、允许字段受限的产品埋点有不同消费者。两个审计入口都以警告级别记录写库异常类型。端点的状态码、错误字段、页面重定向由契约测试覆盖 |
| 页面与设计 | `templates/base.html` 管全局资源顺序、导航。`templates/partials/` 管共享片段。`static/css/yilao.css` 等主题层和页面专属样式按加载顺序生效 | 浏览器临时交互归具体组件。旧 GIS 与工作台可配置切换。涉及主题或脚本的改动验证对应页面、数据缺失及浏览器状态 |
| 小程序 | `miniprogram/app.json` 定义入口。`miniprogram/utils/request.js` 对应 `blueprints/mp_api.py`，`miniprogram/utils/binding.js` 管绑定、替换与撤销 | 返回体、分页元数据、401、设备绑定和服务端撤销有 Node 与 Flask 双侧测试 |
| 测试与工具链 | `pytest.ini`、`tests/conftest.py`、`.github/workflows/ci.yml` | 3.12 源码检出运行默认集、离线手工契约及前端检查。3.10 按真实传输过滤规则复制到临时目录并运行发布测试。Windows 另验启动器 |

## 按业务改动定位代码

| 改动 | 写入规则的位置 | 主要调用者与校验 |
| --- | --- | --- |
| Web API 和双版本路径 | `blueprints/api/__init__.py` 各登记一次 URL。天气、社区、预测、AI 和埋点各在同包的对应模块处理请求。`responses.py` 负责实时天气风险接口的来源准入与 503 回包 | 19 对历史和 v1 路径保留 endpoint、HTTP 方法及各自的登录/限流顺序。仅 v1 的事件接口和小程序从 `core/usage.py` 读取本分支的事件集合。用 `tests/test_web_api_contract.py`、`tests/test_resource_security.py` 验证 |
| 公开行动与账号身份 | `services/public_actions.py` 负责短码、行动链接、确认、求助和有条件关联的复盘。`public_service.py` 管账号登录、身份切换和公开页面。配对会话键定义于 `core/constants.py` | 使用 `tests/test_public_token_flow.py` 和 `tests/test_security_identity.py` 检查错配、撤销、身份切换和匿名复盘。短码按请求来源计数，登录失败按账号计数 |
| 观测、告警与日记录 | `services/weather_alerts.py` 判定极端天气和本地预警。首页和采集器共用 `services/weather_observation.py` 的九个日字段和写入规则 | 空气估算占位不作实测。预警比较使用未舍入的 AQI，入库才取整。官方预警由 `warning_service.py` 读取，热行动另验和风必填字段 |
| 历史病例与空间统计 | `services/community_history.py:calculate_community_history` 接收授权查询得到的社区样本、计数、窗口，返回病例负担、区间、分位及热点 | SQL 查询、日期范围、社区授权及 GeoJSON 在 `community_risk_service.py`。用 `tests/test_community_history.py` 校验零人口、舍入、并列与空间邻居 |
| 短临降雨 | `services/precipitation_nowcast.py:build_precipitation_nowcast` 负责时间轴、峰值及降雨窗口 | 保留原下标，零概率有效。缺测或小时不连续会断开雨窗。跨午夜相隔一小时的预报可连续，旧时分格式缺少可验证的日期 |
| 日就诊分布 | `services/analysis_visits.py` 提供 `daily_visit_counts` 和 `iter_community_visit_days`。蓝图负责授权、筛选和页面输出 | 按本地日汇总。数据库每批读 500 行，按分层条件选年龄或性别，只有按社区拆分才读取社区列。天气日均只计有值的样本 |
| 社区综合风险与巡访排序 | `services/community_ranking.py:rank_communities` 接受评分和历史统计，输出排名、风险矩阵和公平性分组 | `community_risk_service.py` 先确定授权样本，再调用历史统计和排名。用 `tests/test_community_ranking.py` 验证并列、未舍入阈值、缺测以及优先名单和候补名单 |
| 和风七日请求 | `services/qweather_auth.py` 生成签名，`services/weather_service.py` 调用认证并处理计时和 HTTP。`services/qweather_budget.py` 预占月额度。请求和缓存共用 `is_qweather_forecast_day` | 严格预报逐日核验最高、最低、均温和湿度，在线响应与缓存均查日期窗口。通用集合按实际日期和来源融合。工作台要求从当地今天起连续七天，拒收日期字段冲突、极值倒置和过期主源 |
| 七日预测与周报 | `services/forecast_service.py` 拥有逐日预测、情景和来源。`services/forecast_cards.py` 供首页和详情组装展示信息。`services/forecast_summary.py:build_forecast_summary` 从每日条目、来源、生成时刻及缺失日的基线生成周总量、风险矩阵和角色行动卡 | 由 `tests/test_forecast_week_summary.py` 验证点预测与 P50 选择、30% 和 50% 边界、空来源、显示舍入及真实七日入口 |
| 数据库启动与升级 | `core/app.py:migration_context` 把 Flask 实际绑定的连接交给 Alembic。`migrations/env.py` 也支持独立命令。`scripts/server_migrate.sh` 在同一事务校验版本和业务表 | `tests/test_database_bootstrap.py` 覆盖相对路径、内存库、独立实例、中断重试及已有数据。从 `flask init-db` 或部署脚本接管时，无版本旧库先补齐表，再从 0001 执行后续数据迁移。两入口在提交前核验模型所需列，已标记最新版的旧库也需通过。0007 以应用实际密钥回填 SQL NULL 的短码哈希 |
| 照护配对、短码和行动链接 | `services/pairing.py` 的 `create_pair_record`、`build_pair_action_link`、`create_pair_link_record` | 公开入口、照护人后台与小程序。调用方决定事务何时提交，令牌、旧链接、撤销和访问范围都有回归 |
| 热风险级别和行动建议 | `services/heat_action_service.py` 计算分级，`services/care_guidance.py` 负责天气准入、连续热日、可展示行动 | 和风实况及预报的必填温湿度由 `utils/parsers.py:parse_finite_number` 校验。拒绝布尔值、溢出和非有限值，保留数值及字符串形式的零。实况来源、照护所需字段和预报时效由各入口判定。风险页和签到页共用个人阈值组件，浏览器只保存选择，日报使用正式分级 |
| 日报、逾期升级和七日序列 | `services/care_activity.py` 的 `dashboard_activity` 批量读取已授权社区并触发逾期升级。`community_snapshot` 读取单社区，`refresh_community_daily` 写入日报，`recent_pair_series` 读取配对历史 | 公开行动、照护人详情、社区工作台与天气同步定时任务。任务可传入明确的成员批次和日期 |
| 社区地图与个人风险 | `community_risk_inputs.py` 定义疾病筛选和窗口边界，`community_risk_service.py` 生成档案和风险图，`community_risk_cache.py` 管结果复用 | HTTP 和预热使用相同的计算输入与键。单社区读取命中时走名称索引。个人评估保留社区实测字段及缺失标记 |
| 暴露热图和滞后分析 | `analysis_exposure.py` 处理鉴权、筛选、数据库读取与页面字段。`services/exposure_analysis.py:ExposureSeries` 用同一份日期序列计算 `heatmap` 和 `lag`，`assess_signal` 负责证据及行动分档 | 就诊时间以 UTC 存储，默认截止日和计数均按应用本地日。显式日期单独处理。用 `tests/test_exposure_analysis.py` 检查各自的缺测分母、观察期与回看期 |
| 公开指标说明 | `core/metric_explanations.py` 维护公式说明、局限和当前仓内来源。多个路径用英文分号和一个空格分隔，历史研究与当前加载的模型分开描述 | `tests/test_metric_transparency.py` 验证索引、锚点及每项来源文件。公式和分档的语义仍应对照实现及业务测试复核 |
| 研究窗口、百分位和预警核验 | `utils/statistics.py` 提供 Pearson 相关，`services/analysis_statistics.py` 提供研究统计，`services/alert_reports.py` 的 `VisitBaselines` 从 UTC 就诊记录生成本地日样本。`alert_evaluation.py` 定义有效天数、无就诊日和命中口径。`alert_accuracy.py` 汇总分组、校准和敏感性 | `blueprints/analysis.py` 集中注册 URL，暴露分析、预警核验、报表视图分别归 `analysis_exposure.py`、`analysis_alerts.py`、`analysis_reports.py` |
| 训练与推理特征 | `services/model_features.py` 和 `utils/parsers.py` 管已共享的季节、年龄与类别转换。`models/feature_config.json` 给出随产物发布的特征顺序 | 五种训练配方与在线推理保留各自的输入缺失策略。年龄五段与优化模型六段的分界分别有测试 |
| 管理页面访问 | `core/auth.py:admin_page_required` 统一匿名跳转与非管理员拒绝。患者数据范围由 `core/community_access.py` 判断 | 管理和分析页面共用页面权限，个人年度报告和小程序 Bearer 端点沿各自契约鉴权 |
| 浏览器交互和设计 | `templates/base.html` 决定样式加载顺序，`templates/partials/heat_adjust.html`、`static/js/heat-adjust.js` 与 `static/js/clipboard.js` 分别拥有阈值和复制交互 | 全局变量按 CSS 最终级联值维护。老人模式、页面覆盖、浏览器授权失败和埋点分别有各自语义 |

表中未带目录的社区模块位于 `services/`，分析视图位于 `blueprints/`。并行改动可以按表中业务行分工。跨入口改字段时，先在权威实现和对应契约测试定好取值、单位、空值与访问范围，再迁移页面、API 和定时任务。

## 用户页面的分工

`blueprints/user.py` 负责 URL、登录与限流。角色、游客写入、配对归属和社区授权由页面服务及其助手核对。`services/user/__init__.py` 组装公开调用。旧的 `services/user_service.py` 继续导出同一批函数。外部模块通过包入口调用，各页面可以依赖包内的下划线助手，不直接导入另一个页面服务。跨页面规则归对应的下层模块。

| 改动位置（`services/user/`） | 负责的状态和主要接口 | 先验证的行为 |
| --- | --- | --- |
| `dashboard_service.py` | 普通、游客和老人视图按需读取；`family_members.first_emergency_contact` 限定本人家庭，`assessment_summary.elder_summary` 挑选最多三条行动 | `test_dashboard_view_work.py` 校验游客、缺项、同户多位联系人与旧索引顺序 |
| `assessment_service.py` | 自评表单、结果快照和提交后的提醒。正式记录按 `HealthRiskAssessment.latest_for_user` 读取，游客按体验版本写入。`assessment_summary.assessment_summary` 解码历史详情 | `test_health_assessment_page.py` 核对实际作答、缺失字段、提交失败、达到限额和部分提醒已写入 |
| `profile_service.py` | 个人资料、推送偏好、令牌与地点。按表单选择保存范围 | `test_profile_push_preferences.py`、`test_user_log_privacy.py` |
| `caregiver_service.py` | 配对、卡片、行动和转述。`care_guidance.load_heat_risk` 只为卡片容忍缓存读取异常，校验错误不归作缓存故障 | `test_web_weather_fail_closed.py`、`test_pair_action_link_loading.py` |
| `community_service.py` | 社区范围、详情、微信提醒、公告与风险地图。地点、社区统计、可见范围分别从下层服务取得 | `test_community_wechat.py`、`test_caregiver_daily.py` 和地图测试 |

## 并行改动的交界处

先按业务入口认领文件。两项改动都要碰同一张表、同一个响应字段或同一页面时，先约定样例，再指定一人修改共享文件。测试按下面的边界分开跑，合并前仍运行完整套件。

| 场景 | 规则及状态归属 | 调用方保留的差异 | 首选验证 |
| --- | --- | --- | --- |
| 记录客户端事件 | `core.usage.record_client_event` 校验类型、元数据和关联对象，`log_usage_event` 完成尽力写入 | 网页保留会话、CSRF、历史错误文案和管理员配对权限。小程序从令牌取得账号。两端均不能关联他人的家庭成员 | `test_security_identity.py` |
| 个人和社区预测 | `blueprints/api/prediction.py` 的 `_ml_weather_inputs` 组装两个端点的气象字段 | `ml_predict` 处理本人和游客资料优先级，`ml_predict_community` 先核对社区。保留模型的既有字段名与日照秒单位 | `test_prediction_inputs.py` |
| 天气驱动的提醒 | `core.health_profiles` 管理四个阈值的读写、比较顺序及原因。家庭页与仪表板仅传本次已验证观测 | 用药端仍检查启用状态和慢病条件。当天历史行可用于原有预警重建，不能替代当前缺测指标 | `test_health_triggers.py`、`test_dashboard_weather_reminders.py` |
| 长者列表和预警 | `mp_api.elders_list` 在当前页按标签解析、按地点取数。页面只接受最新请求结果，状态随页面卸载失效 | 列表需要当日极值，预警页仍能独立显示官方预警。0 是观测值，缺测时不生成可复制的天气提醒 | `test_mp_elder_detail_paging.py`、`test_miniprogram_weather.js` |
| 照护记录和展示 | 照护、升级和公开行动共用 `care_activity.get_or_create_daily_status`。外层操作提交事务。四个模板向 `static/js/care-charts.js` 传页面自己的数据 | 首次登记取得当日风险与社区快照。公开行动可补缺，定时任务可以显式覆盖。趋势与社区覆盖分别使用双轴和堆叠图 | `test_caregiver_daily.py`、`test_public_token_flow.py`、`test_care_chart_pages.py`、`test_care_charts.js` |
| 数据库维护 | `core.database_paths` 解释 URI 和默认文件，`scripts/sqlite_path.py` 处理维护命令允许的单行环境配置 | 裸文件名归实例目录，带目录的相对路径归项目根。未配置时沿用应用的 storage 优先规则。显式指定的非文件库不得回落。备份的 `--if-present` 只豁免文件缺失 | `test_sqlite_path_resolution.py`、`test_deployment_security.py` |
| 实况、预热和日归档 | `current_observation` 拒绝模拟或未知来源，允许有实测气温的和风和 Open-Meteo。`WeatherCacheEntry` 管键、时效和条件写入 | 显式演示绕开生产缓存。热行动、官方预警和健康提示单独校验业务条件。计划任务按自己的事务提交 | `test_weather_cache_storage.py`、`test_daily_observation_contract.py` |
| 预警分析和筛选 | `alert_reports.load_alert_date_coverage` 分别聚合 UTC 端点，`resolve_alert_report_window` 处理日期选择。五页共用 `partials/analysis_filters.html` | 历史、准确率页面的自动与手动跨度分别为 60/30、90/90 天。重叠范围按本地日期判断。各页面保留专属参数 | `test_alert_date_coverage.py`、`test_analysis_filter_forms.py` |
| 公开确认和复盘 | `care_guidance.action_plan` 定义行动，`public_actions.DEBRIEF_QUESTIONS` 定义三道题的选项。短码与令牌入口先核验绑定 | 零勾选仍可报平安。提交时允许原清单所属档位。只验证选项同属一份清单，未保存显示时的快照。复盘的自愿关联仅约束复盘行 | `test_public_action_codes.py`、`test_public_token_flow.py` |
| 家庭和配对登记 | `blueprints/health.py` 处理两处成员新建。`services/user/caregiver_service.py` 处理两处网页配对提交 | 各入口保留错误提示、返回目标和成功后的一次性链接。小程序使用独立的鉴权和 JSON 契约 | `test_family_member_creation.py`、`test_pair_creation_contract.py` |
| 任务和发布 | 预警派发、天气缓存和天气同步在执行时创建应用。天气组合命令共享一次工厂调用。导入病历只负责病历和社区 | 检出目录默认运行常规离线检查。发布包不包含 Git 元数据和环境示例，部署额外排除 `source_checkout` 标记的两项 | `test_pipeline_entrypoints.py`、`test_import_weather_preservation.py`、`test_deploy_script.py` |

## 可变状态的范围

| 范围 | 所有者 | 生效与失效条件 |
| --- | --- | --- |
| 数据库和事务 | SQLAlchemy 会话、28 张业务及额度表、Alembic | 正式身份、病例、照护关系、日报、审计、投递按事务持久化。部署迁移的依据是 Alembic 版本与库内数据 |
| Flask 实例 | `app.extensions` 中的数据库启动标记、天气供应商、Redis 连接和冷却期限、官方预警本地缓存及游客存储适配器 | 两个工厂实例分别初始化。应用内可显式停用天气源，离线代码也可显式注册默认源 |
| 请求或命令上下文 | `flask.g` 中的请求身份和社区服务，SQLAlchemy 当前会话 | 同一上下文复用社区服务，退出后释放。地图计算前刷新全集，缓存命中可直接返回。离线演示档案有独立实例 |
| 进程内可重建数据 | 社区结果的弱引用应用缓存、GIS 空间索引和发布模型对象 | 社区结果按应用设容量和 TTL，GIS 数据随发布文件变化重新读取。依赖磁盘文件的模型加载和版本在模型服务内处理 |
| Redis 逻辑库 | 结果缓存、计算租约、游客临时状态与供应商月度计数 | 同一部署的 worker 共享逻辑库及键。社区结果按日期、可见社区范围、天气等参数区分。发布为原子条件写入，失败只释放自己的租约。独立数据环境使用各自的 Redis 逻辑库 |
| 热风险工作台 | `static/js/heat-risk-workbench.js` 中 `refreshDaily` 管理请求日期，`currentForecast` 按已接收批次的都昌日期判定时效 | 跨日立即撤下旧预报并重建点位和搜索。静态点位可保留，过期资源只作候选。按钮和原生打印均在 `beforeprint` 读取当天有效的筛选结果 |
| 主页与老人页 | `services/user/dashboard_service.py` 在一次请求内选择展示分支 | 普通主页取七日预报与指标，老人页取最近评估和联系人。两者均保留天气归档、预警和用药提醒触发。触发时间不能作为阅读证明 |
| 导航、字号与问答 | `static/js/navigation.js` 读写本机 `elderMode`，同步抽屉及桌面菜单。`ai-floating-chat.js` 管浮窗打开、关闭与回焦 | 禁用本机存储仍可在当前页切换。字号偏好与 `/elder-mode` 页面选择独立。`pair-feedback.js` 收到成功回执才完成登记 |
| 数值动效 | `yilao-data-fx.js` 与 `yilao-data-fx-extra.js` 各自管理所属组件的观察器和在途帧 | 两个公开脚本可独立加载。重绑不重复观察，更新取消旧帧，减少动态时立即显示最新值。跨脚本接口和时序由 `test_data_fx.js` 验证 |
| 浏览器图表和地图 | `static/js/history-analysis.js` 按因子生成统计。`static/js/community-risk-map.js` 按社区名管理覆盖物 | 日期与选中因子归页面，移动滞后滑块只改高亮。地图组件就绪不控制数据请求。天气不可用时撤下旧排名、指标和图层。`heat_threshold_adjust` 只管显示偏好 |
| 小程序 | `miniprogram/utils/binding.js` 持有设备凭证 `api_token`、绑定版本和在途撤销。`miniprogram/utils/request.js` 传递 HTTP 状态 | 受保护页隐藏或卸载时作废旧回调。撤销期间跨页共用结果。只有匹配当前凭证与请求的 401 能触发自动解绑。服务端始终复验凭证 |
| 外部状态 | 天气供应商、地图、消息投递、设备平台 | 供应商认证、配额、失败冷却、推送去重与客户端确认各有责任方。真实请求、投递和设备行为须用对应环境验收 |

## 架构决策

| 决策 | 备选、取舍和保留的契约 | 防回归 |
| --- | --- | --- |
| 保留 Flask 工厂、WSGI 和原 URL，以业务域组织计算 | 继续使用现有组织可保留会话、endpoint 名称、HTML、JSON 和 CLI。通用控制器基类会把几个不同的响应契约耦合在一起 | 本批逐项比对路由和 CLI 快照。CI 持续执行注册权限、页面、`init-db` 和架构边界测试 |
| 将复用规则归给业务对象 | 配对、热风险和日报的重复在三端与 cron 均有实际调用。规则归一后，调用方只负责身份、输入、展示或提交事务 | 真实页面与预热入口、跨端凭证、日报成员和 SQLite 参数上限回归 |
| 分析按用途拆分，统计保持纯函数 | 整体搬动大文件会保留重复的核验口径。拆出的共用统计与稀疏样本可以独立验证，页面特有的表格与导出仍在各自视图 | 预警核验、统计边界，以及带合成数据库的页面、CSV、XLSX 对照 |
| SQLite/Redis 按数据生命周期选用 | 关系库保存业务与事务。Redis 缓存能降级重建，游客状态和费用计数则有独立的有效期、原子性及故障策略。共用缓存连接与编解码，保留不同的失败语义 | Redis 专用 Unix socket 测试、双数据库测试、费用与游客契约 |
| 保留使用中的版本和导入入口 | 根 `config.py`、`app.py`、`core/helpers.py` 和 `services/user_service.py` 承接既有导入。无版本 Web API 与 v1 共享处理逻辑。旧版 GIS 和决策工作台都有配置入口和独立的数据用途 | 兼容导出身份、HTTP 方法与 endpoint、GIS 构建及两套页面测试 |
| 以源码和注册结果生成工程地图 | 手写逐文件清单容易过期。Python AST 覆盖延迟导入，Jinja 语法树和小程序清单覆盖字面量文件引用。HTTP 导航、数据库查询与驻留状态通过实际入口和上面的所有权表跟踪 | CI 禁止运行时显式循环、业务代码反向导入路由或工具、外部模块依赖用户包私有实现，以及静态引用指向缺失文件 |

### 第二轮架构决策

| 选择 | 理由与验证 |
| --- | --- |
| Web 路由只登记一次，保留历史入口的一层调用 | 实际限流器对匿名旧路径和 v1 的行为有区别。单独的旧入口能保留差异，删除重复业务处理及不可达的装饰器。19 对路径与限流都有回归 |
| 使用无应用上下文的规则和统计模块 | 供应商配置、数据库会话和模型训练与既有观测的判定具有不同生命周期。CI 检查极端天气、分析统计、社区历史及七日周报模块的依赖。只在同一请求内复用照护卡片的地点级结果，每位成员的消息、状态及令牌仍独立 |
| 校准参数整组应用，缓存写入随租约提交 | DLNM 在所有字段解析成功后替换在用参数。地理编码的缓存发布和所有权核验在同一数据库事务内。失败配置、接管、释放和写入回滚均有合成回归 |
| 结构升级和核验使用数据库实际连接 | 相同的相对 SQLite URI 在 Flask 与独立 SQLAlchemy 进程中可对应不同文件。传递连接保留 Flask 实例路径、内存库和事务。SQLite 的建表与盖章中断后可重试。进程内迁移沿用宿主的日志处理器，独立 Alembic CLI 从配置文件设置控制台输出 |
| 按数据字段验证导出 | 数量和气象指标保持数值类型。从病例导入的疾病名称在 XLSX 中保留文本类型。测试从真实管理入口下载并回读工作簿 |
| 保留受审查的跨层调用 | 应用工厂装配服务、游客身份恢复、审计及事务入口都有调用方。`tests/test_architecture.py` 按完整的来源和目标检查这四条边。删除依赖时同批删去例外，新增方向须重新审查 |
| 统计计算的依赖方向 | 预警和暴露分析使用 `services.analysis_statistics`。Pearson 相关系数同时被历史核心接口和研究计算使用，只在 `utils.statistics` 实现。原来的三个导入路径指向同一个函数，核心模块不再向上导入研究服务 |
| 总体与各周按逐条预警计算 Brier 分数 | `services/analysis_statistics.py` 统一等权平方误差。`tests/test_alerts_accuracy_page.py` 从固定的病例日期和预警走过实际管理入口，验证总体、每周、AUC、命中和空报。总体与周度 sharpness 仍使用各自的中心 |

### 合并主线后的架构决策

| 选择 | 理由与验证 |
| --- | --- |
| 让统计与排名接收已筛选的输入 | 将数据库和权限留在入口，避免纯计算回查全库。显式依赖清单在 `tests/test_architecture.py`。新计算依赖需覆盖允许和拒绝的例子。Ruff 全仓检查未使用导入，mypy 的模块范围以 `pyproject.toml` 为准 |
| 让工作台按授权范围批量取当前成员 | 仪表盘的跟进记录归登记社区，快照的确认和升级率还要与当前活跃成员取交集。列表求助率按登记社区计数，详情求助率再与当前活跃成员取交集。两页的 `action_rate_info` 直接展示各自的分子和分母。批量查询减少数据库往返，单社区查询继续使用 SQL 子查询以免把大量成员编号展开成参数 |
| 保留请求日与已接收日 | 新请求发起时，旧批次仍有可用的静态点位。分开记录两个日期才能在等待期间撤下预报、拒收迟到结果并保留静态地图。前端测试覆盖预选次日、首包跨日、断网、乱序和打印 |
| 共用天气传输，保留三套结果契约 | 补充日温差失败不能让已有实况失效。严格预报需返回具体错误，集合预报可继续使用另一个来源。仅在请求层合并签名与错误识别 |

### 领域边界与发布目录

| 决策 | 为什么这样划分 | 保持的行为 |
| --- | --- | --- |
| 在领域入口合并相同规则 | 通用基类需要同时理解会话、令牌和页面错误格式。让事件入口只接收已认证身份，预测入口只整理模型所需字段 | 固定个人和社区两条路由实际传给模型的 12 个字段，保留日照单位、参数优先级和各自响应 |
| 在请求、应用和任务各自的生命周期内复用数据 | 单次请求的地点映射不需要过期或跨账号失效协议。定时任务显式传入应用即可共享配置，导入派发、缓存与天气同步三个模块不再创建全局应用 | 保留命令行参数、缺少生产配置时的拒绝执行及独立任务调用 |
| 维护路径解析仅依赖标准库 | 备份脚本不需要导入 Flask、初始化 ORM 或执行环境文件。项目只承诺单行维护配置，变量插值须先由调用方提供展开后的环境值 | 配置歧义返回错误，普通缺库和可选跳过仍可区分。管理员维护显式文件优先。旧库不搬迁 |

### 缓存、批处理与跨端状态

| 决策 | 保留这一层的原因 | 边界与验证 |
| --- | --- | --- |
| 区分缓存读出的值与原始字节 | JSON 无效、键不存在、有效空列表语义不同。天气发布只在键缺失或内容仍匹配时写入。社区结果还要求计算租约属于本次请求 | Redis 仅作加速。前台 SQLite 有物理事务时复用保存点，尚未开启物理事务时由驱动管理本次缓存写入。共享内存连接池跳过独立数据库缓存读写。见 `test_weather_cache_storage.py` 和 `test_community_risk_cache.py` |
| 月额度的总数与端点数一起预占 | 先检查键和额度，再在 Redis 内一次执行，防止超限和网络超时后客户端重复计数 | 预占丢失回复时不重发。原子预占要求两个键在同一 Redis 实例，不支持跨槽事务。其他命令保留独立重试配置。见 `test_qweather_budget.py` |
| `services/pipelines/daily_risks.py:DailyRiskPlan` 管理批量候选与条件写入 | 逐配对读取造成查询量随配对数线性增长。每批最多 500 个标识，写前复查资格，唯一键冲突在保存点中恢复 | 保留显式覆盖、并发确认、求助状态与原社区快照。在线单次确认沿用原事务。见 `test_weather_sync_pipeline.py` |
| 让数据和交互分别拥有状态 | 候选绑定、主动撤销和受保护请求各自有完成条件。地图、排名和历史图表也有不同生命周期 | `test_miniprogram_session.js`、`test_community_risk_map.js`、`test_history_analysis.js` 使用异步回放或真实计算检查结果，服务端另有路由契约 |
| 以收件人为单位隔离投递失败 | 异常文本和供应商拒绝消息可能带凭证。适配器只把固定失败原因交给派发服务，单个错误不会打断其他收件人 | 成功保留原消息号和调用方响应。仍按顶层成功码处理，响应丢失后的去重取决于供应商。见 `test_wxpusher_delivery.py`、`test_push_dispatch.py` |

### 页面、数据可信度与运行边界

| 决策 | 取舍与验证 |
| --- | --- |
| 按日期保留供应商的原始窗口 | 先截取日期，再剔除缺温成员。短列、缺测和倒置极值不能让窗口外的日期提前。合法的独立均温可算统计，不反推缺失的高低温。存在可用日期时保留实际提前期，全部缺失才返回空列表。显式演示入口单独处理 |
| 分开通用与严格预报的失败策略 | 通用 `[]` 是有效的空缓存。和风入口校验每个请求日及响应和 `meta` 中的来源、失败、过期标记，失败不写入缓存。若注册抓取器返回 `expires_at`，读取按它和缓存 TTL 中更早到期者判定。工作台备用源有独立的失败冷却。旧记录不依据数值猜测真伪 |
| 区分事件操作者和成员归属 | 客户端上报由 `record_client_event` 按账号验证。服务端从已授权配对派生的操作在业务提交前调用 `pair_event_references`，事件写入时再次核验原配对与成员。换绑时保留原配对号，成员字段留空。管理员代办记管理员账号。公开确认、求助和复盘按配对照护人归因，无法据此确定点击者。业务和埋点独立提交 |
| 复用现有页面入口 | `templates/base.html` 决定加载顺序，`core/hooks.py` 为未指定 `v` 的 `url_for('static', …)` 地址生成版本。`static/vendor/bootstrap-icons/` 同步保留发行字体、样式和许可。`scripts/ui_smoke_server.py` 用临时数据库及合成账号验收，`scripts/check_responsive_ui.cjs` 验证可见内容、真实点击和回焦。npm 依赖放在 `scripts/node_modules/`，浏览器程序使用 Playwright 缓存路径 |
| 保留有用的诊断并限制日志内容 | `services/qweather_auth.py` 定义可写日志的认证错误码。本轮覆盖的天气、预报与工作台异常记录操作与安全类型。模板解析失败不打印原文，接口的兼容错误字段由各自契约验证 |

### 预警、配对与投递的改动边界

| 决策 | 依据和限制 |
| --- | --- |
| `services/weather_alerts.py:care_temperature_trigger` 只判日极值 | 两端同时达线时高温优先。小程序长者列表要求可信的和风实况和双侧极值。网页配对卡还要求湿度和热风险计算成功。推送允许单侧极值，有官方预警时优先采用官方文案。各端保留原精度。即时极端天气与慢病评分各有判据 |
| 配对服务按页面顺序签发行动链接 | `services/pairing.py:build_pair_action_links` 按当前照护人及本页编号批读，返回链接字典。复用以批读时的归属和有效记录为准，补发前再查归属及最新记录。单条入口供已验权的详情、横幅和转述使用。公开访问另验有效性。读后撤销可能使本页链接过期，刷新时重新选择 |
| 推送接收码和开关同一次写入 | `User.set_push_preferences` 由网页和小程序调用。最后一次成功提交决定两列。网页分开保存基本资料和推送，新表单携带 `profile_owner_id`，标记与当前账号不匹配时拒绝保存。无标记旧客户端仍按当前登录账号接受显式推送字段。页面归属校验只作一致性检查，身份和权限仍以服务端为准 |
| 地点解析与投递分两次查权限 | `services/push/dispatch.py` 先取活跃编号，轮到每条时按主键查当前配对。成员须属当前照护人、开启提醒且允许家庭可见。纯地点配对另行保留。临发时按同一用户和地点复核候选及账户开关，取当前接收码。增加逐条读取是为避免等待前一个地点时继续使用旧授权，无法收回已发起的外部请求 |
| 有限的日志字段 | `core/hooks.py` 的应用请求日志按已匹配的 Flask 路由模板记路径，无匹配时记 `<unmatched>`。反向代理与服务器访问日志需单独核验。问答收到上游响应时保留 HTTP 状态和耗时，连接失败仅记录异常类型。社区、通知、健康指标和后台日期等失败只记录操作和异常类型。不要把异常对象、原始路径和供应商响应头传入这些日志 |
| 连接归创建方，测试依运行环境分开 | `migrations/env.py` 仅在独立建应用的分支退出上下文后释放自建池，外部传入的连接和事务由调用方关闭。Windows 启动器依赖就绪后调用 `init-db --if-new`，仅为新建的本地 SQLite 建表。已存在的非空库跳过这步，零字节文件中止。应用仍按原配置初始化管理员。源码专属检查由默认 CI 执行，发布目录排除 `source_checkout` |

### 从页面移出的业务规则

| 决策 | 改动约束和理由 |
| --- | --- |
| 预警查询、核验和准确率分开 | 改筛选或 UTC 投影去 `alert_reports`，改连续观察窗口、命中规则或 CAP 概率映射去 `alert_evaluation`，改分组和可靠性分箱去 `alert_accuracy`。Brier 和 ROC AUC 公式归 `analysis_statistics`。计算层不依赖 Flask、数据库或页面。把阈值存在一次报表的 `AlertEvaluation` 中，按地点、是否县域样本、分位区分。即使本地社区恰好名为 `__GLOBAL__`，两类阈值也分别缓存。逐日归组仍沿用历史字符串键 |
| 单条与逐日核验保留各自分母 | 同日多条预警逐条计数，重叠随访在同一基线下逐日去重。最少有效天数只数有记录日。达标后按完整窗口计算分位数，无记录日计零。日期轴与已被预警覆盖的事件数由 `daily_trend` 提供，两个模板共用 `static/js/alert-trend.js` |
| 配对每日登记由业务操作决定提交 | `care_activity.find_daily_status` 只查询。首次写入记录配对当时的社区。照护入口按需读取天气，公开行动可以用已有风险补空。已有状态的社区不随转出日后的配对改写。作业重算与页面登记的写入条件不同 |
| 首页和家庭列表共用有序的成员与可空画像 | `services/family_members.py` 用账号约束左连接，无画像成员仍在列表。按创建时间倒序，同刻按成员 ID 升序，防止新增索引改变首页各指标首次找到的值。首页与列表各自决定如何展示缺项 |
| 即时自评只维护一份题目 | `core/health_assessment.py` 定义顺序、表单名、允许码、默认值、分数和权重。`services/user/assessment_service.py` 读取这组表单字段，`health_risk_service` 规范化后评分。页面的已答数只取实际选中项，跳过题目沿用既有评分默认值。新增选项须同时通过真实表单提交与分数回归 |

### 读取、提交和失败处理

| 决策 | 理由与保留的行为 |
| --- | --- |
| 每日登记只在写入边界解决竞争 | `care_activity.get_or_create_daily_status` 以配对和日期为键。SQLite 与 PostgreSQL 冲突时重读已存在的行，其他方言仍普通插入。首写保留社区快照，已知风险只补空。两个并发请求仍可能各取一次天气。业务入口负责提交和成功提示 |
| 先提交评估，再处理提醒 | 正式评估和各条提醒可分别提交。评估入口要求通知服务向上报告存储故障，回滚未提交部分并提示已保存，避免重复提交。关闭通知或达到限额属于正常跳过。其他调用方遇故障仍由通知服务回滚并返回 `None` |
| 家庭排序与紧急联系各自保留语义 | 画像列表按成员登记时间排序。老人页保留原本人关联查询，损坏记录跳过，姓名和号码取同一份画像。只投影号码可能让数据库改用覆盖索引，改变首个号码。浏览器端本机联系人是另一个数据源 |
| 统计范围由报表服务决定 | `services/admin_statistics.py` 提供 `dashboard_statistics`、`record_statistics`。后台蓝图负责鉴权和日期解析。跨社区图只用日期窗口，排除社区为 `NULL` 的记录，保留空字符串和未登记社区。明细图另按所选社区筛选，病种总数只排除病种为 `NULL` 的行。下拉选项和风险图复用一次社区目录查询 |
| 日照换算共用一份规则 | `core/weather_values.py` 的 `sunshine_seconds` 按显式秒、显式小时、旧小时的顺序选首个非 `None` 字段。格式无效时直接取当前入口的默认值。接口拒绝所选小时值超过 24 的输入。模型直调把超限显式小时截到一天，对超限旧值使用实例填充值。传入模型的历史特征名 `sunshine_hours` 仍表示秒，组包时同时提供优先级更高的显式秒字段 |
| 模型与诊断分别控制可见字段 | 受支持的旧训练配置可以缺少可选项。`ml_prediction_service` 先验证已有字段，再发布加载状态；状态保留运行版本及预期版本，不返回失败路径。登录、评估、后台图表和地图诊断不展开表单或原始异常。真实业务审计与权限判断仍独立执行 |
| 地图视图使用同一份业务结果 | 社区页由 `community-risk.js` 组织加载，`community-risk-map.js` 和 `community-risk-charts.js` 分别管理地图和图表。工作台用 `heat_risk_workbench_service.combine_daily_level` 生成 5×5 等级表，随 HTML 一次交付。空间图层和巡访排序遵循同一计算。地图库缺席仍展示列表，矩阵损坏时停止初始化 |

### 三种评估的责任边界

| 模块 | 负责的规则 | 不随迁移改变的口径 |
| --- | --- | --- |
| `services/personal_risk_levels.py` | `personal_risk_levels` 从个人融合分、三条路径原分和筛查分生成等级、概率、区间、CAP 语义和行动矩阵 | 慢病分参与融合，不参与三条路径的离散度。使用原分分档，显示时才舍入。先确定紧急度，调整确定性后再算矩阵。个人和社区矩阵阈值保持独立 |
| `services/ml_personal_risk.py` | `interpret_personal_risk` 解读按天气调整后的分类排序。`ml_prediction_service` 负责特征、模型加载、排序、慢病解释适配和社区加权 | 个人分档 40/70，社区分档 40/60。个人建议只读前三个类别，社区仍按年龄分层。不能用这个分数替换自评结果 |
| `services/dlnm_priors.py` | 文献参数和分段 RR 计算。`dlnm_risk_service` 管训练、校准状态和选择曲线所需的上下文 | 已训练模型在温度分箱稀疏或局部曲线需要回退时使用实例先验。有效校准档走独立插值。整模型未训练时保留标记为 `untrained_fallback` 的简化公式。保留分位点等号和冷、热两端不同的分段方式 |

### 工作台发布与请求边界

| 决策 | 改动位置及原因 | 回归入口 |
| --- | --- | --- |
| 一次请求只使用一对网格文件 | `heat_risk_grid.current_grid_files` 在请求开始组装时捕获底图和评分版本，传给站内村点、目录和当日阈值。`utils/file_digest.py` 提供流式摘要和文件标识。仅用修改时间无法发现保留时间的替换，读取版本不符时不得填充旧缓存。缺乏可靠变更时间的平台按内容区分 | `test_heat_risk_grid_cache.py` 覆盖原位改写、目录切换、发布与回滚。`test_static_asset_versions.py` 核对 CSS、JS 链接与其他静态文件的不同缓存契约 |
| 先核对来源和标识，再读取评分 | `heat_risk_workbench_service.build_workbench_data` 从实际参与计算的字节生成来源指纹。`heat_risk_grid.match_grid_cell` 让两类村点共用按版本建立的行号索引。底图指纹、ID 唯一性或集合不符时整批停用村点评分。有效 ID 可乱序，共边仍取字典序首格 | `test_heat_risk_poi.py`、`test_heat_risk_grid_cache.py`、`test_heat_risk_workbench_frontend.js` |
| 浏览器校验收到的底图 | `static/js/heat-risk-workbench.js` 先读取评分文件，再由 `fetch` 的 `integrity` 校验底图。两次读取串行，避免同名同 ID 的旧几何被套上新评分。浏览器不支持校验、摘要不符或网格中心无效时停止初始化。逐日接口仍是独立请求 | `test_heat_risk_workbench_frontend.js` 检查成功和拒绝路径，`scripts/ui/heat-exposure-gis.cjs` 用合成底图验证浏览器加载 |
| 计算与制图分离 | `heat-grid-geometry.js` 给两页返回未舍入的正交外框。科研页自行保留九位小数并检查环面积，工作台保留全精度。社区圈距和工作台测距使用的半径与单位不同，保留各自口径 | `test_heat_risk_workbench.py` 实跑 JS 与 Python 的正反换算和距离，浏览器巡检核对科研页的原生与正交几何 |
| 仅发布完整的网格索引 | `heat-risk-grid.js` 的 `prepareGrid` 按评分顺序一次建 ID 索引，直接填入乱序几何，检查完整性后返回本次调用的结果。页面负责请求与装配结果的采用。原始村目录保留给后续榜单重验，显示目录在断网时维持上次降级 | `test_heat_risk_workbench_frontend.js` 在无页面环境验证装配，用 Node 模拟 DOM 和请求验证目录互补、冲突、断网和恢复 |
| 区分缺测范围 | 水面、未评分或静态等级损坏的村保留位置，退出自动巡访。合法等级的可选分数、热点和距离各自判断。分数缺失时无高温日摘要不称其为最高分。人口为零不推算老人数，正人口且老年比例为零时仍能得到零 | `test_heat_risk_workbench.py`、`test_heat_risk_workbench_frontend.js` |

`services/dlnm_risk_service.py` 在包内与按文件加载时仅复用同一目录的 `services` 包。外部宿主已有同名包时按模型所在目录解析 `dlnm_priors.py`，避免改变宿主的模块搜索路径。发布独立分析副本时需同时保留这两个文件。别名和同名包场景见 `test_dlnm_priors.py`。

### 重建工程地图

在依赖已安装的 Python 3.12 环境中运行以下命令。两个 DOT 文件分别用于模块级与跨层查找。注册清单可按 URL 或 endpoint 检索。`--impact` 从模块或文件反查直接及间接调用方。

```sh
mkdir -p build/architecture
python scripts/architecture_graph.py --impact services/weather_observation.py
python scripts/architecture_graph.py --impact core/database_paths.py
python scripts/architecture_graph.py --html > build/architecture/index.html
python scripts/architecture_graph.py --dot > build/architecture/runtime.dot
python scripts/architecture_graph.py --all --ui --dot > build/architecture/all.dot
python -m flask --app core.app:create_app routes --sort endpoint > build/architecture/routes.txt
```

`tests/test_architecture.py` 检查运行模块的循环、已审查的反向导入、缓存表归属及离线边界。在线模块不得直接导入 `services.pipelines` 下的作业。多个入口共用的业务代码放在相应服务中。扫描普通导入时涵盖函数体内的延迟导入。对 `runpy.run_module`，仅识别模块级无别名导入及首个位置参数为普通仓内模块名字面量的调用。遇同名绑定跳过，动态字符串和运行时选择的路径需另查。

`--html` 和 `--impact` 自动覆盖运行模块、页面和工具。离线页面可按文件或模块搜索，沿依赖和调用方追踪受影响的测试。图只描述显式引用，不能判定包属性访问、运行时注入或真实流量。未打包测试目录中的同级导入也纳入检查，测试文件间不直接导入用例。

`scripts/check_responsive_ui.cjs` 组织引擎、视口和角色。`scripts/ui/` 下的 `page.cjs` 管通用操作，`navigation.cjs`、`chat.cjs`、`health-pages.cjs`、`risk-pages.cjs`、`heat-exposure-gis.cjs` 各管一组交互。`tests/test_architecture_scripts.py` 要求巡检脚本可达且无环。Node 依赖扫描仅识别连续文件头中支持的字面量 `require` 和本地文件读取，不遍历安装目录或推断动态路径。

模板图连接 Python 中字面量的 `render_template`、Jinja 的继承和引用、`url_for('static', filename=字面量)`。首页按数据拼接的生活场景插图由 `templates/index.html` 与 `static/illustrations/lifestyle/` 配套，Leaflet 自带 CSS 按相对路径加载同目录下的 `images/`。小程序清单连接页面文件，JS 字面量 `require` 连接请求、配置和绑定模块。HTTP、插件、运行时选取的来源和数据文件可从入口表、路由清单与对应契约测试追踪。

工程进度、实测数量与待决事项见[治理记录](REFACTOR_PLAN.md)。部署、备份、数据权限及费用配置见[部署文档](DEPLOYMENT_SECURITY.md)和[资源限额](RESOURCE_LIMITS.md)。
