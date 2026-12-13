"""仅用合成天气、内存替身及临时测试库，检查投影前的来源标志及各个独立产品。"""
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

from flask import Flask
import pytest

from core import weather
from core.heat_inputs import LOCAL, heat_notice, heat_ready, trusted
from core.provider_flags import valid_source_flags
from core.weather_evidence import normalize_hours, om_daily, point_hash, qweather_air, qweather_daily
from services import heat_history, town_forecast, weather_service
from week_inputs import week


NOW = datetime(2026, 7, 10, 8, tzinfo=LOCAL)
POINT = '116.20,29.27'
BAD = [
    {'is_demo': True}, {'is_mock': True}, {'is_stale': True}, {'negative_cache': True},
    {'error': 'failed'}, {'success': False}, {'available': False}, {'available': 1},
    {'success': None}, {'negative_cache': 0}, {'error': None}, {'is_mock': 'false'},
    {'data_tier': 'demo'}, {'data_tier': 'mock'}, {'data_tier': 'stale'},
    {'data_tier': 'unavailable'}, {'data_tier': ' STALE '}, {'data_tier': []},
    {'data_source': 'other'}, {'source': 'other'},
]


@pytest.fixture
def site(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail('合成数据测试不得联网')

    monkeypatch.setattr(weather_service.requests, 'get', blocked)
    monkeypatch.setattr(weather_service, '_record_external_api_timing', lambda *_: None)
    monkeypatch.setattr(weather_service, 'reserve_qweather_request', lambda *_: True)
    monkeypatch.setattr(weather_service, 'utcnow', lambda: NOW)
    monkeypatch.setattr(weather_service, 'today_local', lambda: NOW.date())
    monkeypatch.setattr(weather, 'utcnow', lambda: NOW.astimezone(timezone.utc))
    monkeypatch.setattr(weather, 'today_local', lambda: NOW.date())
    monkeypatch.setattr(weather, '_get_redis_client', lambda: None)
    monkeypatch.setattr(town_forecast, 'utcnow', lambda: NOW)
    service = weather_service.WeatherService.__new__(weather_service.WeatherService)
    service.api_base_url = 'https://unit.invalid'
    service.canonical_location = POINT
    service.use_openmeteo_fallback = False
    service._qweather_is_configured = lambda: True
    service._qweather_headers = lambda: {}
    return service


def _current():
    return dict(
        data_source='QWeather', is_mock=False, weather_point_hash=point_hash(POINT),
        temperature=26, humidity=40, observed_at=NOW.isoformat(),
    )


def _hours(count=4):
    return [dict(
        data_source='QWeather', temperature=(26, 27, 38, 25)[i % 4],
        time=(NOW + timedelta(hours=i)).isoformat(), update_time=NOW.isoformat(),
    ) for i in range(count)]


def _om():
    return {
        'timezone': 'Asia/Shanghai', 'utc_offset_seconds': 28800, 'latitude': 29.27, 'longitude': 116.2,
        'current': {'time': '2026-07-10T08:00', 'temperature_2m': 0},
        'current_units': {'time': 'iso8601', 'temperature_2m': '°C'},
        'hourly': {'time': [r['time'][:16] for r in _hours()], 'temperature_2m': [26, 27, 38, 25]},
        'hourly_units': {'time': 'iso8601', 'temperature_2m': '°C'},
        'daily': {'time': ['2026-07-10'], 'temperature_2m_min': [0], 'temperature_2m_max': [42]},
        'daily_units': {'time': 'iso8601', 'temperature_2m_min': '°C', 'temperature_2m_max': '°C'},
    }


def test_optional_flags_and_non_product_fields_are_independent():
    assert valid_source_flags({}, 'QWeather')
    assert valid_source_flags(dict(
        source='QWeather', data_source='QWeather', success=True, available=True, negative_cache=False,
        is_mock=False, is_demo=False, is_stale=False, error=False, data_tier='model',
        air_quality_available=False, info={'available': False},
    ), 'QWeather')
    for item in (None, [], 0, '200'):
        assert not valid_source_flags(item)


@pytest.mark.parametrize('change', BAD)
def test_hour_flags_cannot_be_lost_during_projection(change, site):
    assert not valid_source_flags(change, 'QWeather')
    raw = dict(_current(), **change)
    assert not trusted(raw)
    assert not weather.is_live_observational_weather(SimpleNamespace(**raw))
    rows = _hours()
    hourly = dict(code='200', updateTime=NOW.isoformat(), hourly=rows)
    assert '38°C' in heat_notice(dict(_current(), hourly_series=rows), NOW)
    assert not normalize_hours(dict(hourly, **change), at=NOW)
    rows[2].update(change)
    assert normalize_hours(hourly, at=NOW) == normalize_hours(rows, at=NOW) == []
    assert heat_notice(dict(_current(), hourly_series=rows), NOW) is None
    assert site._hour_range(rows) == {}
    assert not site._cache_qweather_hourly_payload(POINT, hourly)['available']


@pytest.mark.parametrize('change', [
    {'data_tier': 'demo'}, {'data_tier': 'mock'}, {'data_tier': 'stale'}, {'success': False},
    {'available': False}, {'negative_cache': True}, {'source': 'Open-Meteo'},
])
def test_http_200_does_not_erase_failed_observation_flags(site, monkeypatch, change):
    raw = dict(code='200', now=dict(temp='39', humidity='65', obsTime=NOW.isoformat()))
    response = SimpleNamespace(status_code=200, json=lambda: raw)
    daily = dict(
        code='200', updateTime=NOW.isoformat(),
        daily=[dict(fxDate=NOW.date().isoformat(), tempMin='23', tempMax='40')],
    )

    def fetch(url, **kwargs):
        if url.endswith('/weather/now'):
            return response
        if url.endswith('/weather/7d'):
            return SimpleNamespace(status_code=200, json=lambda: daily)
        if '/airquality/' in url:
            return SimpleNamespace(status_code=503)
        pytest.fail('不应补取其它报文')

    monkeypatch.setattr(weather_service.requests, 'get', fetch)
    assert heat_ready(site.get_current_weather(), at=NOW)
    for payload in (dict(raw, **change), dict(raw, now=dict(raw['now'], **change))):
        response.json = lambda: payload
        result = site.get_current_weather()
        assert result['temperature'] is None and result['data_tier'] == 'unavailable'
        assert not heat_ready(result, at=NOW) and heat_notice(result, NOW) is None


def test_only_the_affected_openmeteo_product_is_removed(site, monkeypatch):
    payload = _om()
    monkeypatch.setattr(weather_service, '_om_query', lambda *_: (payload, NOW, NOW))
    assert normalize_hours(payload, at=NOW)[2]['temperature'] == 38
    assert om_daily(payload, NOW)['temperature_max'] == 42
    for key in ('hourly', 'hourly_units', 'daily', 'daily_units', 'current', 'current_units'):
        payload = _om()
        payload[key]['available'] = False
        current = site._get_openmeteo_weather()
        if key.startswith('current'):
            assert current is None
        elif key.startswith('hourly'):
            assert not current['hourly_series'] and current['temperature_max'] == 42
            assert current['temperature'] == 0
        else:
            assert om_daily(payload, NOW) == {}
            assert current['temperature'] == 0 and current['temperature_range_source'] == 'hourly'
            assert current['temperature_max'] == 38
    payload = dict(_om(), data_tier='stale')
    assert site._get_openmeteo_weather() is None
    assert not om_daily(payload, NOW) and not normalize_hours(payload, at=NOW)


def test_qweather_daily_and_air_values_have_independent_flags(site):
    day = dict(fxDate='2026-07-10', tempMin='0', tempMax='37')
    daily = dict(code='200', daily=[day], updateTime=NOW.isoformat())
    assert qweather_daily(daily, NOW)['temperature_min'] == 0
    day['available'] = False
    assert qweather_daily(daily, NOW) == {} and site._normalize_qweather_daily_entry(day) == {}
    pm = dict(code='pm2p5', concentration=dict(value=0, unit='μg/m³'))
    index = dict(code='cn-mee', aqi=0)
    payload = dict(validTime=NOW.isoformat(), indexes=[index], pollutants=[pm])
    for record in (payload, pm, pm['concentration'], index):
        assert qweather_air(payload, NOW)['pm25'] == 0
        record['data_tier'] = 'mock'
        assert qweather_air(payload, NOW) == {}
        record.pop('data_tier')


def test_hourly_cache_rebuilds_values_and_rejects_conflicting_snapshot(site, monkeypatch):
    payload = dict(code='200', updateTime=NOW.isoformat(), hourly=_hours(24))
    snapshot = site._cache_qweather_hourly_payload(POINT, payload)
    snapshot['hourly_temps'] = [48] * 24
    assert site._get_cached_hourly_24h(POINT)['hourly_temps'][2] == 38
    app = Flask(__name__)
    app.config.update(QWEATHER_CANONICAL_LOCATION=POINT)
    monkeypatch.setattr(weather, 'get_weather_fetcher',
                        lambda: SimpleNamespace(get_qweather_hourly_24h=lambda _: snapshot))
    with app.app_context():
        assert weather.with_care_hours(_current())['hourly_series'][2]['temperature'] == 38
        for change in ({'available': False}, {'data_tier': 'stale'}, {'data_source': 'Open-Meteo'}):
            snapshot = dict(site._cache_qweather_hourly_payload(POINT, payload), **change)
            site._hourly_24h_cache[POINT] = snapshot
            assert site._get_cached_hourly_24h(POINT) is None
            assert weather.with_care_hours(_current()) == _current()
        snapshot = site._cache_qweather_hourly_payload(POINT, payload)
        snapshot['hourly_series'][2]['success'] = False
        assert site._get_cached_hourly_24h(POINT) is None
        assert weather.with_care_hours(_current()) == _current()


@pytest.mark.parametrize('source,parse', [
    ('QWeather', weather._parse_qweather_only_cache_payload),
    ('Open-Meteo', weather._parse_openmeteo_only_cache_payload),
])
def test_daily_cache_and_legacy_forecast_validate_all_layers(site, source, parse):
    rows, meta = week(source, at=NOW, start=NOW.date())
    batch = dict(daily=rows, meta=meta, success=True)
    site.get_qweather_daily_forecast = lambda *_: batch if source == 'QWeather' else {}
    site.get_openmeteo_daily_forecast = lambda *_: batch if source == 'Open-Meteo' else {}
    site.use_openmeteo_fallback = True
    app = Flask(__name__)
    app.config.update(QWEATHER_CANONICAL_LOCATION=POINT)
    with app.app_context():
        for record in (batch, meta, rows[2]):
            assert parse(batch, 7) == (rows, meta)
            assert site.get_weather_forecast() == rows
            record['data_tier'] = 'demo'
            assert parse(batch, 7) == (None, None)
            assert site.get_weather_forecast() == []
            record.pop('data_tier')


def test_town_cache_checks_outer_flag_and_rechecks_cached_rows(site, monkeypatch):
    def fetch(city, *, reference_code, days):
        rows, meta = week('Open-Meteo', code=reference_code, at=NOW, start=NOW.date())
        return dict(daily=rows, meta=meta, success=True, available=reference_code == 'duchang')

    service = SimpleNamespace(get_openmeteo_daily_forecast=fetch)
    monkeypatch.setattr(town_forecast, 'get_weather_fetcher', lambda: service)
    cache = town_forecast._TownWeeks()
    with Flask(__name__).app_context():
        assert cache.read('zhouxi') == ([], {})
        assert 'zhouxi' not in cache.batches
        assert len(cache.read('duchang')[0]) == 7
        cache.batches['duchang'][0][2]['data_tier'] = 'stale'
        assert not cache.read('duchang')[1]['from_cache']
        assert cache.read('duchang')[1]['from_cache']


def test_history_stops_before_first_stale_forecast_day(site):
    payload = _om()
    daily = payload['daily']
    daily['time'] = [(NOW.date() + timedelta(days=i)).isoformat() for i in range(-32, 1)]
    daily['temperature_2m_min'] = [0] * 33
    daily['temperature_2m_max'] = [12] * 33
    history = heat_history._as_history({k: payload[k] for k in (
        'daily', 'daily_units', 'timezone', 'utc_offset_seconds', 'latitude', 'longitude',
    )} | {'elevation': 22}, NOW)
    rows, _ = week('Open-Meteo', at=NOW, start=NOW.date())
    rows[1].update(available=True, success=True)
    assert all(d['status'] == 'accl_only' for d in heat_history.rolling_heat(rows, history, NOW, POINT))
    rows[2]['data_tier'] = 'stale'
    statuses = [d['status'] for d in heat_history.rolling_heat(rows, history, NOW, POINT)]
    assert statuses == ['accl_only'] * 2 + ['unavailable'] * 5


def test_database_cache_flags_override_plausible_json(site, app, db_session, monkeypatch):
    app.config.update(DEMO_MODE=False, QWEATHER_CANONICAL_LOCATION=POINT)
    stamp = NOW.astimezone(timezone.utc)
    db_session.add(weather.WeatherCache(
        location='都昌县', is_mock=True, fetched_at=stamp, payload=json.dumps(_current()),
    ))
    for origin, key in [('QWeather', 'qweather'), ('Open-Meteo', 'openmeteo')]:
        rows, meta = week(origin, at=NOW, start=NOW.date())
        db_session.add(weather.ForecastCache(
            location=f'{key}-only:都昌县', days=7, is_mock=True, fetched_at=stamp,
            payload=json.dumps(dict(daily=rows, meta=meta)),
        ))
    db_session.commit()
    monkeypatch.setattr(weather, '_QWEATHER_FORECAST_NEGATIVE_CACHE', {})
    monkeypatch.setattr(weather, 'get_weather_fetcher', lambda: None)
    current, cached = weather.get_weather_with_cache('都昌')
    assert not cached and current['temperature'] is None
    for fetch in (weather.get_qweather_forecast_with_cache, weather.get_openmeteo_forecast_with_cache):
        rows, cached, meta = fetch('都昌')
        assert not cached and not rows and meta['source'] is None


def test_invalid_hours_removed_before_cache_write_but_observation_retained(site, app, db_session, monkeypatch):
    app.config.update(DEMO_MODE=False, QWEATHER_CANONICAL_LOCATION=POINT)
    rows = _hours()
    raw = dict(_current(), **site._hour_range(rows), hourly_series=rows, hourly_temps=[38] * 24)
    assert raw['temperature_max'] == 38
    rows[2]['available'] = False
    site.get_current_weather = lambda _: raw
    monkeypatch.setattr(weather, 'get_weather_fetcher', lambda: site)
    writes = []
    monkeypatch.setattr(weather, '_redis_set_json', lambda *args: writes.append(args[-1]))
    current, cached = weather.get_weather_with_cache('都昌')
    assert not cached and len(writes) == 1
    for item in (current, writes[0], json.loads(weather.WeatherCache.query.one().payload)):
        assert item['temperature'] == 26 and item['temperature_max'] is None
        assert not item['hourly_series'] and item['hourly_temps'] is None
        assert 'temperature_range_hours' not in item and not heat_notice(item, NOW)
    assert 'audience_location' not in writes[0]
    assert weather.get_weather_with_cache('都昌') == (current, True)


@pytest.mark.parametrize('source,fetch', [
    ('QWeather', weather.get_qweather_forecast_with_cache),
    ('Open-Meteo', weather.get_openmeteo_forecast_with_cache),
])
def test_failed_provider_envelope_never_becomes_cached_batch(site, app, db_session, monkeypatch, source, fetch):
    app.config.update(DEMO_MODE=False, QWEATHER_CANONICAL_LOCATION=POINT)
    rows, meta = week(source, at=NOW, start=NOW.date())
    batch = dict(daily=rows, meta=meta, success=True, available=False)
    site.get_qweather_daily_forecast = site.get_openmeteo_daily_forecast = lambda *a, **kw: batch
    monkeypatch.setattr(weather, '_QWEATHER_FORECAST_NEGATIVE_CACHE', {})
    monkeypatch.setattr(weather, 'get_weather_fetcher', lambda: site)
    rows, cached, meta = fetch('都昌')
    assert not cached and not rows and meta['source'] is None
    assert weather.ForecastCache.query.count() == 0
