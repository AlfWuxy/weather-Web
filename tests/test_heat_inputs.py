"""以定时的合成天气检查跨日、单位、丢失、过期和独立的气温提示。"""

from datetime import datetime, timedelta, timezone
from itertools import product
from types import SimpleNamespace

import pytest

from core.heat_inputs import (
    HeatWindow, LOCAL, air_available, heat_notice, heat_ready, heat_window, observed_temperature,
    record_heat_day,
)
from core.time_utils import utcnow


NOW = datetime(2026, 7, 12, 15, 0, tzinfo=timezone.utc)
SITE = 'a' * 64


def current(at=NOW, **changes):
    return dict({
        'observed_at': at.isoformat(), 'wind_speed_unit': 'm/s',
        'temperature_range_source': 'daily', 'temperature_estimated': False,
        'temperature_range_date': at.astimezone(LOCAL).date().isoformat(),
        'temperature_range_updated_at': (at - timedelta(hours=2)).isoformat(),
        'weather_point_hash': SITE, 'location': '都昌', 'data_source': 'QWeather',
        'temperature': 23., 'temperature_max': 35., 'temperature_min': 22., 'humidity': 50.,
    }, **changes)


def test_separate_observation_and_issue_clocks():
    assert heat_ready(current(), at=NOW)
    assert heat_ready(current(observed_at=(NOW - timedelta(hours=2)).isoformat()), at=NOW)
    assert heat_ready(current(temperature_range_updated_at=(NOW - timedelta(hours=12)).isoformat()), at=NOW)
    for key in ['observed_at', 'temperature_range_updated_at']:
        limit = 2 if key == 'observed_at' else 12
        for bad in [None, NOW.date().isoformat(), '2026-07-12T15:00+00:78',
                    '2026-07-12T15:00-00:00', '2026-07-12T15:00', '2026-07-12T15:00:60Z',
                    (NOW - timedelta(hours=limit, seconds=1)).isoformat(),
                    (NOW + timedelta(seconds=1)).isoformat()]:
            assert not heat_ready(current(**{key: bad}), at=NOW)
    for field in ('temperature', 'temperature_max', 'temperature_min', 'humidity'):
        for bad in (True, False, 'nan', '1e1', float('inf'), ' 10', '1_2', 10 ** 500):
            assert not heat_ready(current(**{field: bad}), at=NOW)
    for changes in [
        {'humidity': 101}, {'source': 'Mock'}, {'temperature_min': 40}, {'is_demo': True},
        {'is_stale': True}, {'temperature_estimated': True}, {'temperature_range_source': 'hourly'},
        {'temperature_range_date': '2026-07-11'},
    ]:
        assert not heat_ready(current(**changes), at=NOW)
    assert not heat_ready(current(), NOW.date() - timedelta(days=1), NOW)
    assert not heat_ready(current(), at=NOW + timedelta(hours=1))


def test_hot_observation_is_independent_of_missing_extremes_and_missing_humidity():
    partial = current(temperature=39, temperature_max=None, temperature_min=None, humidity=None)
    assert not heat_ready(partial, at=NOW)
    assert '39°C' in heat_notice(partial, NOW)
    assert observed_temperature(partial, NOW) == 39
    assert heat_notice(partial, NOW + timedelta(hours=3)) is None
    assert heat_notice(dict(partial, is_mock=True), NOW) is None
    assert '今日预报最高' in heat_notice(current(observed_at='bad'), NOW)
    hours = [
        [(NOW + timedelta(hours=i)).isoformat(), v] for i, v in enumerate([22, 23, 36, 24])
    ]
    overnight = current(temperature_range_source='hourly', temperature_range_hours=hours)
    assert '07月13日 01:00' in heat_notice(overnight, NOW)
    assert not heat_ready(overnight, at=NOW)
    for invalid in [None, [], hours[:3], hours[::-1], [hours[0]] * 4, [None] * 4]:
        assert heat_notice(dict(overnight, temperature_range_hours=invalid), NOW) is None
    assert heat_notice(overnight, NOW + timedelta(hours=3)) is None


def test_air_requires_an_independent_clock_and_specific_index():
    data = current(air_quality_available=True, aqi=0, aqi_standard='cn-mee', air_observed_at=NOW.isoformat())
    assert air_available(data, NOW)
    for changes in [
        {'air_observed_at': None}, {'aqi_standard': 'cn-mee-1h'}, {'aqi_standard': 'us-epa'},
        {'air_quality_available': False}, {'aqi': False}, {'aqi': 501}, {'aqi_estimated': True},
        {'air_observed_at': (NOW - timedelta(hours=2, seconds=1)).isoformat()},
    ]:
        assert not air_available({**data, **changes}, NOW)


def test_four_previous_days_cover_every_consistent_history():
    for prior in product((None, 0, 1), repeat=4):
        history = []
        for i, hot in enumerate(prior):
            day = NOW - timedelta(days=i + 1)
            if hot is not None:
                entry = current(day, temperature_max=35 if hot else 34)
                history.extend(record_heat_day(entry, [], day))
        outcomes = []
        for fill in product((0, 1), repeat=prior.count(None)):
            unknown = iter(fill)
            filled = [(next(unknown) if v is None else v) for v in prior]
            outcomes.append(1 + (filled + [0]).index(0))
        assert heat_window(35, history, SITE, NOW) == HeatWindow(min(outcomes), max(outcomes))
        assert heat_window(34, history, SITE, NOW) == HeatWindow(0, 0)


def test_receipts_are_scoped_deduplicated_and_keep_the_highest_observation():
    history = []
    for delta in reversed(range(11)):
        at = NOW - timedelta(days=delta)
        history = record_heat_day(current(at), history, at)
    assert len(history) == 5
    assert heat_window(35, history, SITE, NOW) == HeatWindow(5, 5)
    for corrupt in (history + history, history[1:] + [history[1]], [None],
                    [dict(history[0], observed_temp='30')], [dict(history[0], source='Mock')]):
        assert heat_window(35, corrupt, SITE, NOW) == HeatWindow(1, 5)
    assert heat_window(35, history, 'b' * 64, NOW) == HeatWindow(1, 5)
    early = NOW - timedelta(hours=10)
    rows = record_heat_day(current(early, temperature=39), [], early)
    rows = record_heat_day(current(temperature_max=28), rows, NOW)
    assert len(rows) == 1
    assert rows[0]['observed_temp'] == 39 and rows[0]['forecast_high'] == 28
    assert heat_window(28, rows, SITE, NOW) == HeatWindow(1, 5)
    assert not record_heat_day(current(temperature_min=None), [], NOW)


def _fake_weather(monkeypatch, rows, now=None, hours=None):
    from services import weather_service as mod

    service = mod.WeatherService()
    service.qweather_key = 'unit-only'
    service.api_base_url = 'https://qweather.invalid/v7'
    payloads = {
        'now': {'code': '200', 'now': dict({'temp': 32, 'humidity': 66, 'obsTime': NOW.isoformat()}, **(now or {}))},
        '7d': {'code': '200', 'daily': rows, 'updateTime': NOW.isoformat()},
        '24h': {'code': '200', 'hourly': hours, 'updateTime': NOW.isoformat()},
    }

    def fetch(url, **_kwargs):
        raw = payloads[url.rsplit('/', 1)[1]]
        return SimpleNamespace(status_code=200, json=lambda: raw)

    monkeypatch.setattr(mod, 'today_local', lambda: NOW.date())
    monkeypatch.setattr(mod, 'reserve_qweather_request', lambda *_: True)
    monkeypatch.setattr(mod, '_record_external_api_timing', lambda *_: None)
    monkeypatch.setattr(service, '_get_qweather_air_quality', lambda *_: {})
    monkeypatch.setattr(mod.requests, 'get', fetch)
    return service, service.get_current_weather('都昌')


def test_qweather_dates_and_cross_day_windows(monkeypatch):
    daily = {'fxDate': '2026-07-12', 'tempMin': '23', 'tempMax': '34'}
    tomorrow = dict(daily, fxDate='2026-07-13', tempMax='39')
    _, payload = _fake_weather(monkeypatch, [tomorrow, daily])
    assert heat_ready(payload, at=NOW) and payload['temperature_max'] == 34
    _, missing = _fake_weather(monkeypatch, [daily], {'obsTime': None})
    assert missing['observed_at'] is None and missing['update_time'] is None
    assert not heat_ready(missing, at=NOW)
    for bad in [[], [tomorrow], [daily, daily], [dict(daily, tempMax=True)], [dict(daily, tempMin=40)]]:
        svc, payload = _fake_weather(monkeypatch, bad, hours=[
            {'fxTime': (NOW + timedelta(hours=i)).isoformat(), 'temp': temp}
            for i, temp in enumerate([18, 19, 40, 21])
        ])
        assert not heat_ready(payload, at=NOW)
        assert payload['temperature_range_source'] == 'hourly'
        assert '07月13日' in heat_notice(payload, NOW)
        assert '温差过大' not in {v['type'] for v in svc.identify_extreme_weather(payload)['conditions']}


@pytest.mark.parametrize('raw, expected, strong', [
    (18, 5, False), ('36', 10, False), ('36.1', 36.1 / 3.6, True), (False, None, False),
])
def test_wind_speed_is_converted_once(monkeypatch, raw, expected, strong):
    svc, payload = _fake_weather(monkeypatch, [], {'windSpeed': raw})
    assert payload['wind_speed'] == expected and payload['wind_speed_unit'] == 'm/s'
    states = {c['type'] for c in svc.identify_extreme_weather(payload)['conditions']}
    assert ('强风' in states) == strong


def test_cache_across_midnight_keeps_evidence_private_and_rechecks_day(app, db_session, monkeypatch):
    import json
    from core import weather
    from core.db_models import WeatherCache

    clock = [utcnow().astimezone(LOCAL).replace(hour=23, minute=59, second=0).astimezone(timezone.utc)]
    calls = []

    def fetch(location):
        calls.append(location)
        return current(clock[0], location=location)

    app.config.update(DEMO_MODE=False)
    monkeypatch.setattr(weather, 'utcnow', lambda: clock[0])
    monkeypatch.setattr(weather, '_get_redis_client', lambda: None)
    monkeypatch.setattr(weather, 'get_weather_fetcher', lambda: SimpleNamespace(get_current_weather=fetch))
    first, used = weather.get_weather_with_cache('都昌', ttl_minutes=20)
    assert not used and len(calls) == 1
    assert weather.get_weather_with_cache('都昌', ttl_minutes=20) == (first, True)
    assert weather.verified_heat_window('都昌', first) == HeatWindow(1, 5)
    clock[0] += timedelta(minutes=2)
    second, used = weather.get_weather_with_cache('都昌', ttl_minutes=20)
    assert not used and len(calls) == 2
    assert weather.verified_heat_window('都昌', second) == HeatWindow(2, 5)
    assert '_heat_days_v1' not in first and '_heat_days_v1' not in second
    history = json.loads(WeatherCache.query.filter_by(location=calls[0]).one().payload)['_heat_days_v1']
    assert len(history) == 2
    assert weather._current_cache(first, clock[0], calls[0]) is None
    assert weather._current_cache(second, clock[0], '另一位置') is None
    assert weather._current_cache(second, clock[0] + timedelta(hours=3), calls[0]) is None
    assert weather.verified_heat_window('都昌', dict(second, weather_point_hash='b' * 64)) == HeatWindow(1, 5)
