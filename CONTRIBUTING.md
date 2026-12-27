# Contributing

本项目当前主要由个人维护，但开发流程按正式产品仓库执行。目标不是“随手改完就算”，而是让每次改动都能被回看、被验证、被复盘。

进入仓库前，先读这些文件：

1. `docs/REPO_OPERATION_PROTOCOL.md`
2. `docs/REPOSITORY_CONTENT_POLICY.md`
3. `docs/AI_COLLABORATION_AND_BACKUP_PLAYBOOK.md`
4. `README.md`

如果和其他文档冲突，优先级如下：

1. `docs/REPO_OPERATION_PROTOCOL.md`
2. `docs/REPOSITORY_CONTENT_POLICY.md`
3. `docs/AI_COLLABORATION_AND_BACKUP_PLAYBOOK.md`
4. `README.md`

## 一条迭代的标准路径

1. 先同步本地基线：`git fetch origin --prune`，必要时在 `main` 上执行 `git pull --ff-only`
2. 先在 Notion“网站迭代库”中创建或确认条目
3. 如果当前执行者没有 Notion 访问能力，先在 PR 描述里写清条目占位和后续回填责任
4. 明确本次只解决一件事
5. 从 `main` 拉出分支
6. 在分支上开发并小步提交
7. 补充测试或验证记录
8. 未验证完成前先提交 Draft PR
9. 通过后使用 squash merge 合并
10. 回 Notion 更新状态、PR 链接和验证结果

## 分支命名

推荐格式：

- `feature/<short-name>`
- `fix/<short-name>`
- `chore/<short-name>`

如果是 AI 助手执行，推荐使用带执行者前缀的格式：

- `codex/feature/<short-name>`
- `codex/fix/<short-name>`
- `codex/chore/<short-name>`
- `claude/feature/<short-name>`

示例：

- `feature/wechat-entry`
- `fix/mobile-login`
- `chore/repo-cleanup`

## Commit 规范

提交标题统一使用前缀：

- `feat: 新功能`
- `fix: 修复问题`
- `refactor: 重构`
- `docs: 文档更新`
- `style: 样式调整`

示例：

```text
feat: 新增老人模式快捷入口
fix: 修复社区风险页地图空白问题
docs: 补充仓库开发流程说明
```

要求：

- 一次 commit 尽量只表达一个动作
- 不使用 `update`、`misc`、`test` 这类模糊标题
- 文档、样式、重构尽量和功能修复分开提交
- commit 前先看 `git diff --staged`
- 默认不要直接使用 `git add .`

## Pull Request 要求

每个 PR 默认只做一件事，并在描述中回答三件事：

1. 这次改了什么
2. 为什么要改
3. 怎么验证改动生效

默认合并方式：

- 使用 `squash merge`
- 保持 `main` 历史整洁

默认状态：

- 未验证完成前使用 Draft PR
- 每个 PR 都要写清楚当前分支名与对应 Notion 条目

## 按模块协作

在[架构地图](docs/ARCHITECTURE.md)定位业务规则和状态的所有者。在仓库根目录运行以下命令，可从改动文件反查直接调用者、间接依赖它的页面与测试。

```bash
mkdir -p build/architecture
python scripts/architecture_graph.py --html > build/architecture/index.html
python scripts/architecture_graph.py --impact services/public_actions.py
python scripts/architecture_graph.py --impact templates/partials/heat_adjust.html
python -m pytest -q tests/test_architecture.py
```

打开 `build/architecture/index.html` 可离线搜索文件、上游调用方和相关测试。该文件从当前检出的源码生成，改动后重新生成，勿提交。`--impact` 可同时接收多个路径。图覆盖显式 Python 导入、页面文件、Shell 入口和 Node 文件头中的字面量引用。确认具体边界时再跑行为测试，前端使用 `node --test tests/test_*.js`。子进程、包初始化和动态拼接的文件需另查。涉及动态注册、HTTP、数据库、定时任务或小程序请求时，沿架构地图找到真实入口，补相应的行为对照。并行修改同一个契约时，先约定字段、权限、缺失值和负责迁移的调用者，在同一次提交中完成替换。

## 浏览器验收

修改布局、登录态页面、菜单、动效或静态资源时，先按下节安装 Python 依赖，再从仓库根目录运行以下命令。Node.js 使用 20 或以上版本。浏览器由 `scripts/package-lock.json` 中的 Playwright 版本确定。

```bash
npm ci --prefix scripts --include=dev --ignore-scripts --no-audit --no-fund
scripts/node_modules/.bin/playwright install chromium firefox webkit
python scripts/ui_smoke_server.py
```

Linux 首次安装可按 CI 追加 `--with-deps`。本地定位单个引擎时可以用 `UI_QA_ENGINES=webkit python scripts/ui_smoke_server.py`。CI 运行全部三个引擎。不要将浏览器检查指向真实站点。

安装完成后，脚本只启动本机临时站点，使用临时 SQLite 和四种合成账号。页面访问外站、出现未声明的错误或应用尝试读取真实数据目录时，验收会报错。缺天气时，社区风险页须显示缺数提示。检查包括七种视口下的首页与导航，320、390、1440 像素宽另跑完整页面集，包括大字开关、问答回焦和照护回执。真正的手机、第三方地图和生产推送还需另行验收。修改测试页面清单时同步核对相应角色的访问权限和缺数行为。

## 测试与验证

完整源码验收在 Linux 或 macOS 上进行。准备 Git、Bash、Python 3.12、Node.js 20 和 npm，确保 PATH 中有 `redis-server`、`rsync` 和 `sqlite3`。发布过滤测试需要真实的本地 rsync，缺少 sqlite3 命令行会跳过部分备份验证。Windows CI 单独检查启动器。

并发测试会启动专用 Redis 子进程，用临时 Unix socket 通信并在用例结束时关闭。若缺少该命令，并发用例会跳过，`pytest -rs` 会列出原因。

另有 Python 3.10 兼容任务，只安装 `requirements.txt`，通过 `scripts/deployment_security.sh` 中的 `rsync_release` 把检出内容复制到临时目录，再按部署使用的标记运行测试。复制和测试步骤不会连接部署服务器。Git 索引和 `.env.example` 只存在于源代码检出中，依赖它们的两项测试由 3.12 主任务执行。调整发布过滤时，在 `tests/test_sync_script.py` 同时验证排除项和必须保留的运行文件。

在 macOS 上可以先激活项目环境 `case-weather-py312`，再执行与 CI 相同的验收命令。

```bash
python -m pip install -r requirements-dev.txt
redis-server --version
rsync --version
sqlite3 --version
python3 scripts/repo_lint.py --ci
python -m ruff check .
python -m mypy
python -m pytest -q -rs -W error::DeprecationWarning -W ignore::DeprecationWarning:flask_login.login_manager
python -m pytest -q -m "manual and not network"
node --test tests/test_*.js
```

`repo_lint.py --ci` 使用 Git 和 Python 标准库检查已跟踪文件及未被 Git 忽略的未跟踪文件。路径规则在各层拦截 `.env` 和 `.env.*`，允许文件名恰为 `.env.example` 的模板。检查逐层打开仓库内的常规文件，遇到符号链接会中止验收。每个文件限 10 MiB，凭据特征检查沿用 `tests/` 和 `.github/workflows/ci.yml` 两处例外。检查失败时只显示问题类型与经过转义的相对文件名。Git 枚举或文件读取失败也会中止验收。

静态检查范围由 `pyproject.toml` 定义。全仓检查未定义名称、未使用导入、局部变量先用后赋及可变默认参数。兼容入口用同名导出或 `__all__` 声明。仅为注册而导入的模块在对应行说明用途。照护、预警核验、社区及预报统计、GIS 网格、天气判定与数值解析等模块还检查类型。新增跨端规则应同步修改对应的契约测试和架构地图。重大取舍在现有架构决策表记下备选方案、取舍理由和可重跑的验证。

日常开发可先按影响范围运行相关测试，页面或 API 的手动验证结果记入 PR。供应商联网诊断须显式运行 `python -m pytest -m network`，会使用本地配置的认证和供应商配额。Flask-Login 的弃用告警仅在上述命令中精确过滤。

本地与 CI 共用 `pytest.ini`。解释器报告的资源告警及对象清理异常会使测试失败。静态文件响应可用 `with client.get(...) as response`。SQLite 连接的事务上下文只控制提交或回滚，关闭连接还需 `contextlib.closing`。Python 3.13 起，标准库 `sqlite3` 会警告未关闭的连接。CI 的 Python 3.10 和 3.12 任务均不会报告这类连接泄漏。修改连接生命周期时，另用 Python 3.13 或以上版本运行相关测试。

## 开工前检查

每次开始前，先运行：

```bash
git fetch origin --prune
git branch --show-current
git status --short
git diff --staged
```

如果当前在 `main` 且准备修改文件，先新建分支，不要直接在 `main` 上开发。

## 多 AI / 多人协作

如果 Codex、Claude Code 和人工可能同时修改仓库，推荐使用 `git worktree` 做隔离。

示例：

```bash
git worktree add ../weather-web-codex -b codex/chore/<short-name> main
git worktree add ../weather-web-claude -b claude/feature/<short-name> main
```

不要让多个执行者共用同一个工作分支。

## 仓库边界

主仓库只保留产品本体相关内容。以下内容不要再提交进来：

- `.claude/` 等本地 Agent / AI 工具状态
- `.playwright-cli/`、`output/playwright/` 等调试产物
- `__pycache__/`、`.DS_Store` 等本地缓存
- `* 2.*` 这类重复备份文件

如需保留历史参考，请迁移到本地归档区或私有 ops 仓，不要继续污染主仓库历史。

本地只属于你自己的临时文件，优先放进 `.git/info/exclude`，不要一律塞进仓库共享的 `.gitignore`。
