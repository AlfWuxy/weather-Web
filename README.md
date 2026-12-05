# 宜老天气通

为都昌的老年人、家属和社区提供高温预警、照护行动与避暑资源信息。站内 `/status` 说明各项功能的验证状态。

## 本地运行

在 Python 3.12 隔离环境中安装依赖并建立本地配置。

```sh
python -m pip install -r requirements.txt
[ -e .env ] || cp .env.example .env
```

编辑本克隆的 `.env`。为 `SECRET_KEY` 和 `PAIR_TOKEN_PEPPER` 各生成一个随机值（`python -c 'import secrets; print(secrets.token_hex(32))'`），并设置 `DEBUG=true`、`RATE_LIMIT_STORAGE_URI=memory://`。

```sh
FLASK_SKIP_DOTENV=1 python -m flask --app app init-db
FLASK_SKIP_DOTENV=1 python -m flask --app app run --host 127.0.0.1
```

## 验证

```sh
python scripts/check_repo.py
python -m pytest -q
python -m pytest -q -m 'manual and not network'
node --test tests/miniprogram_contracts.test.js
```

CI 使用 Node.js 24。用 `FLASK_SKIP_DOTENV=1 python -m flask --app app routes` 查看路由，配置项见 `.env.example`。可以在本地克隆中用 `git config core.hooksPath .githooks` 启用提交和推送检查。

## 核验避暑资源

核验人员使用[电话和现场指南](docs/data/cooling_verification_protocol.md)。用 `python scripts/cooling_verify.py --help` 查看可录入的选项。台账在 `docs/data/cooling_verification_ledger.csv`。
