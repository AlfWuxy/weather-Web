# 宜老天气通架构

本图以 Git 主线为准。浏览器、微信公众号入口与微信小程序共享 Flask 和 SQLAlchemy。公开行动页按短码或行动链接识别照护关系，登录用户、游客和小程序各有自己的身份与数据边界。

```mermaid
flowchart LR
    Web[浏览器 / 公众号] --> Views[Jinja 页面蓝图]
    MP[小程序页面] --> Request[utils/request.js] --> API[mp_api 蓝图]
    Web --> APIWeb[Web API]
    Factory[core.app.create_app] --> Views & API & APIWeb
    Views & API & APIWeb --> Care[照护 / 社区 / 游客服务]
    Views & APIWeb --> Risk[健康预测 / GIS / 分析]
    Care & Risk --> Weather[天气来源校验与缓存]
    Weather --> Providers[和风 / Open-Meteo]
    Care & Weather --> DB[(SQLAlchemy / SQLite)]
    Weather --> Redis[(可选 Redis)]
    Jobs[CLI / pipelines] --> Weather & DB
    Jobs --> Dispatch[预警与推送去重] --> Delivery[WxPusher]
    Risk --> Assets[版本化模型 / GIS 静态数据]
```

运行 `python scripts/architecture_graph.py --dot` 可生成具体到模块的有向图，`--all --dot` 同时包含脚本、迁移和测试。不带参数可查看处于环中的有向边。图包含 Python 源码中的相对、绝对、条件和延迟导入。加上 `--ui` 会从 Python 视图连接到 Jinja 模板、宏、静态文件，以及小程序清单和 CommonJS 字面量引用。框架注册、包初始化副作用、动态字符串查找和 HTTP 调用需要从下表的入口追踪。

## 入口、状态所有权与验证

| 修改对象 | 权威来源和接口 | 状态范围与主要契约 |
| --- | --- | --- |
| 应用、路由、CLI | `app.py` 导出 WSGI 应用与历史模型名，`core/app.py` 装配扩展、蓝图、CLI | URL、HTTP 方法、endpoint、登录与限流装饰器以注册后的 `app.url_map` 和路由测试为准 |
| 配置 | `core/config.py:configure_app`、`core/constants.py` 的静态默认值（根 `config.py` 保留导入契约）、`.env.example` | 应用配置与部署环境分开。SQLite 路径和连接选项由配置层解析 |
| 身份与权限 | `core/auth.py` 加载用户，`core/security.py` 管 CSRF、哈希和限流键，`core/client_ip.py` 解析可信代理来源，`core/community_access.py` 判定患者资料范围 | 正式账号和照护关系保存在数据库。游客以独立会话身份访问临时体验数据。小程序验证 Bearer token |
| 业务数据 | `core/db_models.py`、`core/resource_budget.py` 定义表，`migrations/` 管已有数据升级 | 配对、每日确认、家庭成员、通知、投递和额度有各自的主键与事务边界。空库建表并 stamp，旧库走 Alembic |
| 游客状态 | `core/guest.py`、`services/guest_experience.py` | 会话只持有身份等小量信息。服务负责临时存储、有效期、容量及不可用响应 |
| 天气与预报 | `core/weather.py` 负责应用内 fetcher、缓存与来源验证。`services/weather_service.py` 负责供应商请求。`forecast_service.py` 生成健康预报 | 可选 Redis 的连接与 JSON 读写归 `core/redis_cache.py`。SQL 缓存、实测历史和演示数据具有不同来源与时效。来源或字段缺失时，各入口遵守既有降级契约 |
| 风险与研究模型 | `heat_action_service.py`、`chronic_risk_service.py`、`dlnm_risk_service.py`、`ml_prediction_service.py` 和 `services/pipelines/` | 热行动、慢病风险、DLNM 相对风险、分类概率有不同输入与输出。模型配置、特征顺序和单位与发布产物配套 |
| 社区与 GIS | `community_risk_service.py` 与 `community_risk_cache.py` 计算及缓存社区指标。`heat_exposure_gis_service.py`、`heat_risk_workbench_service.py`、`heat_risk_poi_service.py` 分别负责旧版图层、每日决策与点位。共用 `heat_risk_grid.py` 读取底图并定位 | 版本化 GeoJSON/JSON、预报日和核验日期各有时效。候选点位、营业状态、设施核验和空间位置须分别保留 |
| 预警与投递 | `warning_service.py` 读取官方预警。`services/push/dispatch.py` 决定触发、去重和记录。`wxpusher.py` 发送 | 投递行记录结果。重试、并发和费用按供应商及投递规则处理。告警颜色、CAP 严重度、热行动等级各用自己的语义 |
| 日志与错误 | `core/hooks.py` 管请求标识和输入边界。`core/audit.py:write_audit_entry` 在调用方事务内写保存点，`utils/audit_log.py` 负责结构化安全日志。`core/usage.py`、`analytics_privacy.py` 管埋点。`utils/error_handlers.py` 管通用 API 异常 | 数据库审计、结构化安全日志、允许字段受限的产品埋点有不同消费者。端点的状态码、错误字段、页面重定向由契约测试覆盖 |
| 页面与设计 | `templates/base.html` 管全局资源顺序、导航。`templates/partials/` 管共享片段。`static/css/yilao.css` 等主题层和页面专属样式按加载顺序生效 | 浏览器临时交互归具体组件。旧 GIS 与工作台可配置切换。涉及主题或脚本的改动验证对应页面、数据缺失及浏览器状态 |
| 小程序 | `miniprogram/app.json` 定义入口。`miniprogram/utils/request.js` 对应 `blueprints/mp_api.py`，`miniprogram/utils/binding.js` 管绑定、替换与撤销 | 返回体、分页元数据、401、设备绑定和服务端撤销有 Node 与 Flask 双侧测试 |
| 测试与工具链 | `pytest.ini`、`tests/conftest.py`、`.github/workflows/ci.yml` | Conda Python 3.12，pytest 默认集和手工契约，Node 原生测试。Shell 包装器、数据库初始化和仓库边界均有独立检查 |

## 按业务改动定位代码

| 改动 | 写入规则的位置 | 主要调用者与校验 |
| --- | --- | --- |
| 照护配对、短码和行动链接 | `services/pairing.py` 的 `create_pair_record`、`build_pair_action_link`、`create_pair_link_record` | 公开入口、照护人后台与小程序。调用方决定事务何时提交，令牌、旧链接、撤销和访问范围都有回归 |
| 热风险级别和行动建议 | `services/heat_action_service.py` 计算分级，`services/care_guidance.py` 负责天气准入、连续热日、可展示行动 | 风险页和签到页通过同一个 Jinja 组件渲染三个个人阈值。浏览器只保存选择，日报使用正式分级 |
| 日报、逾期升级和七日序列 | `services/care_activity.py` 的 `community_snapshot`、`refresh_community_daily`、`recent_pair_series` | 公开行动、照护人详情、社区工作台与天气同步定时任务。任务可传入明确的成员批次和日期 |
| 社区地图与个人风险 | `community_risk_inputs.py` 定义疾病筛选和窗口边界，`community_risk_service.py` 生成档案和风险图，`community_risk_cache.py` 管结果复用 | HTTP 和预热使用相同的计算输入与键。单社区读取命中时走名称索引。个人评估保留社区实测字段及缺失标记 |
| 研究窗口、百分位和预警核验 | `services/analysis_statistics.py` 提供数值函数，`services/alert_evaluation.py` 的 `VisitBaselines` 定义有效天数、无就诊日和命中口径 | `blueprints/analysis.py` 集中注册 URL，暴露分析、预警核验、报表视图分别归 `analysis_exposure.py`、`analysis_alerts.py`、`analysis_reports.py` |
| 训练与推理特征 | `services/model_features.py` 和 `utils/parsers.py` 管已共享的季节、年龄与类别转换。`models/feature_config.json` 给出随产物发布的特征顺序 | 五种训练配方与在线推理保留各自的输入缺失策略。年龄五段与优化模型六段的分界分别有测试 |
| 管理页面访问 | `core/auth.py:admin_page_required` 统一匿名跳转与非管理员拒绝。患者数据范围由 `core/community_access.py` 判断 | 管理和分析页面共用页面权限，个人年度报告和小程序 Bearer 端点沿各自契约鉴权 |
| 浏览器交互和设计 | `templates/base.html` 决定样式加载顺序，`templates/partials/heat_adjust.html`、`static/js/heat-adjust.js` 与 `static/js/clipboard.js` 分别拥有阈值和复制交互 | 全局变量按 CSS 最终级联值维护。老人模式、页面覆盖、浏览器授权失败和埋点分别有各自语义 |

表中未带目录的社区模块位于 `services/`，分析视图位于 `blueprints/`。并行改动可以按表中业务行分工。跨入口改字段时，先在权威实现和对应契约测试定好取值、单位、空值与访问范围，再迁移页面、API 和定时任务。

## 可变状态的范围

| 范围 | 所有者 | 生效与失效条件 |
| --- | --- | --- |
| 数据库和事务 | SQLAlchemy 会话、28 张业务及额度表、Alembic | 正式身份、病例、照护关系、日报、审计、投递按事务持久化。部署迁移的依据是 Alembic 版本与库内数据 |
| Flask 实例 | `app.extensions` 中的数据库启动标记、天气供应商、Redis 连接和冷却期限，及游客存储适配器 | 两个工厂实例分别初始化。应用内可显式停用天气源，离线代码也可显式注册默认源 |
| 请求或命令上下文 | `flask.g` 中的请求身份和社区服务，SQLAlchemy 当前会话 | 同一上下文复用社区服务，退出后释放。地图计算前刷新全集，缓存命中可直接返回。离线演示档案有独立实例 |
| 进程内可重建数据 | 社区结果的弱引用应用缓存、GIS 空间索引和发布模型对象 | 社区结果按应用设容量和 TTL，GIS 数据随发布文件变化重新读取。依赖磁盘文件的模型加载和版本在模型服务内处理 |
| Redis 逻辑库 | 结果缓存、计算租约、游客临时状态与供应商月度计数 | 同一部署的 worker 共享逻辑库及键。社区结果按日期、可见社区范围、天气等参数区分。发布为原子条件写入，失败只释放自己的租约。独立数据环境使用各自的 Redis 逻辑库 |
| 客户端 | Flask 会话、浏览器本地偏好、小程序设备存储 | 浏览器键 `heat_threshold_adjust` 负责显示偏好，小程序键 `api_token` 由绑定模块维护。服务端在每次认证时核验持有的凭证 |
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

### 重建工程地图

在依赖已安装的 Python 3.12 环境中运行以下命令。两个 DOT 文件分别用于模块级分析与全仓查找，注册清单可按 URL 或 endpoint 检索。

```sh
mkdir -p build/architecture
python scripts/architecture_graph.py --dot > build/architecture/runtime.dot
python scripts/architecture_graph.py --all --ui --dot > build/architecture/all.dot
python -m flask --app core.app:create_app routes --sort endpoint > build/architecture/routes.txt
```

模板图连接 Python 中字面量的 `render_template`、Jinja 的继承和引用、`url_for('static', filename=字面量)`。首页按数据拼接的生活场景插图由 `templates/index.html` 与 `static/illustrations/lifestyle/` 配套，Leaflet 自带 CSS 按相对路径加载同目录下的 `images/`。小程序清单连接页面文件，JS 字面量 `require` 连接请求、配置和绑定模块。HTTP、插件、运行时选取的来源和数据文件可从入口表、路由清单与对应契约测试追踪。

工程进度、实测数量与待决事项见[治理记录](REFACTOR_PLAN.md)。部署、备份、数据权限及费用配置见[部署文档](DEPLOYMENT_SECURITY.md)和[资源限额](RESOURCE_LIMITS.md)。
