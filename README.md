# 宜老天气通

为都昌的老年人、家属和社区提供高温预警、照护行动与避暑资源信息。站内 `/status` 说明各项功能的验证状态。

## 本地运行

使用 Python 3.12 隔离环境。按 `.env.example` 设置本地数据库和所需服务。

```sh
python -m pip install -r requirements.txt
[ -e .env ] || cp .env.example .env
flask --app app init-db
python app.py
```

## 验证

```sh
python scripts/check_repo.py
python -m pytest -q
python -m pytest -q -m 'manual and not network'
node --test tests/miniprogram_contracts.test.js
```

CI 使用 Node.js 24。用 `flask --app app routes` 查看路由，配置项见 `.env.example`。可以在本地克隆中用 `git config core.hooksPath .githooks` 启用推送保护。

## 核验避暑资源

核验人员使用[电话和现场指南](docs/data/cooling_verification_protocol.md)。用 `python scripts/cooling_verify.py --help` 查看可录入的选项。台账在 `docs/data/cooling_verification_ledger.csv`。
