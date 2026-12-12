"""以定时的合成天气检查跨日、单位、丢失、过期和独立的气温提示。"""

from datetime import datetime, timedelta, timezone
from itertools import product
from types import SimpleNamespace

import pytest

from core.heat_inputs import (
    HeatWindow, LOCAL, air_available, align_daily, heat_notice, heat_ready, heat_window, observed_temperature,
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
    assert 'forecast_high' not in record_heat_day(current(temperature_min=None), [], NOW)[0]


def _fake_weather(monkeypatch, rows, now=None, hours=None, daily_age=0):
    from services import weather_service as mod

    service = mod.WeatherService()
    service.qweather_key = 'unit-only'
    service.api_base_url = 'https://qweather.invalid/v7'
    payloads = {
        'now': {'code': '200', 'now': dict({'temp': 32, 'humidity': 66, 'obsTime': NOW.isoformat()}, **(now or {}))},
        '7d': {'code': '200', 'daily': rows, 'updateTime': (NOW - timedelta(hours=daily_age)).isoformat()},
        '24h': {'code': '200', 'hourly': hours, 'updateTime': NOW.isoformat()},
    }

    def fetch(url, **_kwargs):
        raw = payloads[url.rsplit('/', 1)[1]]
        return SimpleNamespace(status_code=200, json=lambda: raw)

    monkeypatch.setattr(mod, 'today_local', lambda: NOW.date())
    monkeypatch.setattr('core.heat_inputs.utcnow', lambda: NOW)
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
    monkeypatch.setattr(weather, 'get_weather_fetcher', lambda: SimpleNamespace(
        get_current_weather=fetch, weather_point_hash=lambda _: SITE,
    ))
    first, used = weather.get_weather_with_cache('都昌', ttl_minutes=20)
    assert not used and len(calls) == 1
    assert weather.get_weather_with_cache('都昌', ttl_minutes=20) == (first, True)
    assert weather.verified_heat_window('都昌', first) == HeatWindow(1, 5)
    clock[0] += timedelta(minutes=2)
    second, used = weather.get_weather_with_cache('都昌', ttl_minutes=20)
    assert not used and len(calls) == 2
    assert weather.verified_heat_window('都昌', second) == HeatWindow(2, 5)
    assert '_heat_days_v2' not in first and '_heat_days_v2' not in second
    history = json.loads(WeatherCache.query.filter_by(location=calls[0]).one().payload)['_heat_days_v2']
    assert len(history) == 2
    assert weather._current_cache(second, clock[0], calls[0], 'e' * 64) is None
    assert weather._current_cache(second, clock[0], calls[0], SITE) == second
    assert weather._current_cache(first, clock[0], calls[0], SITE) is None
    assert weather._current_cache(second, clock[0], '另一位置', SITE) is None
    assert weather._current_cache(second, clock[0] + timedelta(hours=3), calls[0], SITE) is None
    assert weather.verified_heat_window('都昌', dict(second, weather_point_hash='b' * 64)) == HeatWindow(1, 5)


@pytest.mark.parametrize('path', ['/dashboard', '/elder-mode', '/risk'])
@pytest.mark.parametrize('case', ['hot_only', 'hourly', 'stable', 'ambiguous', 'stale', 'cold'])
def test_boundaries_and_independent_heat_notice(
    path, case, authenticated_client, db_session, monkeypatch,
):
    from core.db_models import WeatherData
    from services import public_service
    from services.user import dashboard_service

    clock = utcnow()
    raw = current(clock)
    if case == 'hot_only':
        raw.update(temperature=39, temperature_max=None, humidity=None)
    elif case == 'hourly':
        raw.update(temperature_range_source='hourly', temperature_max=39, temperature_estimated=True,
                   temperature_range_updated_at=clock.isoformat(),
                   temperature_range_hours=[[(clock + timedelta(hours=i + 1)).isoformat(), v]
                                            for i, v in enumerate([17, 20, 37, 39])])
    elif case == 'ambiguous':
        raw.update(temperature=36, humidity=72, temperature_min=28, temperature_max=38)
    elif case == 'stable':
        raw.update(temperature=36, humidity=72, temperature_min=29, temperature_max=38)
    elif case == 'stale':
        raw.update(temperature=39, observed_at=(clock - timedelta(hours=3)).isoformat(),
                   temperature_range_date='2000-01-01')
    elif case == 'cold':
        raw.update(temperature=0, temperature_min=-2, temperature_max=5, humidity=90)

    for module in (dashboard_service, public_service):
        monkeypatch.setattr(module, 'get_weather_with_cache', lambda *_: (raw, True))
    monkeypatch.setattr(dashboard_service, 'ensure_user_location_valid', lambda: '都昌')
    monkeypatch.setattr(dashboard_service, '_dashboard_forecast_days', lambda *_: [])
    response = authenticated_client.get(path)
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    if case in ('hot_only', 'hourly', 'ambiguous', 'stable'):
        assert '请核对去程、返程和接送安排' in body
        assert 'id="heatRiskAdjust"' not in body
    if case in ('hot_only', 'hourly', 'stale'):
        assert not WeatherData.query.filter_by(location='都昌').count()
        assert '热环境参考为 低风险' not in body
    if case == 'hot_only':
        assert '39°C' in body and '今日预报最高' not in body
    if case == 'hourly':
        assert '小时预报中' in body and '今日预报最高' not in body
    if case == 'stale':
        assert '39°C' not in body and '请核对去程' not in body
    if case == 'stable':
        assert '75.0 到 95.0 分' in body and '范围都在极高档' in body
    if case == 'ambiguous':
        assert '70.0 到 90.0 分' in body and '可能从高到极高档' in body
        assert '规律补水' not in body
    if case == 'cold':
        assert '高温参考线' not in body and '热环境参考在' not in body
        assert '实况气温 0°C' in body and '先备好保暖衣物' in body and '早晚开窗换气' not in body


def test_interval_scores_cover_all_admissible_assignments():
    from services.heat_action_service import HeatActionService

    service = HeatActionService()
    for t, rh, minimum in product((20, 30, 35, 40), (5, 40, 90), (21, 24, 26, 28, 30)):
        data = current(temperature=t, humidity=rh, temperature_min=minimum, temperature_max=40)
        for start in range(1, 5):
            for end in range(start + 1, 6):
                possible = [service.calculate_heat_risk(data, d) for d in range(start, end + 1)]
                levels = {row['risk_level'] for row in possible}
                value = service.calculate_heat_risk(data, HeatWindow(start, end))
                assert value['risk_score'] is None and value['risk_score_norm'] is None
                assert not service.build_risk_reasons(value)
                assert value['window']['min_score'] == min(row['risk_score'] for row in possible)
                assert value['window']['max_score'] == max(row['risk_score'] for row in possible)
                assert value['risk_level'] == (next(iter(levels)) if len(levels) == 1 else None)


def test_other_weather_does_not_disappear_when_heat_is_low():
    from core.heat_inputs import outdoor_notices
    from services.heat_guidance import action_plan

    raw = current(utcnow(), temperature_max=29, wind_speed=11)
    assert 'wind' in outdoor_notices(raw)
    assert [a['id'] for a in action_plan('低风险', raw)] == ['wind', 'check_in']
    assert 'wind' not in outdoor_notices(dict(raw, wind_speed_unit=None))
    cold = dict(raw, temperature=1, humidity=None)
    assert set(outdoor_notices(cold)) == {'cold', 'wind'}
    assert '寒潮' not in str(outdoor_notices(cold))
    assert not action_plan(None, raw)
    assert not action_plan('?', raw)


def test_future_alerts_never_suppress_current_entries(authenticated_client, db_session, monkeypatch):
    from core.db_models import WeatherAlert
    from services.user import dashboard_service

    now = utcnow()
    for i in range(-1, 8):
        db_session.add(WeatherAlert(
            location='都昌', alert_date=now - timedelta(minutes=10 * i),
            alert_type='记录', alert_level='中', description=f'程序检查项{i}',
        ))
    db_session.commit()
    monkeypatch.setattr(dashboard_service, 'get_weather_with_cache', lambda *_: (None, True))
    monkeypatch.setattr(dashboard_service, 'ensure_user_location_valid', lambda: '都昌')
    monkeypatch.setattr(dashboard_service, '_dashboard_forecast_days', lambda *_: [])
    body = authenticated_client.get('/dashboard').get_data(as_text=True)
    assert '显示最近 5 条站内记录' in body and '共 5 条' not in body
    assert '程序检查项-1' not in body and '程序检查项4' in body and '程序检查项5' not in body


def test_independent_receipts_reject_regression_and_same_issuer_conflicts():
    earlier = NOW - timedelta(hours=1)
    hot = current(earlier, temperature=39, humidity=None, temperature_range_source='hourly')
    rows = record_heat_day(hot, [], earlier)
    assert heat_window(27, rows, SITE, NOW) == HeatWindow(1, 5)
    assert record_heat_day({'is_mock': True}, rows, NOW) == rows
    assert record_heat_day(current(weather_point_hash='f' * 64), rows, NOW)[0]['observed_temp'] == 23
    data = current(temperature=18, temperature_max=28)
    rows = record_heat_day(data, rows, NOW)
    assert rows[0]['observed_temp'] == 39
    older = current(earlier, temperature_max=41)
    assert align_daily(older, rows, NOW)['temperature_max'] == 28
    assert record_heat_day(older, rows, NOW) == rows
    other = dict(data, temperature_max=40)
    rows = record_heat_day(other, rows, NOW)
    assert rows[0]['conflict'] is True
    for same_issue in (data, other):
        aligned = align_daily(same_issue, rows, NOW)
        assert not heat_ready(aligned, at=NOW)
        assert aligned['temperature_range_source'] == 'conflict'
    later = dict(data, temperature_range_updated_at=NOW.isoformat())
    rows = record_heat_day(later, rows, NOW)
    assert rows[0]['conflict'] is False
    assert heat_ready(align_daily(later, rows, NOW), at=NOW)


@pytest.mark.parametrize('changes,low,high', [
    ({'temperature_min': None}, 1, 5),
    ({'observed_at': None}, 1, 5),
    ({'observed_at': None, 'temperature_max': 35}, 2, 5),
    ({'temperature_min': None, 'temperature': 39}, 2, 5),
    ({'humidity': None}, 1, 1),
])
def test_which_partial_days_can_break_a_streak(changes, low, high):
    yesterday = NOW - timedelta(days=1)
    rows = record_heat_day(current(yesterday, **dict({'temperature_max': 34}, **changes)), [], yesterday)
    assert heat_window(36, rows, SITE, NOW) == HeatWindow(low, high)
    for values in [
        {'version': True}, {'observed_checked_at': 'not a clock', 'observed_temp': 99},
        {'forecast_checked_at': (NOW + timedelta(hours=1)).isoformat(), 'forecast_high': 42},
    ]:
        assert heat_window(36, [dict(rows[0], **values)], SITE, NOW) == HeatWindow(1, 5)


def test_old_daily_source_cannot_hide_fresh_hourly_peak(monkeypatch):
    daily = {'fxDate': '2026-07-12', 'tempMin': '23', 'tempMax': '28'}
    for age in [13, -1]:
        _, value = _fake_weather(monkeypatch, [daily], daily_age=age, hours=[
            {'fxTime': (NOW + timedelta(hours=i)).isoformat(), 'temp': t}
            for i, t in enumerate([22, 25, 37, 25])
        ])
        assert '37°C' in heat_notice(value, NOW)
        assert not heat_ready(value, at=NOW)


def test_absent_cache_receipts_and_scheduled_refresh(app, db_session, monkeypatch):
    import json
    from core import weather
    from core.constants import DEFAULT_CITY_LABEL
    from core.db_models import WeatherCache, WeatherData
    from services.pipelines import sync_weather_cache as scheduled
    from services.weather_service import WeatherService

    app.config.update(DEMO_MODE=False, QWEATHER_CANONICAL_LOCATION='116.20,29.27')
    monkeypatch.setattr(scheduled, 'app', app)
    day = utcnow()
    key = DEFAULT_CITY_LABEL
    yesterday = day - timedelta(days=1)
    with app.app_context():
        monkeypatch.setattr(weather, 'utcnow', lambda: yesterday)
        weather.merge_weather_cache(key, current(yesterday, location=key))
        db_session.commit()
        row = WeatherCache.query.filter_by(location=key).one()
        assert weather._current_cache(json.loads(row.payload), yesterday, key, SITE) is None

    monkeypatch.setattr(weather, 'utcnow', lambda: day)
    # 已有天气历史。包含重复地点也只能预热一次，日表不能吞入估计的空气值。
    data = current(day, location=key, temperature=35, temperature_max=37, aqi=99)
    monkeypatch.setattr(WeatherService, 'get_current_weather', lambda self, _: data)
    result = scheduled.sync_weather_cache([key, key])
    assert result['updated'] == 1 and result['locations'] == 1
    db_session.expire_all()
    assert weather.verified_heat_window(key, data) == HeatWindow(2, 5)
    record = WeatherData.query.one()
    assert record.aqi is None and record.is_extreme and '高温' in record.extreme_type
    old_time = WeatherCache.query.one().fetched_at
    monkeypatch.setattr(weather, 'utcnow', lambda: day + timedelta(minutes=5))
    weather.merge_weather_cache(key, dict(data, temperature=38))
    db_session.commit()
    assert WeatherCache.query.one().fetched_at == old_time
    delayed = dict(data, observed_at=(day - timedelta(minutes=1)).isoformat(), temperature=18,
                   temperature_range_updated_at=(day + timedelta(minutes=2)).isoformat(), temperature_max=41)
    kept = weather.merge_weather_cache(key, delayed, publish=True)
    db_session.commit()
    assert kept['temperature'] == 35 and kept['temperature_max'] == 41

    def outer():
        db_session.expire_all()
        row = WeatherCache.query.one()
        assert row.fetched_at == old_time
        return json.loads(row.payload)

    assert outer()['temperature_max'] == 41
    weather.merge_weather_cache(key, dict(delayed, temperature_max=29))
    db_session.commit()
    for packet in (outer(), weather.merge_weather_cache(key, data)):
        assert packet['temperature_range_source'] == 'conflict'
        assert packet['temperature_max'] is None and packet['temperature_min'] is None
    revised = dict(delayed, temperature_max=36, temperature_range_updated_at=(day + timedelta(minutes=3)).isoformat())
    weather.merge_weather_cache(key, revised)
    db_session.commit()
    assert outer()['temperature_range_source'] == 'daily'
    assert outer()['temperature'] == 35 and outer()['temperature_max'] == 36
    assert WeatherCache.query.one().fetched_at == old_time
    data.update(is_mock=True, temperature=3)
    assert scheduled.sync_weather_cache([key])['updated'] == 1
    db_session.expire_all()
    assert WeatherData.query.one().temperature == 35
    history = json.loads(WeatherCache.query.one().payload)['_heat_days_v2']
    assert len(history) == 2 and history[-1]['observed_temp'] == 38


def test_no_weather_does_not_create_random_weather():
    from services.weather_service import WeatherService
    from core.weather import get_fallback_weather_data

    service = WeatherService()
    service.use_openmeteo_fallback = False
    for result in [service._get_fallback_weather('都昌'), get_fallback_weather_data()]:
        assert result.get('is_mock') and result.get('temperature') is None


def test_missing_providers_and_unverified_members_never_create_future_weather(monkeypatch):
    from services.weather_service import WeatherService

    service = WeatherService()
    monkeypatch.setattr(service, '_qweather_is_configured', lambda: False)
    service.use_openmeteo_fallback = False
    assert service.get_weather_forecast('都昌') == []
    item = service._normalize_qweather_daily_entry({
        'tempMin': '31', 'tempMax': '31', 'fxDate': '2026-07-12', 'windSpeedDay': '18',
    })
    assert item['wind_speed'] == 5 and item['wind_speed_unit'] == 'm/s'
    only = service._merge_multimodel_forecast([item], [], 1)[0]
    assert only['comparison_only'] is True
    assert only['temperature_max'] == only['temperature_min'] == 31
    assert only['predictability_score'] is None and only['temperature_ensemble_std'] is None
    assert only['condition'] == '' and only['temperature_ensemble_p10'] is None
    for broken in [dict(is_mock=True), dict(temperature_max=None), dict(temperature_min=True),
                   dict(temperature_min=32), dict(date='2026-02-31'), dict(data_source='other')]:
        assert not service._merge_multimodel_forecast([dict(item, **broken)], [], 1)
    assert not service._merge_multimodel_forecast([item, item], [], 1)
    alternate = dict(item, temperature_max=39, temperature_min=31, data_source='Open-Meteo')
    both = service._merge_multimodel_forecast([item], [alternate], 1)[0]
    assert both['temperature_max'] == 35 and both['temperature_min'] == 31
    assert both['temperature_ensemble_p10'] == 31.4 and both['temperature_ensemble_p90'] == 34.6


def test_current_and_daily_both_visible_when_streak_threshold_changes(app):
    raw = current(temperature=35, temperature_min=4, temperature_max=36)
    with app.app_context():
        app.config['HEAT_HOT_DAY_THRESHOLD'] = 37
        assert heat_window(36, at=NOW).maximum == 0
        notice = heat_notice(raw, NOW)
        assert '35°C' in notice and '今日预报最高 36°C' in notice
        app.config['HEAT_HOT_DAY_THRESHOLD'] = 32
        assert heat_notice(dict(raw, temperature=32, temperature_max=33), NOW) is None
