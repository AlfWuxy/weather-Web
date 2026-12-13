"""求助无需天气、地图或外部渠道。所有响应和家庭均为合成夹具。"""

from datetime import timedelta
from types import SimpleNamespace

import pytest


@pytest.fixture
def household(app, db_session, client, monkeypatch):
    from core.db_models import Pair, User
    from core.security import hash_short_code
    from core.time_utils import utcnow

    def blocked(*args, **kwargs):
        pytest.fail("求助链路不应联网或依赖天气查询")

    monkeypatch.setattr("requests.sessions.Session.request", blocked)
    monkeypatch.setattr("services.public_service._build_action_context", blocked)
    monkeypatch.setattr("services.public_service.get_weather_with_cache", blocked)
    monkeypatch.setattr("services.public_service.active_cooling_resources_query", blocked)
    app.config["FEATURE_NOTIFICATIONS"] = True
    user = User(username="synthetic-account", role="user", password_hash="unused",
                push_enabled=True, wxpusher_uid="synthetic-recipient")
    db_session.add(user)
    db_session.flush()
    code = "10591723"
    pair = Pair(caregiver_id=user.id, community_code="都昌", location_query="禁止出站的模拟地址",
                elder_code="synthetic-id", short_code=code, short_code_hash=hash_short_code(code),
                short_code_expires_at=utcnow() + timedelta(days=1), is_test=False, status="active")
    db_session.add(pair)
    db_session.commit()
    with client.session_transaction() as session:
        session["_csrf_token"] = "test-csrf"
        session["pair_session_id"] = pair.id
        session["pair_session_code"] = code
    return SimpleNamespace(pair=pair, user=user, data={"csrf_token": "test-csrf", "short_code": code})


@pytest.mark.parametrize("json", [True, False])
@pytest.mark.parametrize("mode", ["offline", "unknown", "refused", "confirmed", "audit_fail"])
def test_help_bypasses_weather_and_survives_outage(
        household, client, db_session, monkeypatch, caplog, json, mode):
    from core.db_models import ActionEvent, AlertDelivery, DailyStatus, Notification, WeatherAlert

    sent = []
    secret = "synthetic-error-not-for-storage"

    def send(uid, **kwargs):
        assert ActionEvent.query.filter_by(pair_id=household.pair.id, stage="help_requested").count() == 1
        assert household.pair.location_query not in repr(kwargs)
        sent.append(uid)
        if mode == "offline":
            raise RuntimeError(secret)
        target = "other" if mode == "unknown" else uid
        code = 1111 if mode == "refused" else 1000
        return {"ok": True, "raw": {"code": 1000, "data": [{"uid": target, "code": code}]}}

    def fail(*_args):
        raise ValueError(secret)

    monkeypatch.setattr("services.push.wxpusher.send", send)
    if mode == "audit_fail":
        monkeypatch.setattr("services.push.dispatch._generate_delivery_token", fail)
        monkeypatch.setattr("services.public_service._refresh_community_daily", fail)
    response = client.post("/action/help", data=household.data,
                           headers={"Accept": "application/json" if json else "text/html"})
    assert response.status_code == 200
    if json:
        assert response.get_json()["state"]["help_requested"] is True
        assert "已记录求助" in response.get_json()["message"]
    else:
        assert "已记录求助" in response.get_data(as_text=True)
    assert sent == ["synthetic-recipient"]
    assert Notification.query.filter_by(category="help_requested").count() == 1
    assert DailyStatus.query.one().help_flag is True
    assert secret not in caplog.text
    if mode == "audit_fail":
        assert not WeatherAlert.query.count() and not AlertDelivery.query.count()
        return
    alert = WeatherAlert.query.one()
    assert alert.location == "家庭求助" and not alert.is_official
    delivery = AlertDelivery.query.one()
    assert delivery.status == ("sent" if mode == "confirmed" else "failed")
    assert delivery.error == (None if mode == "confirmed" else "delivery_failed")


@pytest.mark.parametrize("field", ["is_test", "elder_code", "location_query", "community_code", "username"])
def test_qa_help_stays_in_app(household, client, db_session, monkeypatch, field):
    from core.db_models import AlertDelivery, DailyStatus

    target = household.user if field == "username" else household.pair
    setattr(target, field, True if field == "is_test" else "qa_check")
    db_session.commit()
    monkeypatch.setattr("services.push.wxpusher.send", lambda *a, **kw: pytest.fail("演练不外发"))
    response = client.post("/action/help", data=household.data, headers={"Accept": "application/json"})
    assert response.status_code == 200
    assert not AlertDelivery.query.count()
    assert DailyStatus.query.one().help_flag is True
