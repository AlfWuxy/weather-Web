# -*- coding: utf-8 -*-
from core.db_models import User


def _set_csrf_token(client, token="test-token"):
    with client.session_transaction() as session:
        session["_csrf_token"] = token
    return token


def _login_as_guest(client):
    response = client.get("/guest", follow_redirects=True)
    assert response.status_code == 200


def test_service_connections_are_isolated(app):
    assert not app.config['WEATHER_CACHE_REDIS_URL']
    assert not app.config['SENTRY_DSN']


def test_db_roundtrip(db_session):
    user = User(username="smoke_user")
    user.set_password("smoke_password")
    db_session.add(user)
    db_session.commit()
    assert User.query.filter_by(username="smoke_user").one().id == user.id


def test_wsgi_entrypoint_exports_the_app_and_models():
    import subprocess
    import sys
    from pathlib import Path

    # 在已隔离环境的独立解释器中检查实际 WSGI 入口。
    subprocess.run([sys.executable, '-c', """
import app
from core.db_models import User
from core.extensions import db
assert app.app.test_client() is not None
assert app.db is db and app.User is User
assert all(hasattr(app, name) for name in app.__all__)
"""], cwd=Path(__file__).resolve().parents[1], check=True)


def test_public_pages(client, db_session):
    home = client.get("/")
    login = client.get("/login")
    assert home.status_code == 200
    assert login.status_code == 200
    assert client.get("/register").status_code == 200
    login_body = login.get_data(as_text=True)
    assert 'href="/risk"' in login_body
    assert "今天的天气风险" in login_body
    assert "看风险提醒，复制提醒的话" in login_body
    assert "沉淀试点数据" not in login_body
    assert "管理员账号" not in login_body

    robots = client.get("/robots.txt")
    assert robots.status_code == 200
    assert robots.mimetype == "text/plain"
    assert "User-agent: *" in robots.get_data(as_text=True)
    assert "Disallow: /admin" in robots.get_data(as_text=True)


def test_authenticated_pages(client, db_session):
    _login_as_guest(client)
    assert client.get("/dashboard").status_code == 200
    assert client.get("/health-assessment").status_code == 200
    assert client.get("/community-risk").status_code == 403
    ai_response = client.get("/ai-qa")
    assert ai_response.status_code == 200
    ai_body = ai_response.get_data(as_text=True)
    assert "查询天气信息和通用行动建议" in ai_body
    assert "全站悬浮助手" not in ai_body


def test_key_api_endpoints(client, db_session):
    _login_as_guest(client)
    csrf_token = _set_csrf_token(client)

    response = client.get("/api/weather/current")
    assert response.status_code == 200
    payload = response.get_json()
    assert "success" in payload

    response = client.get("/api/community/list")
    assert response.status_code == 200
    payload = response.get_json()
    assert "success" in payload
    assert "communities" in payload

    response = client.get("/api/chronic/rules-version")
    assert response.status_code == 200
    payload = response.get_json()
    assert "success" in payload
    assert "version" in payload

    response = client.get("/api/ml/status")
    assert response.status_code == 200
    payload = response.get_json()
    assert "success" in payload
    assert "status" in payload

    response = client.post(
        "/api/forecast/7day",
        json={"forecast_temps": [15, 16, 17, 18, 19, 20, 21]},
        headers={"X-CSRF-Token": csrf_token},
    )
    assert response.status_code == 200
    payload = response.get_json()
    assert "success" in payload
