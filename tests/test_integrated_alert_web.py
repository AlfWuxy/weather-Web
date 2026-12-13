"""网页、综合预警和预警生命周期的 HTTP 合成回归。无真实用户或外部服务。"""

from datetime import datetime, timedelta, timezone
import hashlib
from types import SimpleNamespace

import pytest


NOW = datetime(2026, 7, 12, 15, 59, 0, tzinfo=timezone.utc)
POINT = "116.20,29.27"
CREDITS = ["合成署名", "https://example.invalid/notice", "合成署名"]


def _time(minutes=0):
    return (NOW + timedelta(minutes=minutes)).isoformat()


def _row(key, kind="alert", previous=(), severity="Minor", start=-10, end=60, **values):
    return {
        "id": key, "messageType": {"code": kind, "supersedes": list(previous)},
        "eventType": {"name": "大风"}, "headline": "合成预警" + key,
        "senderName": "测试预警台", "description": "合成原文", "instruction": "合成指引",
        "issuedTime": _time(-15), "effectiveTime": _time(start), "onsetTime": _time(-30),
        "expireTime": _time(end), "color": {"code": "red"}, "severity": severity, **values,
    }


def _snapshot(*rows):
    from services.weather_alerts import current_snapshot, project_alerts

    value = {"metadata": {"zeroResult": not rows, "attributions": CREDITS}, "alerts": list(rows)}
    return current_snapshot(project_alerts(value), NOW, NOW, NOW + timedelta(minutes=20))


@pytest.fixture
def scene(app, client, db_session, monkeypatch):
    from core.db_models import User
    from services import api_service, warning_service
    from services.user import dashboard_service

    def blocked(*args, **kwargs):
        pytest.fail("合成网页测试不得调用远程服务")

    monkeypatch.setattr("requests.sessions.Session.request", blocked)
    app.config.update(FEATURE_ELDER_MODE=True, QWEATHER_CANONICAL_LOCATION=POINT)
    viewer = User(username="web-reference", role="user", community="都昌", password_hash="unused")
    db_session.add(viewer)
    db_session.commit()
    with client.session_transaction() as session:
        session["_csrf_token"] = "offline"
        session["_user_id"] = viewer.get_id()
        session["_fresh"] = True

    state = SimpleNamespace(at=NOW, viewer=viewer, calls=[], sent=[],
                            current={"data_source": "Demo", "is_mock": True},
                            official=_snapshot(_row("A")), forecast=[], meta={})

    def warning(point):
        state.calls.append(point)
        if isinstance(state.official, BaseException):
            raise state.official
        return state.official

    def current(city):
        state.sent.append(city)
        if isinstance(state.current, BaseException):
            raise state.current
        return state.current, False

    def post(city="都昌县", url="/api/v1/alert/comprehensive"):
        result = client.post(url, json={"city": city}, headers={"X-CSRF-Token": "offline"})
        assert result.cache_control.private and result.cache_control.no_store
        return result.status_code, result.get_json()

    monkeypatch.setattr(warning_service, "get_warning_snapshot", warning)
    for module in (api_service, dashboard_service):
        monkeypatch.setattr(module, "utcnow", lambda: state.at)
        monkeypatch.setattr(module, "get_weather_with_cache", current)
        monkeypatch.setattr(module, "get_qweather_forecast_with_cache",
                            lambda *a, **kw: (state.forecast, False, state.meta))
    monkeypatch.setattr(dashboard_service, "_build_dashboard_forecast_bundle", lambda *a, **kw: ([], {}, False))
    state.post = post
    return state


@pytest.mark.parametrize("url", ["/api/alert/comprehensive", "/api/v1/alert/comprehensive"])
@pytest.mark.parametrize("failure", [None, TimeoutError("synthetic-error"), {"is_mock": True}])
def test_no_estimate_cannot_silence_new_official_messages(scene, url, failure):
    scene.current = failure
    scene.official = _snapshot(
        _row("old", severity="Extreme"), _row("fresh", "update", ("old",), severity="Moderate"),
        _row("pending", start=1, severity="Extreme"), _row("x"), _row("end", "cancel", ("x",)),
    )
    status, payload = scene.post("徐家湾", url)
    assert status == 200 and payload["success"] and payload["partial"]
    assert scene.calls == [POINT]
    assert payload["official_snapshot"]["attributions"] == CREDITS
    assert payload["official_snapshot"]["location"] == "都昌县参考点"
    alert = payload["alert"]
    assert [x["id"] for x in alert["official_warnings"]] == ["fresh"]
    assert [x["id"] for x in alert["upcoming_warnings"]] == ["pending"]
    assert [x["id"] for x in alert["warning_changes"]] == ["end"]
    assert alert["cap_gate"]["cap_severity"] == "Moderate" and alert["level"] == "yellow"
    assert alert["rr"] is None and not alert["is_official"]


@pytest.mark.parametrize("severity", [None, "Unknown", "unrecognised"])
def test_red_never_substitutes_for_missing_cap(scene, severity):
    scene.official = _snapshot(_row("red", severity=severity))
    status, payload = scene.post()
    assert status == 200 and payload["alert"]["official_warnings"]
    assert payload["alert"]["level"] is None
    assert payload["alert"]["cap_gate"]["cap_severity"] == "Unknown"


def test_recheck_cross_midnight_lifecycle_without_reusing_expired_snapshot(scene):
    scene.official = _snapshot(_row("A", end=1, severity="Extreme"), _row("B", start=1, end=2))
    scene.at += timedelta(minutes=1)
    status, payload = scene.post()
    assert status == 200
    assert [x["id"] for x in payload["alert"]["official_warnings"]] == ["B"]
    assert not payload["alert"]["upcoming_warnings"]
    assert payload["alert"]["level"] == "blue"
    scene.at += timedelta(minutes=1)
    status, payload = scene.post()
    assert status == 200 and payload["official_snapshot"]["status"] == "ended"
    assert not payload["alert"]["official_warnings"] and payload["alert"]["level"] is None
    scene.at = NOW + timedelta(minutes=20)
    status, payload = scene.post()
    assert status == 503 and payload["official_snapshot"]["status"] == "unavailable"


@pytest.mark.parametrize("city", ["北京", "九江", "未核实地区", "101010100", "114.1,29.2"])
def test_no_reference_fallback_for_other_locations(scene, city):
    status, payload = scene.post(city)
    assert status == 503 and payload["error"] == "location_out_of_scope"
    assert payload["official_snapshot"]["scope"] == "out_of_scope"
    assert not scene.calls and not scene.sent


@pytest.mark.parametrize("service", [TimeoutError("provider-detail"), {}, {"status": "active", "warnings": []}])
def test_provider_failure_never_means_verified_empty(scene, service, caplog):
    scene.official = service
    status, payload = scene.post()
    assert status == 503 and not payload["success"]
    assert payload["official_snapshot"]["status"] == "unavailable"
    assert "provider-detail" not in str(payload) + caplog.text
    scene.official = _snapshot()
    status, payload = scene.post()
    assert status == 200 and payload["partial"] and payload["official_snapshot"]["status"] == "empty"


@pytest.mark.parametrize("url", ["/dashboard", "/elder-mode", "/dashboard?mode=elder"])
def test_dashboard_only_displays_latest_verified_official_messages(scene, url, client, db_session):
    from core.db_models import WeatherAlert

    for source, official, kind in [("QWeather", True, "旧投递"), ("FamilyHelp", False, "help_requested"),
                                   ("AppThreshold", False, "help_requested"), (None, False, "未核来源")]:
        db_session.add(WeatherAlert(source=source, is_official=official, alert_type=kind, alert_level="红色",
                                    starts_at=NOW, ends_at=NOW + timedelta(hours=2),
                                    alert_date=NOW, location="都昌", description="不应显示的历史记录"))
    db_session.commit()
    scene.official = _snapshot(_row("历史"), _row("变更", "update", ("历史",), description="<script>fake</script>"),
                               _row("即将", start=2), _row("终止", "cancel", ("旧版",)))
    response = client.get(url)
    assert response.status_code == 200 and response.cache_control.no_store
    page = response.get_data(as_text=True)
    for label in ("合成预警变更", "正在生效", "尚未生效", "撤销通知", "测试预警台",
                  "2026-07-12 23:44:00", "2026-07-12 23:49:00", "2026-07-12 23:29:00",
                  "2026-07-13 00:59:00", "https://example.invalid/notice", "合成指引",
                  "&lt;script&gt;fake&lt;/script&gt;", "official-alerts.js"):
        assert label in page
    assert page.count("合成署名") == 2
    for label in ("合成预警历史", "不应显示的历史记录", "<script>fake</script>", "可以按平常来", "今天风险较低"):
        assert label not in page
    scene.official = _snapshot(_row("撤销", "cancel", ("变更",)))
    page = client.get(url).get_data(as_text=True)
    assert "合成预警撤销" in page and "合成预警变更" not in page
    assert "不应显示的历史记录" not in page


@pytest.mark.parametrize("query", ["上海", "未知地区"])
def test_dashboard_checks_original_area_before_normalisation(scene, client, db_session, query):
    scene.viewer.community = query
    db_session.commit()
    page = client.get("/dashboard").get_data(as_text=True)
    assert "未能核对所在地的预警" in page
    assert not scene.calls and "合成预警A" not in page


@pytest.mark.parametrize("mock", ["malformed", "unverified", "failure"])
def test_estimator_failures_never_mask_verified_official_alert(scene, monkeypatch, mock):
    from core.time_utils import today_local, utcnow
    from services import api_service

    current = utcnow()
    scene.at = current
    stamp = (current - timedelta(minutes=1)).isoformat()
    scene.current = {
        "data_source": "QWeather", "is_mock": False, "temperature": 29,
        "temperature_max": 31, "temperature_min": 20, "humidity": 55, "pressure": 1000,
        "wind_speed": 2, "weather_condition": "多云", "aqi": 35, "pm25": 15,
        "location": "都昌县", "weather_point_hash": hashlib.sha256(POINT.encode()).hexdigest(),
        "wind_speed_unit": "m/s", "aqi_standard": "cn-mee", "temperature_range_source": "daily",
        "temperature_estimated": False, "temperature_range_date": today_local().isoformat(),
        "temperature_range_updated_at": stamp,
        "quality_version": 1, "observed_at": current.isoformat(), "air_observed_at": current.isoformat(),
        "air_quality_available": True,
    }
    batch = {"forecast_point_hash": hashlib.sha256(POINT.encode()).hexdigest(), "update_time_kind": "provider"}
    scene.meta = {"location_code": POINT, "update_time": stamp, "source": "QWeather", **batch}
    scene.forecast = [
        {**batch, "temperature_unit": "°C", "date": (today_local() + timedelta(days=i)).isoformat(), "update_time": stamp,
         "temperature_min": 20, "temperature_max": 31, "temperature_mean": 25, "condition": "多云",
         "humidity": 52, "wind_speed": 2, "is_mock": False, "data_source": "QWeather"}
        for i in range(7)
    ]
    from services.weather_alerts import current_snapshot, project_alerts
    row = _row("urgent", severity="Extreme", issuedTime=stamp, effectiveTime=stamp,
               expireTime=(current + timedelta(hours=1)).isoformat())
    raw = project_alerts({"metadata": {"zeroResult": False}, "alerts": [row]})
    scene.official = current_snapshot(raw, current, current, current + timedelta(minutes=20))
    marker = []

    def forecast(days, **kwargs):
        marker.append(len(days))
        if mock == "failure":
            raise RuntimeError("synthetic-error")
        return scene.forecast, {"high_risk_days": None if mock == "malformed" else 0,
                                "calibration_status": "unavailable" if mock == "unverified" else "verified"}

    monkeypatch.setattr("services.dlnm_risk_service.get_dlnm_service",
                        lambda: pytest.fail("综合预警不能重新套用旧的群体门诊曲线"))
    monkeypatch.setattr("services.forecast_service.get_forecast_service",
                        lambda: SimpleNamespace(generate_7day_forecast=forecast))
    status, payload = scene.post()
    assert status == 200 and payload["partial"] and marker == [7]
    assert payload["alert"]["level"] == "red" and payload["alert"]["rr"] is None
    assert payload["estimate_status"] == "estimate_unavailable"

@pytest.mark.parametrize("missing", [TimeoutError("offline"), None, {}, {"is_mock": True, "temperature": 37}])
def test_verified_forecast_alone_offers_preparation_without_inventing_risk(scene, missing):
    scene.current, scene.official = missing, TimeoutError("offline")
    from core.time_utils import today_local, utcnow
    point = hashlib.sha256(POINT.encode()).hexdigest()
    scene.at = utcnow()
    stamp = (scene.at - timedelta(minutes=1)).isoformat()
    info = {"update_time": stamp, "update_time_kind": "provider", "forecast_point_hash": point}
    scene.meta = {**info, "location_code": POINT, "source": "QWeather"}
    scene.forecast = [
        {**info, "temperature_min": 0, "temperature_max": 36, "temperature_unit": "°C",
         "date": (today_local() + timedelta(days=i)).isoformat(), "is_mock": False, "data_source": "QWeather"}
        for i in range(7)
    ]
    status_code, data = scene.post()
    assert status_code == 200 and data["partial"]
    assert data["official_snapshot"]["status"] == "unavailable"
    assert data["weather_actions"]["signals"] == ["heat", "cold"]
    assert data["weather_actions"]["daily_range"]["min"] == 0
    assert "后天" in data["weather_actions"]["preparation"]
    assert data["alert"]["level"] is None and data["alert"]["rr"] is None
