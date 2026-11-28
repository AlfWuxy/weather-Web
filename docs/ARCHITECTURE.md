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
| 配置 | `core/config.py:configure_app`、`core/constants.py` 的静态默认值（根 `config.py` 保留导入契约）、`.env.example` | 应用配置与部署环境分开；SQLite 路径和连接选项由配置层解析 |
| 身份与权限 | `core/auth.py` 加载用户，`core/security.py` 管 CSRF、哈希和限流键，`core/community_access.py` 判定患者资料范围 | 正式账号和照护关系保存在数据库；游客以独立会话身份访问临时体验数据；小程序验证 Bearer token |
| 业务数据 | `core/db_models.py`、`core/resource_budget.py` 定义表，`migrations/` 管已有数据升级 | 配对、每日确认、家庭成员、通知、投递和额度有各自的主键与事务边界；空库建表并 stamp，旧库走 Alembic |
| 游客状态 | `core/guest.py`、`services/guest_experience.py` | 会话只持有身份等小量信息；服务负责临时存储、有效期、容量及不可用响应 |
| 天气与预报 | `core/weather.py` 负责应用内 fetcher、缓存与来源验证；`services/weather_service.py` 负责供应商请求；`forecast_service.py` 生成健康预报 | Redis/SQL 缓存、实测历史和演示数据具有不同来源与时效；来源或字段缺失时，各入口遵守既有降级契约 |
| 风险与研究模型 | `heat_action_service.py`、`chronic_risk_service.py`、`dlnm_risk_service.py`、`ml_prediction_service.py` 和 `services/pipelines/` | 热行动、慢病风险、DLNM 相对风险、分类概率有不同输入与输出；模型配置、特征顺序和单位与发布产物配套 |
| 社区与 GIS | `community_risk_service.py` 与 `community_risk_cache.py` 计算及缓存社区指标；`heat_exposure_gis_service.py`、`heat_risk_workbench_service.py`、`heat_risk_poi_service.py` 分别负责旧版图层、每日决策与点位；共用 `heat_risk_grid.py` 读取底图并定位 | 版本化 GeoJSON/JSON、预报日和核验日期各有时效；候选点位、营业状态、设施核验和空间位置须分别保留 |
| 预警与投递 | `warning_service.py` 读取官方预警；`services/push/dispatch.py` 决定触发、去重和记录；`wxpusher.py` 发送 | 投递行记录结果。重试、并发和费用按供应商及投递规则处理；告警颜色、CAP 严重度、热行动等级各用自己的语义 |
| 日志与错误 | `core/hooks.py` 管请求标识和输入边界；`core/audit.py`、`utils/audit_log.py` 管审计；`core/usage.py`、`analytics_privacy.py` 管埋点；`utils/error_handlers.py` 管通用 API 异常 | 数据库审计、结构化安全日志、允许字段受限的产品埋点有不同消费者；端点的状态码、错误字段、页面重定向由契约测试覆盖 |
| 页面与设计 | `templates/base.html` 管全局资源顺序、导航；`templates/partials/` 管共享片段；`static/css/yilao.css` 等主题层和页面专属样式按加载顺序生效 | 浏览器临时交互归具体组件；旧 GIS 与工作台可配置切换。涉及主题或脚本的改动验证对应页面、数据缺失及浏览器状态 |
| 小程序 | `miniprogram/app.json` 定义入口；`miniprogram/utils/request.js` 对应 `blueprints/mp_api.py` | 返回体、分页元数据、401、设备绑定和服务端撤销有 Node 与 Flask 双侧测试 |
| 测试与工具链 | `pytest.ini`、`tests/conftest.py`、`.github/workflows/ci.yml` | Conda Python 3.12，pytest 默认集和手工契约，Node 原生测试。Shell 包装器、数据库初始化和仓库边界均有独立检查 |

## 架构决策

| 决策 | 依据与取舍 | 防回归 |
| --- | --- | --- |
| 由工厂接线，路由、域服务、CLI 各自拥有入口 | 在用的 Jinja、Flask JSON、小程序和命令行均保留约定。增加统一控制器基类会给多个契约增加间接层。 | `tests/test_architecture.py` 检查反向导入，路由与 CLI 测试检查调用行为 |
| 从导入源码生成依赖图 | 静态 AST 能读取函数内的延迟导入，也能在没有第三方模型或凭据时工作。运行时注册和模板依赖以真实入口验证。 | 环按有向边识别，治理记录随迁移收紧 |
| 模型、天气和 GIS 保留领域口径 | 供应商、年份、量纲、地理坐标系、是否核验决定可用性。改动共享计算需要先验证历史输入和输出。 | 参见 GIS 方法文档、模型契约测试及 `docs/open_source_integration_adr.md` |

部署、备份与权限的操作入口见 `docs/DEPLOYMENT_SECURITY.md`、`docs/RESOURCE_LIMITS.md`、`scripts/deploy.sh` 和 `scripts/backup.sh`。工程进度与待决事项见 `docs/REFACTOR_PLAN.md`。
