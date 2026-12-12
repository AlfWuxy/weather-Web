"""小程序预警只用离线替身、闭合选项和测试库。"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from types import SimpleNamespace

import pytest


NOW = datetime(2026, 6, 12, 15, 59, tzinfo=timezone.utc)
POINT = "116.20,29.27"
CREDITS = ["来源甲", "https://example.invalid/source", "存在发布延迟，请查原文。"]
PATH = "/mp/api/v1/alerts"


def _weather(**overrides):
    return {
        "data_source": "QWeather", "is_mock": False, "location": "都昌县",
        "weather_point_hash": hashlib.sha256(POINT.encode()).hexdigest(),
        "temperature_range_source": "daily", "temperature_estimated": False,
        "temperature_min": 0, "temperature_max": 14, "temperature_range_date": "2026-06-12",
        "temperature_range_updated_at": "2026-06-12T22:00+08:00", **overrides,
    }


def _alert(key, kind="alert", previous=(), start=0, end=60):
    return {
        "id": key, "eventType": {"name": "大风"}, "headline": "大风预警",
        "messageType": {"code": kind, "supersedes": list(previous)},
        "senderName": "测试发布机构", "description": "正文", "instruction": "发布机构建议",
        "issuedTime": NOW.isoformat(), "effectiveTime": (NOW + timedelta(minutes=start)).isoformat(),
        "onsetTime": (NOW - timedelta(minutes=5)).isoformat(), "expireTime": (NOW + timedelta(minutes=end)).isoformat(),
        "severity": "severe", "urgency": "expected", "certainty": "possible",
    }


def _snapshot(*alerts):
    from services.weather_alerts import current_snapshot, project_alerts

    data = {"metadata": {"zeroResult": not alerts, "attributions": CREDITS}, "alerts": list(alerts)}
    return current_snapshot(project_alerts(data), NOW, NOW, NOW + timedelta(minutes=20))


@pytest.fixture
def bound(app, db_session, monkeypatch):
    from blueprints import mp_api
    from core.db_models import Pair, User
    from core.usage import create_api_token

    def unexpected(*args, **kwargs):
        pytest.fail("不应发起这项地理编码、天气或网络请求")

    monkeypatch.setattr("requests.sessions.Session.request", unexpected)
    monkeypatch.setattr("services.location_resolver.resolve_location", unexpected)
    monkeypatch.setattr(mp_api, "get_weather_with_cache", unexpected)
    monkeypatch.setattr(mp_api, "get_warning_snapshot", unexpected)
    monkeypatch.setattr(mp_api, "utcnow", lambda: NOW)
    app.config.update(QWEATHER_CANONICAL_LOCATION=POINT, APP_TIMEZONE="America/Chicago",
                      WEATHER_CACHE_TTL_MINUTES=30)
    owner = User(username="mp-alert-fixture", password_hash="unused")
    other = User(username="mp-alert-other", password_hash="unused")
    db_session.add_all([owner, other])
    db_session.flush()
    pairs = []
    for index, person in enumerate((owner, owner, other)):
        pair = Pair(caregiver_id=person.id, location_query="私有地点字段", community_code="私有区域字段",
                    elder_code=f"qa-mp-alert-{index}", short_code=f"qa-mp-{index}",
                    status="inactive" if index == 1 else "active")
        db_session.add(pair)
        pairs.append(pair)
    db_session.commit()
    return [p.id for p in pairs], {"Authorization": f"Bearer {create_api_token(owner.id)}"}


def test_binding_and_id_checks_precede_weather(client, bound):
    ids, headers = bound
    assert client.get(f"{PATH}?pair_id={ids[0]}").status_code == 401
    for wrong in (ids[1], ids[2], 9223372036854775807):
        assert client.get(f"{PATH}?pair_id={wrong}", headers=headers).status_code == 404
    for query in ("", "pair_id=0", "pair_id=-1", "pair_id=1x", "pair_id=1.0", "pair_id=1&pair_id=1",
                  "pair_id=9223372036854775808", "pair_id=" + "1" * 100):
        assert client.get(f"{PATH}?{query}", headers=headers).status_code == 400


def test_latest_warning_snapshot_preserves_source_time_and_scope(client, bound, monkeypatch):
    ids, headers = bound
    calls = []
    result = _snapshot(_alert("a"), _alert("b", "update", ("a",)), _alert("c", start=5),
                       _alert("d"), _alert("e", "cancel", ("d",)))
    monkeypatch.setattr("blueprints.mp_api.get_warning_snapshot", lambda point: calls.append(point) or result)
    response = client.get(f"{PATH}?pair_id={ids[0]}&location=ignored", headers=headers)
    assert response.status_code == 200
    assert response.cache_control.no_store and response.cache_control.private
    body = response.get_json()
    assert body["served_at"] == NOW.isoformat()
    data = body["data"]
    assert data["status"] == "active"
    assert calls == [POINT]
    assert data["location"]["query"] == "都昌县参考点"
    assert "私有" not in str(body) and POINT not in str(body)
    assert [(r["id"], r["phase"]) for r in data["warnings"]] == [("b", "active"), ("c", "upcoming")]
    assert [(r["id"], r["phase"]) for r in data["changes"]] == [("e", "cancelled")]
    assert data["attributions"] == CREDITS
    assert all(data[key] == result[key] for key in result)
    assert data["weather"]["weather_available"] is False


def test_offline_v1_through_api_without_family_coordinates(app, client, bound, monkeypatch):
    from services import warning_service as warning
    ids, headers = bound
    app.config.update(QWEATHER_API_BASE="https://example.invalid/v7", QWEATHER_AUTH_MODE="api_key",
                      QWEATHER_KEY="fixture", QWEATHER_WARNING_CACHE_TTL_MINUTES=20)
    monkeypatch.setattr("blueprints.mp_api.get_warning_snapshot", warning.get_warning_snapshot)
    monkeypatch.setattr(warning, "get_qweather_redis_client", lambda: None)
    monkeypatch.setattr(warning, "reserve_qweather_request", lambda _: True)
    monkeypatch.setattr(warning, "_LOCAL_WARNING_CACHE", {})
    monkeypatch.setattr(warning, "_record_external_api_timing", lambda *_: None)
    monkeypatch.setattr(warning, "utcnow", lambda: NOW)
    requests = []

    def fixture(url, **kwargs):
        requests.append(url)
        if len(requests) == 1:
            raise TimeoutError("离线模拟超时")
        payload = {"metadata": {"zeroResult": False, "attributions": CREDITS},
                   "alerts": [_alert("a"), _alert("x", "cancel", ("a",))]}
        return SimpleNamespace(status_code=200, json=lambda: payload)

    monkeypatch.setattr(warning.requests, "get", fixture)
    url = f"{PATH}?pair_id={ids[0]}&latitude=0&longitude=0"
    failed = client.get(url, headers=headers).get_json()["data"]
    assert failed["status"] == "unavailable" and failed["checked_at"] is None
    for _ in range(2):
        actual = client.get(url, headers=headers).get_json()["data"]
        assert actual["status"] == "ended" and actual["warnings"] == []
        assert actual["changes"][0]["id"] == "x" and actual["attributions"] == CREDITS
    assert requests == ["https://example.invalid/weatheralert/v1/current/29.27/116.20"] * 2


@pytest.mark.parametrize("point", ["", "101240201", "116.2,NaN", "116.20,29.27?x", "29,116"])
def test_no_guessed_location(app, client, bound, monkeypatch, point):
    from services.warning_service import get_warning_snapshot
    ids, headers = bound
    app.config.update(QWEATHER_CANONICAL_LOCATION=point, DEFAULT_LOCATION="")
    monkeypatch.setattr("blueprints.mp_api.get_warning_snapshot", get_warning_snapshot)
    info = client.get(f"{PATH}?pair_id={ids[0]}", headers=headers).get_json()["data"]
    assert info["status"] == "unavailable" and not info["weather"]["weather_available"]
    assert client.get("/mp/api/v1/elders", headers=headers).get_json()["data"][0]["today"]["trigger"] is None


@pytest.mark.parametrize("kind", ["empty", "unavailable", "ended", "cancel"])
def test_no_active_message_does_not_mean_empty(client, bound, monkeypatch, kind):
    ids, headers = bound
    samples = {
        "empty": _snapshot(),
        "ended": _snapshot(_alert("x", start=-20, end=0)),
        "cancel": _snapshot(_alert("cancel", "cancel", ("x",))),
        "unavailable": dict(status="unavailable", warnings=[], changes=[], attributions=[],
                            checked_at=None, expires_at=None),
    }
    monkeypatch.setattr("blueprints.mp_api.get_warning_snapshot", lambda _point: samples[kind])
    data = client.get(f"{PATH}?pair_id={ids[0]}", headers=headers).get_json()["data"]
    assert data["status"] == ("ended" if kind == "cancel" else kind)
    assert len(data["changes"]) == int(kind == "cancel")
    assert data["warnings"] == []


def test_daily_range_zero_preserved_and_expires_at_midnight(client, db_session, bound, monkeypatch):
    from core.db_models import WeatherCache
    ids, headers = bound
    db_session.add(WeatherCache(location="都昌县", payload=json.dumps(_weather()), is_mock=False, fetched_at=NOW))
    db_session.commit()
    monkeypatch.setattr("blueprints.mp_api.get_warning_snapshot", lambda _point: _snapshot())
    result = client.get(f"{PATH}?pair_id={ids[0]}", headers=headers).get_json()["data"]["weather"]
    assert result["weather_available"] and result["temperature_min"] == 0 and result["trigger"] == "cold"
    assert result["updated_at"] == "2026-06-12T14:00:00+00:00"
    assert result["expires_at"] == "2026-06-12T16:00:00+00:00"
    monkeypatch.setattr("blueprints.mp_api.get_weather_with_cache", lambda point: (_weather(), True))
    response = client.get("/mp/api/v1/elders", headers=headers)
    assert response.get_json()["data"][0]["today"] == result
    assert response.cache_control.no_store and response.cache_control.private
    monkeypatch.setattr("blueprints.mp_api.utcnow", lambda: NOW + timedelta(minutes=1))
    next_day = client.get(f"{PATH}?pair_id={ids[0]}", headers=headers).get_json()["data"]
    assert not next_day["weather"]["weather_available"] and next_day["weather"]["trigger"] is None


@pytest.mark.parametrize("age, mocked", [(30, False), (-1, False), (1, True)])
def test_cache_age_and_flags_independent_of_active_warning(client, db_session, bound, monkeypatch, age, mocked):
    from core.db_models import WeatherCache
    ids, headers = bound
    db_session.add(WeatherCache(location="都昌县", payload=json.dumps(_weather()), is_mock=mocked,
                                fetched_at=NOW-timedelta(minutes=age)))
    db_session.commit()
    monkeypatch.setattr("blueprints.mp_api.get_warning_snapshot", lambda _point: _snapshot(_alert("a")))
    data = client.get(f"{PATH}?pair_id={ids[0]}", headers=headers).get_json()["data"]
    assert data["status"] == "active" and not data["weather"]["weather_available"]


@pytest.mark.parametrize("change", [
    {"data_source": "Open-Meteo"}, {"source": "Demo"}, {"is_mock": True}, {"is_demo": True},
    {"is_stale": True}, {"location": "其他地区"}, {"weather_point_hash": "f" * 64},
    {"temperature_range_source": "hourly"}, {"temperature_estimated": True}, {"temperature_estimated": None},
    {"temperature_range_date": "2026-06-11"}, {"temperature_range_date": "2026-06-13"},
    {"temperature_range_updated_at": "2026-06-12T15:59:01Z"},
    {"temperature_range_updated_at": "2026-06-12T03:59Z"},
    {"temperature_range_updated_at": "2026-06-12T15:00"},
    {"temperature_range_updated_at": None}, {"temperature_max": None}, {"temperature_min": None},
    {"temperature_min": True}, {"temperature_min": 20}, {"temperature_max": float("nan")},
    {"temperature_min": float("-inf")}, {"temperature_max": 10**400}, {"temperature_max": "38"},
])
def test_unverified_ranges_do_not_trigger(change):
    from blueprints.mp_api import _daily_summary
    result = _daily_summary(_weather(**change), POINT, NOW)
    assert result["trigger"] is result["temperature_min"] is result["temperature_max"] is None
    assert result["weather_available"] is False


def test_reference_heat_and_date_gate():
    from blueprints.mp_api import _daily_summary
    item = _weather(temperature_max=35, temperature_min=22)
    assert _daily_summary(item, POINT, NOW)["trigger"] == "heat"
    assert _daily_summary(item, None, NOW)["trigger"] is None
    assert not _daily_summary({}, POINT, NOW)["weather_available"]
    assert not _daily_summary(None, POINT, NOW)["weather_available"]


@pytest.mark.parametrize("low,high,expected", [
    (5, 35, ["heat", "cold"]), (6, 35, ["heat"]), (5, 34, ["cold"]), (6, 34, []),
])
def test_hot_and_cold_do_not_mask_each_other(low, high, expected):
    from blueprints.mp_api import _daily_summary
    item = _weather(temperature_max=high, temperature_min=low)
    actual = _daily_summary(item, POINT, NOW)
    assert actual["triggers"] == expected
    assert actual["trigger"] == (expected[0] if len(expected) == 1 else None)
    assert _daily_summary(item, None, NOW)["triggers"] == []


@pytest.mark.parametrize("hot_day_threshold", [32, 37])
def test_fixed_daily_line_does_not_follow_multiday_setting(app, hot_day_threshold):
    from blueprints.mp_api import _daily_summary
    app.config["HEAT_HOT_DAY_THRESHOLD"] = hot_day_threshold
    for high, expected in ((34.9, []), (35, ["heat"])):
        observed = _daily_summary(_weather(temperature_min=22, temperature_max=high), POINT, NOW)
        assert observed["triggers"] == expected


@pytest.mark.parametrize("code", ["", "heat", "cold", "heat_cold", "其他文本", ["heat", "cold"], None])
def test_template_copy_only_stores_approved_alert_code(client, bound, code):
    from core.db_models import UsageEvent
    ids, headers = bound
    payload = {
        "event_type": "template_copy", "pair_id": ids[0],
        "meta": {"alert_kind": code, "message": "模拟正文", "name": "模拟姓名", "trigger": "heat",
                 "triggers": ["heat", "cold"], "location": "模拟位置"},
    }
    result = client.post("/mp/api/v1/events", headers=headers, json=payload)
    assert result.status_code == 200
    event = UsageEvent.query.filter_by(pair_id=ids[0], source="miniprogram", event_type="template_copy").one()
    if code in ("", "heat", "cold", "heat_cold"):
        assert json.loads(event.meta_json) == {"alert_kind": code}
    else:
        assert event.meta_json is None
