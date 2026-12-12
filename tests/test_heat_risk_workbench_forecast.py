# -*- coding: utf-8 -*-
"""预报失效、备用源、跨日缓存及村点落格回归。"""

import json
from datetime import datetime, timedelta, timezone
from itertools import product

import pytest

from services import heat_risk_workbench_forecast as forecast_service
from services.heat_risk_workbench_service import (
    ACTION_CARDS, _geometry_covers, classify_daily_hazard, locate_cell,
    rank_villages, village_points,
)


def _forecast(source="QWeather", start=None):
    from core.time_utils import today_local

    start = start or today_local()
    return [{"forecast_date": (start + timedelta(days=i)).isoformat(),
             "temperature_max": 36, "temperature_min": 24,
             **({"humidity": 60, "temperature_mean": 30} if source == "QWeather" else {}),
             "data_source": source, "is_mock": False}
            for i in range(7)]


def _primary_good(start=None, now=None, location="都昌县"):
    from core.time_utils import utcnow

    fetched = now or utcnow()
    meta = {
        "source": "QWeather", "location": location, "location_code": "116.20,29.27",
        "cache_fetched_at_utc": fetched.isoformat(),
        "cache_valid_until_utc": (fetched + timedelta(minutes=15)).isoformat(),
        "update_time": (fetched - timedelta(minutes=40)).isoformat(),
    }
    rows = _forecast(start=start)
    for row in rows:
        row["update_time"] = meta["update_time"]
    return rows, True, meta


def _om(daily):
    return {"daily": daily, "latitude": 29.27, "longitude": 116.2,
            "timezone": "Asia/Shanghai", "utc_offset_seconds": 28800,
            "daily_units": {"time": "iso8601", "temperature_2m_max": "°C", "temperature_2m_min": "°C"}}


@pytest.fixture
def production_forecasts(app, monkeypatch):
    from core import weather

    app.config["DEMO_MODE"] = False
    app.config["QWEATHER_CANONICAL_LOCATION"] = "116.20,29.27"
    monkeypatch.setattr(weather, "get_qweather_forecast_with_cache", lambda *a, **kw: ([], False, {}))
    monkeypatch.setattr(forecast_service, "_fetch_openmeteo", lambda location: [])
    return app


def test_all_real_sources_fail_reports_unknown(production_forecasts, authenticated_client):
    payload = authenticated_client.get("/heat-exposure-gis/daily.json").get_json()
    assert payload["forecast_status"] == "unavailable"
    assert payload["forecast_source"] == "预报暂不可用"
    assert payload["forecast_notice"] == "风险暂不可判定；地图仅供静态参考"
    assert payload["days"] == payload["priority"] == []
    assert payload["forecast_receipt"] is None
    assert len([v for v in payload["villages"] if v["id"].startswith("legacy-village:")]) == 16
    assert "cooling_resources" in payload


def test_daily_does_not_read_community_population(production_forecasts, authenticated_client, monkeypatch):
    from core import db_models

    class Unverified:
        @property
        def query(self):
            pytest.fail("村名和档案统计无法核验村人口")

    monkeypatch.setattr(db_models, "Community", Unverified())
    payload = authenticated_client.get("/heat-exposure-gis/daily.json").get_json()
    assert payload["villages"]
    assert all(v["population"] is None and v["elderly_ratio"] is None for v in payload["villages"])


def test_real_fallback_is_labeled_and_cached(production_forecasts, authenticated_client, monkeypatch):
    calls = []

    def fetch(location):
        calls.append(location)
        return _forecast("Open-Meteo")

    monkeypatch.setattr(forecast_service, "_fetch_openmeteo", fetch)
    for _ in range(2):
        payload = authenticated_client.get("/heat-exposure-gis/daily.json").get_json()
        assert payload["forecast_status"] == "fallback"
        assert payload["forecast_source"] == "Open-Meteo（备用预报）"
        assert len(payload["days"]) == 7
        assert payload["days"][0]["level"] is None
        assert payload["days"][0]["minimum_level"] == 2
        assert payload["days"][0]["maximum_level"] == 3
        assert payload["days"][2]["level"] == 3
        assert payload["forecast_receipt"]["provider"] == "Open-Meteo"
        assert payload["forecast_receipt"]["issued_at_utc"] is None
    assert len(calls) == 1


def test_primary_valid_prevents_fallback(production_forecasts, authenticated_client, monkeypatch):
    from core import weather

    monkeypatch.setattr(weather, "get_qweather_forecast_with_cache", lambda *a, **kw: _primary_good())
    monkeypatch.setattr(forecast_service, "_fetch_openmeteo", lambda location: pytest.fail("有效主源不应调用备用源"))
    payload = authenticated_client.get("/heat-exposure-gis/daily.json").get_json()
    assert payload["forecast_status"] == "ok"
    assert payload["forecast_source"] == "和风天气 7 天预报"
    assert payload["forecast_receipt"]["provider"] == "QWeather"


@pytest.mark.parametrize("meta", [{"stale": True}, {"expires_at": "2020-01-01T00:00:00Z"}])
def test_expired_primary_uses_fallback(production_forecasts, authenticated_client, monkeypatch, meta):
    from core import weather

    rows, _, valid = _primary_good()
    monkeypatch.setattr(weather, "get_qweather_forecast_with_cache", lambda *a, **kw: (rows, True, {**valid, **meta}))
    monkeypatch.setattr(forecast_service, "_fetch_openmeteo", lambda location: _forecast("Open-Meteo"))
    assert authenticated_client.get("/heat-exposure-gis/daily.json").get_json()["forecast_status"] == "fallback"


@pytest.mark.parametrize("field,value", [
    ("temperature_max", None), ("temperature_min", None), ("temperature_max", float("nan")),
    ("temperature_min", float("inf")), ("temperature_max", 20), ("temperature_max", True),
    ("forecast_date", "2020-01-01"), ("is_mock", True), ("is_demo", True),
    ("data_source", "Mock"), ("data_source", None), ("temperature_min", -66), ("temperature_max", 66),
    ("stale", True), ("date", None), ("source", "Mock"), ("is_mock", None),
    ("temperature_max", "4_0"), ("temperature_max", 10**400),
])
def test_invalid_primary_and_fallback_are_rejected(app, field, value):
    with app.app_context():
        for source in ("QWeather", "Open-Meteo"):
            entries = _forecast(source)
            entries[3][field] = value
            assert forecast_service.validated_forecast(entries, source) == []


def test_date_conflicts_and_gaps_are_rejected(app):
    with app.app_context():
        entries = _forecast()
        entries[0]["date"] = entries[1]["forecast_date"]
        assert forecast_service.validated_forecast(entries, "QWeather") == []
        assert forecast_service.validated_forecast(_forecast()[:6], "QWeather") == []


def test_fresh_cache_from_yesterday_is_rejected(production_forecasts, db_session, monkeypatch):
    from core.db_models import ForecastCache
    from core.time_utils import today_local, utcnow

    db_session.add(ForecastCache(location="heat-workbench-openmeteo:都昌县", days=7,
                                fetched_at=utcnow(), is_mock=False,
                                payload=json.dumps(_forecast("Open-Meteo", today_local() - timedelta(days=1)))))
    db_session.commit()
    monkeypatch.setattr(forecast_service, "_fetch_openmeteo", lambda location: _forecast("Open-Meteo"))
    actual = forecast_service.get_openmeteo_forecast_with_cache("都昌县")
    assert actual[0]["forecast_date"] == today_local().isoformat()


@pytest.mark.parametrize("failure", ["exception", "empty", "invalid"])
def test_failed_fallback_cooldown_and_recovery_without_redis(production_forecasts, db_session, monkeypatch, failure):
    from core import weather
    from core.time_utils import utcnow

    instant = utcnow()
    monkeypatch.setattr(forecast_service, "utcnow", lambda: instant)
    monkeypatch.setattr(weather, "_get_redis_client", lambda: None)
    calls = []

    def fetch(location):
        calls.append(location)
        if failure == "exception":
            raise TimeoutError("模拟备用源超时")
        if failure == "empty":
            return []
        entries = _forecast("Open-Meteo")
        entries[0]["temperature_max"] = None
        return entries

    monkeypatch.setattr(forecast_service, "_fetch_openmeteo", fetch)
    for _ in range(2):
        entries, status, _, _ = forecast_service.get_workbench_forecast("都昌县")
        assert entries == [] and status == "unavailable"
    assert len(calls) == 1

    instant += timedelta(seconds=61)
    monkeypatch.setattr(forecast_service, "_fetch_openmeteo", lambda location: _forecast("Open-Meteo"))
    entries, status, _, _ = forecast_service.get_workbench_forecast("都昌县")
    assert len(entries) == 7 and status == "fallback"


def test_failure_cooldown_redis_and_midnight(production_forecasts, db_session, monkeypatch):
    from core import weather
    from core.db_models import ForecastCache
    from core.time_utils import today_local

    calls, stored = [], {}

    class Redis:
        def get(self, key):
            return stored.get(key)

        def setex(self, key, ttl, payload):
            assert ttl == 60
            stored[key] = payload

    monkeypatch.setattr(weather, "_get_redis_client", lambda: Redis())
    monkeypatch.setattr(forecast_service, "_fetch_openmeteo", lambda location: calls.append(location) or [])
    assert forecast_service.get_openmeteo_forecast_with_cache("都昌县") == []
    db_session.query(ForecastCache).delete()
    db_session.commit()
    assert forecast_service.get_openmeteo_forecast_with_cache("都昌县") == []
    assert len(calls) == 1

    # Redis TTL 尚未到期，但日期已变，失败标记也不得阻止新一天重试。
    for key in stored:
        payload = json.loads(stored[key])
        payload["unavailable_on"] = (today_local() - timedelta(days=1)).isoformat()
        stored[key] = json.dumps(payload)
    assert forecast_service.get_openmeteo_forecast_with_cache("都昌县") == []
    assert len(calls) == 2


def test_primary_cache_from_yesterday_rejected(production_forecasts, authenticated_client, monkeypatch):
    from core import weather
    from core.time_utils import today_local

    monkeypatch.setattr(weather, "get_qweather_forecast_with_cache",
                        lambda *a, **kw: _primary_good(start=today_local() - timedelta(days=1)))
    payload = authenticated_client.get("/heat-exposure-gis/daily.json").get_json()
    assert payload["forecast_status"] == "unavailable"


def test_openmeteo_parser_does_not_replace_missing_temperature(app, monkeypatch):
    daily = {"time": [entry["forecast_date"] for entry in _forecast()],
             "temperature_2m_max": [36] * 7, "temperature_2m_min": [24] * 7}
    daily["temperature_2m_max"][0] = None

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return _om(daily)

    with app.app_context():
        monkeypatch.setattr(forecast_service.requests, "get", lambda *a, **kw: Response())
        parsed = forecast_service._fetch_openmeteo("都昌县")
        assert parsed[0]["temperature_max"] is None
        assert forecast_service.validated_forecast(parsed, "Open-Meteo") == []


def test_unverified_table_cannot_extend_heatwave(production_forecasts, authenticated_client, db_session, monkeypatch):
    from core import weather
    from core.db_models import WeatherData
    from core.time_utils import today_local

    production_forecasts.config["HEAT_WORKBENCH_LOCATION"] = " 都昌 "
    for offset in (1, 2):
        db_session.add(WeatherData(location="都昌县", date=today_local() - timedelta(days=offset), temperature_max=36))
    db_session.commit()
    monkeypatch.setattr(weather, "get_qweather_forecast_with_cache", lambda *a, **kw: _primary_good())
    payload = authenticated_client.get("/heat-exposure-gis/daily.json").get_json()
    assert payload["days"][0]["hot_day_run"] is None
    assert [d["level"] for d in payload["days"][:3]] == [None, None, 3]
    for row in payload["priority"][:2]:
        assert row["villages"] == row["village_ids"] == []
    assert payload["priority"][2]["villages"]


@pytest.mark.parametrize("high,low", [(None, 29), (36, None), (float("nan"), 24), (36, float("inf")), (20, 25)])
def test_missing_temperature_never_means_low_risk(high, low):
    day = classify_daily_hazard([{"temperature_max": high, "temperature_min": low}], 26.5)[0]
    assert day["level"] is None and day["label"] == "风险暂不可判定"
    assert rank_villages([{"name": "村", "static_level": 4}], day) == []


def test_four_villages_use_actual_grid_and_village_township(app):
    villages = {row["name"]: row for row in village_points(app.config["COMMUNITY_COORDS_GCJ"])}
    expected = {
        "牛家垄周村": ("h28v06-r0079-c0156", 26), "新屋汪家": ("h28v06-r0078-c0154", 23.4),
        "段家颈村": ("h28v06-r0079-c0155", 43), "上下付村": ("h28v06-r0080-c0156", 44),
    }
    for name, (cell_id, score) in expected.items():
        assert villages[name]["cell_id"] == cell_id
        assert villages[name]["static_score"] == score
    assert villages["牛家垄周村"]["township"] == "北山乡"
    assert locate_cell(0, 0) is None


def test_geometry_boundary_and_holes_are_deterministic():
    geometry = {"type": "Polygon", "coordinates": [
        [[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]],
        [[0.5, 0.5], [1.5, 0.5], [1.5, 1.5], [0.5, 1.5], [0.5, 0.5]],
    ]}
    assert _geometry_covers(0, 1, geometry)
    assert not _geometry_covers(1, 1, geometry)
    assert not _geometry_covers(3, 1, geometry)


def test_hydration_and_emergency_advice_covers_restrictions():
    advice = json.dumps(ACTION_CARDS, ensure_ascii=False)
    assert "1.5–2 升" not in advice
    for level in (0, 1, 2):
        assert "限水" in json.dumps(ACTION_CARDS[level], ensure_ascii=False)
    assert "有汗也可能发生" in advice
    assert "停止出汗" not in advice


def test_all_two_day_histories_match_completions():
    # 以穷举验证区间递推。比较不同的连续、断档、阈值附近和封顶情况。
    for prev in product((True, False, None), repeat=2):
        possibilities = [x for x in product((True, False), repeat=2)
                         if all(y is None or y is z for y, z in zip(prev, x))]
        for future in product((32.9, 33, 34.9, 35, 37, 40), repeat=3):
            for low in (26.4, 26.5):
                days = classify_daily_hazard([{"temperature_max": t, "temperature_min": low}
                                              for t in future], 26.5, prev)
                for i, day in enumerate(days):
                    base = sum(t <= future[i] for t in [33, 35, 37, 40])
                    expected = set()
                    for past in possibilities:
                        flags = (*past, *(v >= 35 for v in future[:i + 1]))
                        bump = base > 0 and (low >= 26.5 or all(flags[-3:]))
                        expected.add(min(4, base + bump))
                    assert (day["minimum_level"], day["maximum_level"]) == (min(expected), max(expected))
                    assert day["level"] == (min(expected) if len(expected) == 1 else None)
                    assert day["history_uncertain"] == (len(expected) != 1)


def test_missing_day_does_not_break_a_possible_run():
    days = classify_daily_hazard([{"temperature_max": t, "temperature_min": 24}
                                  for t in [35, None, 35, 35, 35, 34.9, 35]], 26.5, 0)
    assert [d["level"] for d in days] == [2, None, None, None, 3, 1, 2]
    assert "34.9" in days[5]["reasons"][0]
    assert classify_daily_hazard([{"temperature_max": 37, "temperature_min": 24}], 26.5, False)[0]["level"] is None


def test_checked_primary_propagates_receipt_and_cache_expiry(app, db_session, monkeypatch):
    from core import weather
    now = datetime(2026, 7, 12, 4, tzinfo=timezone.utc)
    app.config.update(DEMO_MODE=False, QWEATHER_CANONICAL_LOCATION="116.20,29.27")
    monkeypatch.setattr(weather, "today_local", lambda: now.date())
    monkeypatch.setattr(forecast_service, "today_local", lambda: now.date())
    monkeypatch.setattr(forecast_service, "_fetch_openmeteo", lambda _: pytest.fail("无须调用备用源"))
    calls = []

    class Checked:
        def get_qweather_daily_forecast(self, location, days):
            calls.append((location, days))
            rows, _, meta = _primary_good(start=now.date(), now=now, location=location)
            del meta["cache_fetched_at_utc"], meta["cache_valid_until_utc"]
            return {"daily": rows, "meta": meta, "success": True}

    monkeypatch.setattr(weather, "_get_redis_client", lambda: None)
    monkeypatch.setattr(weather, "get_weather_fetcher", lambda: Checked())
    monkeypatch.setattr(weather, "utcnow", lambda: now)
    # 此处要经过真实的仅和风缓存读写。
    first, cached, meta = weather.get_qweather_forecast_with_cache("都昌县", days=7)
    assert first and not cached
    assert meta["cache_fetched_at_utc"] == now.isoformat()
    now += timedelta(seconds=12)
    second, cached, readback = weather.get_qweather_forecast_with_cache("都昌县", days=7)
    assert cached and meta == readback and first == second and calls == [("都昌县", 7)]
    monkeypatch.setattr(forecast_service, "utcnow", lambda: now)
    rows, status, source, _ = forecast_service.get_workbench_forecast("都昌县")
    receipt = forecast_service.receipt_for_response(rows, status, source, now)
    assert receipt and receipt["fetched_at_utc"] == meta["cache_fetched_at_utc"]
    deadline = datetime.fromisoformat(receipt["valid_until_utc"])
    assert forecast_service.receipt_for_response(rows, status, source, deadline) is None


def test_source_must_match_start_place_and_time(app):
    now = datetime(2026, 7, 12, 4, 0, tzinfo=timezone.utc)
    with app.app_context():
        day = now.date()
        point = (116.2, 29.27)
        rows, _, meta = _primary_good(start=day, now=now)

        def primary(batch, info):
            return forecast_service._primary(batch, info, "都昌县", point, now)

        assert len(primary(rows, meta)) == 7
        for key, bad in [
            ("location", "都昌"), ("location_code", "116.36,29.34"), ("location_code", "10101"),
            ("source", "Open-Meteo"), ("data_source", "Other"), ("is_demo", True),
            ("cache_fetched_at_utc", (now + timedelta(seconds=1)).isoformat()),
            ("cache_valid_until_utc", now.isoformat()),
        ]:
            assert primary(rows, {**meta, key: bad}) == []
        for bad in [None, "2026-07-12T11:00", (now - timedelta(hours=12)).isoformat(),
                    (now + timedelta(seconds=1)).isoformat()]:
            try:
                result = primary([{**r, "update_time": bad} for r in rows], {**meta, "update_time": bad})
            except ValueError:
                result = []
            assert result == []
        for key, bad in [("location", "其他"), ("location_code", "0,0"), ("update_time", now.isoformat()),
                         ("expires_at", now.isoformat()), ("source", "Open-Meteo")]:
            assert primary([*rows[:-1], {**rows[-1], key: bad}], meta) == []


def test_publication_drops_mixed_and_midnight_batches(app):
    now = datetime(2026, 7, 12, 15, 59, tzinfo=timezone.utc)
    with app.app_context():
        rows = _forecast("Open-Meteo", now.date())
        stamps = forecast_service._stamp_group(rows, "Open-Meteo", now, now + timedelta(days=1), now)

        def check(group, instant=now):
            return forecast_service.receipt_for_response(group, "fallback", "Open-Meteo（备用预报）", instant)

        rollover = now + timedelta(minutes=1)
        assert check(stamps)["valid_until_utc"] == rollover.isoformat()
        assert check(stamps, rollover) is None
        assert check(stamps, now - timedelta(seconds=1)) is None
        assert check([*stamps[:-1], rows[-1]]) is None
        assert check([{**r, "receipt": {**r["receipt"], "extra": "unknown"}} for r in stamps]) is None
        assert check([{**r, "receipt": {**r["receipt"], "provider": "Demo"}} for r in stamps]) is None
        assert not forecast_service.receipt_for_response(stamps, "ok", "和风天气 7 天预报", now)


def test_backup_rechecks_when_redis_outlives_batch(app):
    now = datetime(2026, 7, 12, 8, tzinfo=timezone.utc)
    with app.app_context():
        app.config["FORECAST_CACHE_TTL_MINUTES"] = 10
        target = (116.2, 29.27)
        payload = {"daily": _forecast("Open-Meteo", now.date()), "request_point": list(target),
                   "source": "Open-Meteo", "fetched_at_utc": now.isoformat(),
                   "valid_until_utc": (now + timedelta(hours=7)).isoformat()}

        def cached(**bad):
            return forecast_service._backup_cache({**payload, **bad}, target, now)

        assert len(cached()) == 7
        assert not cached(source="QWeather")
        assert not cached(request_point=[116.21, 29.27])
        for field in ["receipt", "expires_at", "location_code", "error", "extra"]:
            rows = [r.copy() for r in payload["daily"]]
            rows[5][field] = "conflict"
            assert not cached(daily=rows)
        assert not cached(fetched_at_utc=(now + timedelta(seconds=1)).isoformat())
        assert not cached(valid_until_utc=now.isoformat())
        assert not forecast_service._backup_cache(payload["daily"], target, now)
        assert not forecast_service._backup_cache(payload, target, now, now - timedelta(days=1))
        assert not forecast_service._backup_cache(payload, target, now + timedelta(minutes=10))
        assert len(forecast_service._backup_cache(payload, target, now + timedelta(seconds=599))) == 7


def test_openmeteo_validates_coordinates_units_and_time(app, monkeypatch):
    daily = {"time": [r["forecast_date"] for r in _forecast()],
             "temperature_2m_max": [36] * 7, "temperature_2m_min": [24] * 7}
    payload = _om(daily)

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return payload

    def respond(url, params, timeout):
        assert url == "https://api.open-meteo.com/v1/forecast"
        assert params["latitude"] == 29.27 and params["longitude"] == 116.2
        assert params["timezone"] == "Asia/Shanghai" and params["temperature_unit"] == "celsius"
        return Response()

    with app.app_context():
        app.config["QWEATHER_CANONICAL_LOCATION"] = "116.20,29.27"
        monkeypatch.setattr(forecast_service.requests, "get", respond)
        assert len(forecast_service._fetch_openmeteo("都昌县")) == 7
        for bad in [
            {"longitude": 115.5}, {"latitude": True}, {"timezone": "GMT"},
            {"utc_offset_seconds": 0}, {"error": True}, {"stale": True}, {"daily_units": None},
            {"daily_units": {**_om(daily)["daily_units"], "temperature_2m_min": "°F"}},
            {"daily": {**daily, "temperature_2m_max": "1234567"}},
            {"daily": {**daily, "temperature_2m_min": [24] * 8}},
            {"daily": {**daily, "source": "Demo"}}, {"daily": {**daily, "is_mock": True}},
            {"daily": {**daily, "expires_at": "2020-01-01T00:00:00Z"}},
            {"daily_units": {**_om(daily)["daily_units"], "stale": True}},
            {"cache_valid_until_utc": "2020-01-01T00:00:00Z"},
        ]:
            payload = {**_om(daily), **bad}
            assert forecast_service._fetch_openmeteo("都昌县") == []


def test_invalid_request_location_never_triggers_external_lookup(production_forecasts, monkeypatch):
    from core import weather

    def unexpected(*args, **kwargs):
        pytest.fail("县外或不明地点不能向外部服务请求")

    monkeypatch.setattr(weather, "get_qweather_forecast_with_cache", unexpected)
    monkeypatch.setattr(forecast_service, "_fetch_openmeteo", unexpected)
    with production_forecasts.app_context():
        for key, bad in [("QWEATHER_CANONICAL_LOCATION", "110.00,28.52"),
                         ("QWEATHER_CANONICAL_LOCATION", "00000"),
                         ("APP_TIMEZONE", "UTC"), ("HEAT_WORKBENCH_LOCATION", "无效地点")]:
            prev = production_forecasts.config.get(key)
            production_forecasts.config[key] = bad
            assert forecast_service.get_workbench_forecast("都昌县")[1] == "unavailable"
            production_forecasts.config[key] = prev


def test_boolean_is_not_temperature():
    from services.weather_service import WeatherService

    result = WeatherService()._normalize_qweather_daily_entry({"tempMax": True, "tempMin": False, "humidity": True})
    assert result["temperature_max"] is result["temperature_min"] is result["humidity"] is None


@pytest.mark.parametrize("field,value", [
    ("is_stale", True), ("temperature_unit", "F"), ("temperature_unit", None),
    ("unit", "i"), ("temperature_estimated", True), ("temperature_estimated", "False"),
    ("temperature_max", 19), ("temperature_min", -2), ("temperature_mean", 50),
    ("tempMax", "4_0"), ("tempMax", "4e1"), ("tempMin", False), ("humidity", -2), ("humidity", 101),
    ("is_mock", True), ("is_demo", True), ("stale", True), ("data_source", "Demo"), ("source", "Other"),
    ("cache_fetched_at_utc", "2026-06-01T00:00:00Z"), ("stale", None),
    ("location_code", "0,0"), ("update_time", "2026-06-01T12:00Z"), ("date", "2026-07-01"),
])
def test_raw_provider_cannot_sanitize_invalid_fields(app, monkeypatch, field, value):
    from services import weather_service as provider

    with app.app_context():
        service = provider.WeatherService()
        raw = {"code": "200", "updateTime": "2026-07-01T12:00+08:00",
               "daily": [{"fxDate": f"2026-07-{i + 1:02d}", "tempMax": "36", "tempMin": "24", "humidity": "53"}
                         for i in range(7)]}

        class Response:
            status_code = 200

            def json(self):
                return raw

        monkeypatch.setattr(service, "_qweather_is_configured", lambda: True)
        monkeypatch.setattr(service, "_qweather_headers", lambda: {})
        monkeypatch.setattr(provider.requests, "get", lambda *a, **kw: Response())
        monkeypatch.setattr(provider, "reserve_qweather_request", lambda *a: True)
        monkeypatch.setattr(provider, "_record_external_api_timing", lambda *a: None)
        assert service.get_qweather_daily_forecast("都昌县")["success"]
        prev = raw["daily"][3].copy()
        raw["daily"][3][field] = value
        assert service.get_qweather_daily_forecast("都昌县")["daily"] == []
        if field not in ("tempMin", "tempMax", "humidity"):
            raw["daily"][3] = prev
            raw[field] = value
            assert service.get_qweather_daily_forecast("都昌县")["daily"] == []


def test_cached_temperature_alias_must_agree_with_normalized_fields():
    from utils.daily_weather_fields import valid_qweather_numbers

    data = dict(temperature_min=0, temperature_mean=18, temperature_max=36, humidity=50)
    assert valid_qweather_numbers(dict(data, tempMin="0", tempMax="36.0"))
    for other in (dict(tempMin=False), dict(tempMin=None), dict(tempMax=19), dict(tempMin=-5)):
        assert not valid_qweather_numbers(dict(data, **other))


def test_missing_or_conflicting_cache_cannot_block_primary_refresh(app, db_session, monkeypatch):
    from core import weather
    from core.db_models import ForecastCache

    now = datetime(2026, 7, 12, 4, tzinfo=timezone.utc)
    app.config.update(DEMO_MODE=False, QWEATHER_CANONICAL_LOCATION="116.20,29.27", FORECAST_CACHE_TTL_MINUTES=30)
    monkeypatch.setattr(weather, "today_local", lambda: now.date())
    monkeypatch.setattr(weather, "utcnow", lambda: now)
    monkeypatch.setattr(forecast_service, "utcnow", lambda: now)
    monkeypatch.setattr(forecast_service, "_fetch_openmeteo", lambda _: pytest.fail("应该重新请求主源"))
    rows, _, meta = _primary_good(start=now.date(), now=now)
    db_session.add(ForecastCache(location="qweather-only:都昌县", days=7, is_mock=False,
                                fetched_at=now - timedelta(minutes=19),
                                payload=json.dumps({"daily": rows, "meta": meta})))
    db_session.commit()
    read, refresh = [], []

    class Redis:
        def get(self, key):
            read.append(key)
            return json.dumps({"daily": rows, "meta": {"source": "QWeather"}})

        def setex(self, key, ttl, payload):
            pass

    class Fetcher:
        def get_qweather_daily_forecast(self, loc, days):
            refresh.append((loc, days))
            info = {k: v for k, v in meta.items() if not k.startswith("cache_")}
            return {"success": True, "daily": rows, "meta": info}

    monkeypatch.setattr(weather, "_get_redis_client", lambda: Redis())
    monkeypatch.setattr(weather, "get_weather_fetcher", lambda: Fetcher())
    for _ in range(2):
        checked, status, _, _ = forecast_service.get_workbench_forecast("都昌县")
        assert status == "ok" and checked[0]["receipt"]["fetched_at_utc"] == now.isoformat()
    assert len(read) == 2 and refresh == [("都昌县", 7)]


def test_explicit_failure_not_written_to_cache(app, db_session, monkeypatch):
    from core import weather
    from core.db_models import ForecastCache

    app.config["DEMO_MODE"] = False
    rows, _, meta = _primary_good()

    class Failed:
        def get_qweather_daily_forecast(self, location, days):
            return {"success": False, "daily": rows, "meta": meta}

    monkeypatch.setattr(weather, "_get_redis_client", lambda: None)
    monkeypatch.setattr(weather, "get_weather_fetcher", lambda: Failed())
    data, cached, info = weather.get_qweather_forecast_with_cache("都昌县")
    assert not data and not cached and info["error"]
    assert not db_session.query(ForecastCache).filter_by(location="qweather-only:都昌县").first()


def test_timestamp_requires_an_unambiguous_offset_and_a_valid_clock():
    parse = forecast_service._stamp
    assert parse("2026-07-12T12:00+08:00") == parse("2026-07-12T04:00:00Z")
    assert parse("2026-07-12T12:00:00.003+08:00").microsecond == 3000
    for value in ("2026-07-12T04:00", "2026-07-12T04:00-00:00", "2026-07-12T04:00+00:99",
                  "2026-07-12T04:00+15:00", "2026-07-12X04:00Z", "2026-07-12T25:30Z"):
        with pytest.raises(ValueError):
            parse(value)


def test_primary_cache_rejects_conflicting_outer_and_inner_receipts(app):
    from core.weather import _parse_qweather_only_cache_payload

    now = datetime(2026, 7, 12, 4, tzinfo=timezone.utc)
    rows, _, meta = _primary_good(start=now.date(), now=now)
    saved = {"daily": rows, "meta": meta}
    with app.app_context():
        def check(payload):
            return _parse_qweather_only_cache_payload(payload, 7, expected_start_date=now.date(), strict=True)

        assert check(saved) == (rows, meta)
        for conflict in ({"is_mock": True}, {"success": False}, {"stale": True}, {"source": "Demo"},
                         {"expires_at": "2020-01-01T00:00Z"}, {"forecast": rows}, {"meta": "odd"},
                         {"meta": {**meta, "stale": True}}, {"daily": rows + rows[:1]}):
            assert check({**saved, **conflict}) == (None, None)
        assert not forecast_service._primary(rows, {**meta, "valid_until_utc": "2020-01-01T00:00Z"},
                                             "都昌县", (116.2, 29.27), now)
        rows[1]["cache_valid_until_utc"] = "2020-01-01T00:00Z"
        assert not forecast_service._primary(rows, meta, "都昌县", (116.2, 29.27), now)


@pytest.mark.parametrize("offset", [None, -13, 1])
def test_unverified_primary_never_writes_shared_cache(app, db_session, monkeypatch, offset):
    from core import weather
    from core.db_models import ForecastCache

    now = datetime(2026, 7, 12, 4, tzinfo=timezone.utc)
    app.config.update(DEMO_MODE=False, QWEATHER_CANONICAL_LOCATION="116.20,29.27")
    monkeypatch.setattr(weather, "today_local", lambda: now.date())
    monkeypatch.setattr(weather, "utcnow", lambda: now)
    monkeypatch.setattr(forecast_service, "utcnow", lambda: now)
    monkeypatch.setattr(forecast_service, "get_openmeteo_forecast_with_cache", lambda loc: [])
    writes = []

    class Fetcher:
        def get_qweather_daily_forecast(self, loc, days):
            rows, _, meta = _primary_good(start=now.date(), now=now, location=loc)
            del meta["cache_fetched_at_utc"], meta["cache_valid_until_utc"]
            issued = (now + timedelta(hours=offset)).isoformat() if offset is not None else None
            for item in [*rows, meta]:
                item["update_time"] = issued
            return {"daily": rows, "meta": meta, "success": True}

    monkeypatch.setattr(weather, "_get_redis_client", lambda: None)
    monkeypatch.setattr(weather, "_redis_set_json", lambda *args: writes.append(True))
    monkeypatch.setattr(weather, "get_weather_fetcher", lambda: Fetcher())
    rows, status, _, _ = forecast_service.get_workbench_forecast("都昌县")
    assert not rows and status == "unavailable"
    assert not writes
    assert not db_session.query(ForecastCache).filter_by(location="qweather-only:都昌县").first()
