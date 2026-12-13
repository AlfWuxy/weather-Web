"""天气、官方查询、行动计划和求助各自降级。全部使用临时数据和本地 HTTP 客户端。"""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from config import DEFAULT_LOCATION
from core.time_utils import today_local, utcnow
from core.weather_evidence import point_hash


SITE = point_hash(DEFAULT_LOCATION)


def _weather(**override):
    now = utcnow()
    return {
        "weather_point_hash": SITE, "location": "都昌县", "data_source": "QWeather",
        "temperature": 21, "is_mock": False, "observed_at": now.isoformat(),
        "temperature_max": 26, "temperature_min": 16, "temperature_range_source": "daily",
        "temperature_range_updated_at": (now - timedelta(minutes=2)).isoformat(),
        "temperature_range_date": today_local().isoformat(), "temperature_estimated": False,
        "humidity": 60, "wind_speed_unit": "km/h", "wind_speed": 7.2,
        "pressure": 1000, "weather_condition": "多云", **override,
    }


def _days(high=36, low=0):
    issue = (utcnow() - timedelta(minutes=2)).isoformat()
    batch = {"forecast_point_hash": SITE, "update_time": issue, "update_time_kind": "provider"}
    rows = [{**batch, "temperature_max": high, "temperature_min": low,
             "date": (today_local() + timedelta(days=idx)).isoformat(), "temperature_unit": "°C",
             "temperature_mean": (high + low) / 2, "humidity": 65, "wind_speed": 2, "condition": "晴",
             "data_source": "QWeather", "is_mock": False} for idx in range(7)]
    return rows, False, {**batch, "source": "QWeather", "location_code": DEFAULT_LOCATION}


@pytest.fixture
def local(app, db_session, client, monkeypatch):
    from core.db_models import Pair, User
    from services import warning_service
    from services.user import dashboard_service as dashboard

    app.config.update(FEATURE_ELDER_MODE=True, QWEATHER_CANONICAL_LOCATION=DEFAULT_LOCATION)
    user = User(username="offline-dashboard", password_hash="unused", role="user", community="都昌县")
    db_session.add(user)
    db_session.flush()
    pair = Pair(caregiver_id=user.id, community_code="都昌县", status="active",
                short_code="47299190", elder_code="synthetic-pair", is_test=True)
    db_session.add(pair)
    db_session.commit()
    with client.session_transaction() as session:
        session["_user_id"] = user.get_id()
        session["_fresh"] = True
        session["_csrf_token"] = "offline"
    state = SimpleNamespace(raw=_weather(), batch=([], False, {}), pair=pair, user=user)

    def blocked(*args, **kwargs):
        pytest.fail("不得访问网络、读取私人地址或使用真实通道")

    def current(_location):
        if isinstance(state.raw, Exception):
            raise state.raw
        return state.raw, False

    def partial(days, **kwargs):
        rows = [{
            "date": d["date"], "probability_high_visits": 99.0,
            "visits": {"status": "unavailable", "probability_method": "fallback_0.1"},
            "composite_exposure": {"status": "unavailable", "score": 0},
        } for d in days]
        return rows, {"calibration_status": "unavailable"}

    monkeypatch.setattr("requests.sessions.Session.request", blocked)
    monkeypatch.setattr("services.push.wxpusher.send", blocked)
    monkeypatch.setattr(warning_service, "get_warning_snapshot", lambda point: warning_service.unavailable_snapshot())
    monkeypatch.setattr(dashboard, "get_weather_with_cache", current)
    monkeypatch.setattr(dashboard, "get_qweather_forecast_with_cache", lambda *a, **k: state.batch)
    monkeypatch.setattr(dashboard, "get_openmeteo_forecast_with_cache", lambda *a, **k: ([], False, {}))
    monkeypatch.setattr(dashboard, "get_forecast_service", lambda: SimpleNamespace(generate_7day_forecast=partial))
    monkeypatch.setattr(dashboard, "get_consecutive_hot_days", lambda *a, **k: 0)
    return state


@pytest.mark.parametrize("raw", [TimeoutError("offline"), None, {}, "bad"])
def test_cold_and_high_forecast_survive_weather_outage_and_unavailable_visits(client, local, raw):
    local.raw, local.batch = raw, _days()
    for url in ("/dashboard", "/elder-mode"):
        response = client.get(url)
        assert response.status_code == 200
        page = response.get_data(as_text=True)
        assert "今日预报最高 36°C" in page and "今日预报最低 0°C" in page
        assert "低风险" not in page and "可以按平常来" not in page
        if url == "/dashboard":
            assert "门诊高负荷估计" not in page and "未生成健康风险" in page
            assert 'data-risk="low"' not in page and "is-risk-unknown" in page
            assert "36° / 0°" in page and "10%回退" not in page
        else:
            assert 'id="btnHelp"' in page and "正在通知家属" not in page


def test_no_rounding_across_thermal_trigger(client, local):
    local.raw, local.batch = {}, _days(34.99, 5.01)
    page = client.get("/dashboard").get_data(as_text=True)
    assert "达到站内高温参考线" not in page and "低温提示" not in page


@pytest.mark.parametrize("corrupt", ["date", "site", "source", "unit", "metadata", "late"])
def test_invalid_forecast_cannot_trigger_when_current_is_absent(client, local, corrupt):
    local.raw = None
    rows, _, meta = _days()
    if corrupt == "date":
        rows[1]["date"] = rows[0]["date"]
    elif corrupt == "site":
        rows[2]["forecast_point_hash"] = "unknown"
    elif corrupt == "source":
        rows[1]["data_source"] = "Open-Meteo"
    elif corrupt == "unit":
        rows[2]["temperature_unit"] = "°F"
    elif corrupt == "metadata":
        meta["location_code"] = "110.10,29.27"
    else:
        meta["fetched_at"] = (utcnow() - timedelta(minutes=1)).isoformat()
        meta["expires_at"] = utcnow().isoformat()
    local.batch = rows, True, meta
    page = client.get("/dashboard").get_data(as_text=True)
    assert "达到站内高温参考线" not in page and "低温提示" not in page and "36° / 0°" not in page


@pytest.mark.parametrize("issue", ["missing", "old", "other-site", "fail", "nan", "unknown"])
def test_independent_signal_without_score_and_no_stale_plan(client, db_session, local, monkeypatch, issue):
    from core.db_models import HealthRiskAssessment
    from services.user import dashboard_service as dashboard

    for ago in (0, 1):
        db_session.add(HealthRiskAssessment(
            user_id=local.user.id, assessment_date=utcnow() - timedelta(days=ago),
            recommendations='[{"advice":"旧评估给出的行动"}]', explain='{"explain":{"actions":["旧来源的行动"]}}',
        ))
    db_session.commit()
    data = _weather(temperature=36.5)
    if issue == "missing":
        data["temperature_min"] = None
    elif issue == "old":
        data["temperature_range_date"] = (today_local() - timedelta(days=1)).isoformat()
    elif issue == "other-site":
        data["weather_point_hash"] = "other"
    else:
        def calculate(*args, **kwargs):
            if issue == "fail":
                raise RuntimeError("synthetic")
            return {"status": "ok", "risk_level": "unknown" if issue == "unknown" else "low",
                    "risk_score": 1 if issue == "unknown" else float("nan")}

        monkeypatch.setattr(dashboard.HeatActionService, "calculate_heat_risk", calculate)
    local.raw = data
    for url in ("/dashboard", "/elder-mode"):
        response = client.get(url)
        page = response.get_data(as_text=True)
        assert response.status_code == 200 and "旧来源的行动" not in page and "旧评估给出的行动" not in page
        assert "当前行动分较低" not in page and "可以按平常来" not in page and "is-risk-low" not in page
        assert ("达到站内高温参考线" in page) == (issue != "other-site")
        assert 'data-target="nan"' not in page
        if url == "/elder-mode":
            assert 'id="btnHelp"' in page


def test_cold_weather_never_triggers_summer_only_checklist(client, local):
    local.raw = _weather(temperature=0, temperature_max=8, temperature_min=-3, wind_speed=39.6)
    for url in ("/dashboard", "/elder-mode"):
        page = client.get(url).get_data(as_text=True)
        assert "低温提示" in page and "大风提示" in page and "11.0 m/s" in page
        assert "核对往返时段的低温和风力" in page
        assert "先待在阴凉处" not in page and "避开最热的时段" not in page


def test_help_usable_during_complete_weather_outage(client, local, monkeypatch):
    from core.db_models import ActionEvent

    def fail(*args, **kwargs):
        raise TimeoutError("offline")

    local.raw = TimeoutError("offline")
    monkeypatch.setattr("services.user.dashboard_service.get_qweather_forecast_with_cache", fail)
    monkeypatch.setattr("services.user.dashboard_service.get_openmeteo_forecast_with_cache", fail)
    monkeypatch.setattr("services.user._helpers._refresh_community_daily", fail)
    monkeypatch.setattr("services.public_service._notify_help_requested", fail)
    page = client.get("/elder-mode").get_data(as_text=True)
    assert 'id="btnHelp"' in page
    result = client.post("/elder-mode/help", json={}, headers={"X-CSRF-Token": "offline"})
    assert result.status_code == 200 and result.get_json()["state"]["help_requested"]
    assert ActionEvent.query.filter_by(stage="help_requested").count() == 1
    assert ActionEvent.query.filter_by(stage="help_acknowledged").count() == 0


@pytest.mark.parametrize("contradiction", [
    {"location": "北京"}, {"temperature_unit": "°F"},
    {"data_source": "Open-Meteo", "grid_longitude": 119, "grid_latitude": 29.27},
    {"data_source": "Open-Meteo"},
])
def test_current_alias_conflict_cannot_trigger_local_action(client, local, contradiction):
    local.raw = _weather(temperature=36.5, **contradiction)
    page = client.get("/dashboard").get_data(as_text=True)
    assert "达到站内高温参考线" not in page


def test_hourly_notice_cannot_outlive_hourly_issue():
    from datetime import datetime, timezone
    from services.user import dashboard_service as dashboard

    now = datetime(2026, 7, 12, 5, 15, tzinfo=timezone.utc)
    issue = now - timedelta(minutes=118)
    rows = [
        {"time": (now.replace(minute=0) + timedelta(hours=h)).isoformat(), "temperature": 36,
         "data_source": "QWeather", "update_time": issue.isoformat()} for h in range(1, 5)
    ]
    raw = {"hourly_series": rows, "is_mock": False, "data_source": "QWeather"}
    notice = dashboard._dashboard_notices(raw, {}, now)
    assert "小时预报" in notice[0]["text"]
    assert datetime.fromisoformat(dashboard._dashboard_expiry(raw, {}, now)) == issue + timedelta(hours=2)


def test_elder_mode_tabs_cannot_move_a_help_request_between_two_pairs(client, local, db_session, monkeypatch):
    import re
    from core.db_models import Pair, ActionEvent
    other = Pair(caregiver_id=local.user.id, community_code='都昌县', status='active',
                 short_code='47388331', elder_code='synthetic-extra', is_test=True)
    db_session.add(other)
    db_session.commit()
    monkeypatch.setattr('services.public_service._notify_help_requested', lambda _: None)
    headers = {'X-CSRF-Token': 'offline', 'Accept': 'application/json'}

    def press(ref=None, path='help', **extra):
        return client.post('/elder-mode/' + path, json=({'care_ref': ref, **extra} if ref else extra),
                           headers=headers)

    initial = client.get('/elder-mode').text
    options = re.findall(r'<option value="([a-f0-9]{32})"', initial)
    assert len(options) == 2 and 'elder-help-form' not in initial
    assert press().status_code == 400
    a = client.get('/elder-mode?care=' + options[0]).text
    assert 'elder-help-form' in a and local.pair.short_code not in a
    b = client.get('/elder-mode?care=' + options[1]).text
    assert 'data-care-ref="' + options[1] + '"' in b and other.short_code not in b
    assert press(options[0]).status_code == 400
    assert press(options[0], 'state').status_code == 400
    assert press().status_code == 400
    assert press(options[1], 'confirm', actions_done=['任意文字']).status_code == 400
    assert press(options[1], 'select', action_id='非选项').status_code == 400
    assert press(options[1]).get_json()['state']['help_requested'] is True
    assert ActionEvent.query.filter_by(stage='help_requested').one().pair_id == other.id
    other.status = 'inactive'
    db_session.commit()
    assert press(options[1]).status_code == 400
    assert press().status_code == 400
    assert ActionEvent.query.filter_by(stage='help_requested').count() == 1


def test_elder_mode_unbound_direct_call_and_lookup_only(client, local, db_session):
    local.pair.status = 'inactive'
    db_session.commit()
    page = client.get('/elder-mode').text
    assert 'class="elder-help-form"' not in page
    assert '用短码进入行动页' in page and 'tel:120' in page
    assert client.post('/elder-mode/help', json={}, headers={'X-CSRF-Token': 'offline'}).status_code == 400
