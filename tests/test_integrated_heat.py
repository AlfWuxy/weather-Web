"""全为本地合成的边界、日期与算法一致性检查，不提供真实监测精度或患者结论。"""
from datetime import datetime, timedelta, timezone
from itertools import product
import math
from types import SimpleNamespace

import pytest

from core import heat_inputs, weather
from core.heat_inputs import (
    LOCAL, daily_extremes, heat_notice, heat_ready, observed_temperature, outdoor_notices,
    parse_stamp, verified_air, wind_speed_ms,
)
from core.normalization import (
    compute_layer1_weather_hazard, evaluate_fan_safety_quadrant, rothfusz_heat_index_c, wind_chill_c,
)
from services import heat_action_service
from services.community_risk_cache import build_community_weather_signature
from services.heat_action_service import HeatActionService
from services.user._common import _action_plan, build_staggered_outdoor_window
from services.user._helpers import _build_caregiver_message


NOW = datetime(2026, 7, 12, 6, 0, tzinfo=LOCAL)
UTC_NOW = NOW.astimezone(timezone.utc)


@pytest.fixture(autouse=True)
def synthetic_clock(monkeypatch):
    for module in (weather, heat_inputs, heat_action_service):
        monkeypatch.setattr(module, 'utcnow', lambda: UTC_NOW)


def sample(**overrides):
    """复现审阅记录 46 的早晨，不调用实际天气、家庭或推送服务。"""
    return {
        'data_source': 'QWeather', 'observed_at': NOW.isoformat(),
        'location': '都昌县', 'temperature_range_source': 'daily', 'temperature_estimated': False,
        'temperature_range_date': NOW.date().isoformat(), 'temperature_range_updated_at': UTC_NOW.isoformat(),
        'temperature': 24, 'temperature_min': 23, 'temperature_max': 37, 'humidity': 75,
        'wind_speed': 1.0, 'wind_speed_unit': 'm/s', 'pressure': 1000.0, 'weather_condition': '晴',
        'aqi': 40, 'pm25': 10, 'air_quality_available': True,
        'air_observed_at': NOW.isoformat(), 'aqi_standard': 'cn-mee', 'pm25_unit': 'μg/m³',
        **overrides,
    }


def evaluate(data, days=1):
    return HeatActionService().calculate_heat_risk(data, consecutive_hot_days=days)


def test_same_cool_morning_with_and_without_hot_afternoon():
    base = evaluate(sample(temperature_max=31), 0)
    hot = evaluate(sample())
    assert (base['risk_score'], hot['risk_score']) == (20.1, 60.3)
    assert (base['risk_level'], hot['risk_level']) == ('low', 'high')
    assert base['heat_notice'] is None and '今日预报最高 37°C' in hot['heat_notice']
    assert hot['layer1_hazard']['heat_source'] == 'forecast_high'
    assert hot['layer1_hazard']['apparent_temperature_c'] == base['layer1_hazard']['apparent_temperature_c']
    assert hot['heat_index'] is None
    assert HeatActionService().build_risk_reasons(hot) == [
        {'label': '今日预报最高温', 'value': '37.0°C', 'weight': 100},
    ]


def test_432_synthetic_mornings_have_a_peak_signal_without_treating_rh_as_afternoon():
    count = 0
    for temp, rh, wind in product(range(24, 33), range(40, 96, 5), range(1, 5)):
        data = sample(temperature=temp, humidity=rh, wind_speed=wind)
        peak = evaluate(data)
        low = evaluate(dict(data, temperature_max=33), 0)
        assert peak['heat_notice'] and peak['risk_score'] >= 60.3
        assert peak['risk_level'] in ('high', 'extreme')
        assert peak['risk_score'] >= low['risk_score']
        assert peak['heat_index'] == low['heat_index']
        assert peak['layer1_hazard']['components']['heat'] >= (37 - 28) / (39 - 28)
        count += 1
    assert count == 432


@pytest.mark.parametrize('changes', [
    {'air_observed_at': None}, {'air_observed_at': (NOW - timedelta(minutes=180)).isoformat()},
    {'air_observed_at': (NOW - timedelta(minutes=120, seconds=1)).isoformat()},
    {'air_observed_at': (NOW + timedelta(seconds=1)).isoformat()},
    {'air_quality_available': 1}, {'air_quality_available': 'true'}, {'aqi_standard': 'us-epa'},
    {'aqi_standard': None}, {'aqi_estimated': True}, {'air_quality_estimated': True},
    {'pm25_unit': 'mg/m³'}, {'pm25': False}, {'pm25': None}, {'aqi': 'nan'},
    {'aqi': -1}, {'aqi': 501}, {'data_source': 'Open-Meteo'},
])
def test_invalid_air_never_creates_a_high_score_or_uses_weather_time(changes):
    data = sample(temperature=20, temperature_max=22, temperature_min=17, aqi=220)
    valid = evaluate(data, 0)
    assert valid['risk_score'] == 73.8 and valid['air_quality_mode'] == 'observed'
    assert valid['mode'] == 'air'
    assert HeatActionService().build_risk_reasons(valid)[0]['weight'] == 100
    assert valid['factor_scores'][0]['key'] == 'air'
    assert '空气' in _action_plan('高风险', heat_result=valid)[0]['title']
    data.update(changes)
    invalid = evaluate(data, 0)
    assert not verified_air(data)
    assert invalid['air_quality_mode'] == 'unavailable'
    assert invalid['risk_score'] == 0
    assert invalid['factor_scores'] == []
    assert HeatActionService().build_risk_reasons(invalid) == []


def test_weather_air_and_daily_evidence_expire_in_cache_even_if_numbers_unchanged(monkeypatch):
    data = sample(air_observed_at=(NOW - timedelta(hours=2)).isoformat(),
                  temperature_range_updated_at=(NOW - timedelta(hours=12)).isoformat())
    first = build_community_weather_signature(data)
    assert first['current_verified'] and first['air_verified'] and first['daily_verified']
    assert first['wind_ms'] == 1
    assert build_community_weather_signature(dict(data, wind_speed_unit='km/h')) != first
    for module in (weather, heat_inputs):
        monkeypatch.setattr(module, 'utcnow', lambda: UTC_NOW + timedelta(seconds=1))
    after = build_community_weather_signature(data)
    assert after['current_verified'] and not after['air_verified'] and not after['daily_verified']
    assert after != first


@pytest.mark.parametrize('change', [
    {'data_source': 'Mock'}, {'source': 'Open-Meteo'}, {'is_mock': True}, {'is_demo': True},
    {'is_stale': True}, {'is_stale': 'false'}, {'is_forecast': 1}, {'data_source': None},
])
def test_invalid_metadata_cannot_create_claims(change):
    data = sample(temperature=38, temperature_max=41)
    data.update(change)
    result = evaluate(data)
    assert result['risk_score'] is None
    assert result['heat_notice'] is None
    assert result['outdoor_notices'] == {}
    assert result['fan_safety']['fan_allowed'] is None
    assert not heat_ready(data)


@pytest.mark.parametrize('change', [
    {'temperature_range_source': 'hourly'}, {'temperature_range_source': None},
    {'temperature_estimated': True}, {'temperature_range_updated_at': (NOW + timedelta(minutes=1)).isoformat()},
    {'temperature_range_date': UTC_NOW.date().isoformat()},
    {'temperature_range_updated_at': (NOW - timedelta(hours=12, seconds=1)).isoformat()},
    {'temperature_range_updated_at': NOW.replace(tzinfo=None).isoformat()},
    {'temperature_min': 41}, {'temperature_min': None}, {'temperature_max': 61},
    {'temperature_max': True}, {'tmax': 12}, {'tmin': 12}, {'temperature_max': math.inf},
])
def test_independent_observation_remains_after_daily_rejection(change):
    data = sample(temperature=36)
    data.update(change)
    assert daily_extremes(data) == (None, None)
    result = evaluate(data)
    assert result['status'] == 'degraded'
    assert result['night_min'] is None and result['risk_score'] is None
    assert '实况' in result['heat_notice'] and '预报' not in result['heat_notice']


@pytest.mark.parametrize('change', [
    {'observed_at': None}, {'observed_at': (NOW + timedelta(seconds=1)).isoformat()},
    {'observed_at': (NOW - timedelta(hours=2, seconds=1)).isoformat()},
    {'temperature': False}, {'temperature': 10 ** 500}, {'temperature': math.nan},
    {'is_forecast': True},
])
def test_independent_daily_warning_never_replaces_missing_observation(change):
    data = sample(**change)
    assert observed_temperature(data) is None
    result = evaluate(data)
    assert result['risk_level'] == 'unavailable' and result['risk_score'] is None
    assert result['heat_index'] is None
    assert '实况' not in result['heat_notice'] and '预报最高 37°C' in result['heat_notice']


def test_cross_day_cannot_fuse_even_within_two_hours():
    after_midnight = NOW.replace(hour=0, minute=5)
    before = after_midnight - timedelta(minutes=15)
    data = sample(observed_at=before.isoformat(), temperature=36, temperature_range_updated_at=before.isoformat())
    assert observed_temperature(data, after_midnight) == 36
    assert daily_extremes(data, after_midnight) == (23, 37)
    assert not heat_ready(data, at=after_midnight)
    signal = heat_notice(data, after_midnight)
    assert '07月11日' in signal and '今日预报最高' in signal


def test_hourly_peak_is_a_dated_notice_and_cannot_become_today_high():
    now = NOW.replace(hour=22)
    rows = [
        {'data_source': 'QWeather', 'update_time': now.isoformat(),
         'time': (now + timedelta(hours=h)).isoformat(), 'temperature': value}
        for h, value in enumerate((26, 25, 30, 36))
    ]
    data = sample(temperature_range_source='hourly', temperature_range_updated_at=now.isoformat(),
                  hourly_series=rows)
    signal = heat_notice(data, now)
    assert '07月13日 01:00' in signal and '今日预报最高' not in signal
    assert daily_extremes(data, now) == (None, None)
    packed = [[r['time'], r['temperature']] for r in rows]
    assert signal == heat_notice(dict(data, hourly_series=[], temperature_range_hours=packed), now)
    for update in (
        {'is_mock': True}, {'data_source': 'Open-Meteo'}, {'update_time': None},
        {'time': rows[1]['time']}, {'time': (now + timedelta(minutes=31)).isoformat()},
        {'temperature': False}, {'temp': 22},
    ):
        assert heat_notice(dict(data, hourly_series=[dict(rows[0], **update), *rows[1:]]), now) is None


@pytest.mark.parametrize('temp_f,rh,expected,branch', [
    (80, 80, 29.02, None), (95, 5, 31.21, 'low_humidity'), (82, 95, 34.43, 'high_humidity'),
    (95, 13, 32.45, None), (95, 70, 50.34, None), (112, 10, 41.53, 'low_humidity'),
])
def test_wpc_fahrenheit_cases(temp_f, rh, expected, branch):
    result = rothfusz_heat_index_c((temp_f - 32) / 1.8, rh)
    assert result['adjustment'] == branch
    assert result['heat_index_c'] == pytest.approx(expected, abs=0.01)


def test_wpc_simple_screen_low_is_not_regression_and_extrapolation_is_suppressed():
    assert rothfusz_heat_index_c(26.7, 40)['reason'] == 'below_wpc_screen'
    assert rothfusz_heat_index_c(24, 75)['screen_c'] == 24.21
    assert rothfusz_heat_index_c(True, 65)['reason'] == 'invalid_input'
    hot = evaluate(sample(temperature=60, temperature_max=60, humidity=100, wind_speed_unit=None))
    assert hot['heat_index'] is None and hot['heat_index_reason'] == 'outside_display_range'
    assert hot['risk_level'] == 'high' and hot['heat_notice']


@pytest.mark.parametrize('inputs,expected', [
    ({'wind_speed': 3.6, 'wind_speed_unit': 'km/h'}, 1.0),
    ({'wind_speed': 1, 'wind_speed_unit': 'm/s'}, 1.0),
    ({'wind_speed': 3.6}, None), ({'wind_speed_ms': 0}, 0),
    ({'wind_speed_ms': 1, 'wind_speed': 3.6, 'wind_speed_unit': 'km/h'}, 1.0),
    ({'wind_speed_ms': 1, 'wind_speed': 36, 'wind_speed_unit': 'km/h'}, None),
    ({'wind_speed_ms': False, 'wind_speed': 1, 'wind_speed_unit': 'm/s'}, None),
    ({'wind_speed': True, 'wind_speed_unit': 'm/s'}, None),
    ({'wind_speed_ms': 10 ** 500}, None), ({'wind_speed': 'inf', 'wind_speed_unit': 'm/s'}, None),
])
def test_wind_conversion_or_unknown(inputs, expected):
    assert wind_speed_ms(inputs) == expected


def test_wind_chill_and_cold_notices_only_pair_same_time_weather():
    assert wind_chill_c(10.01, 6) is None
    assert wind_chill_c(0, 3 * 0.44704) is None
    assert wind_chill_c(10, 3.01 * 0.44704) is not None
    assert wind_chill_c(-32 / 1.8, 15 * 0.44704) == pytest.approx(-28.55, abs=0.01)
    data = sample(temperature=6, temperature_min=6, temperature_max=16, wind_speed=36, wind_speed_unit='km/h')
    result = evaluate(data, 0)
    assert result['layer1_hazard']['cold_source'] == 'wind_chill'
    assert result['cold_branch']['active'] and '风寒' in result['outdoor_notices']['cold']
    assert not outdoor_notices(dict(data, wind_speed_unit=None))
    warm = dict(data, temperature=14, temperature_min=2)
    assert '实况' not in outdoor_notices(warm)['cold']
    assert '风寒' not in outdoor_notices(warm)['cold']
    assert '预报最低 2°C' in outdoor_notices(warm)['cold']
    assert heat_notice(warm) is None
    assert build_staggered_outdoor_window(warm)['season'] == 'cold'
    assert '05:00' not in str(build_staggered_outdoor_window(warm))


def test_daily_forecast_uses_no_humidity_wind_or_air_from_another_time():
    for t, rh in ((10, 25), (29, 90)):
        layer = compute_layer1_weather_hazard(temp_c=t, tmax_c=37, tmin_c=3, rh_pct=rh, wind_ms=20,
                                              aqi=220, pm25=160, is_forecast=True, air_quality_available=True)
        assert layer['wind_chill_c'] is None and layer['apparent_temperature_c'] is None
        assert layer['air_quality_mode'] == 'unavailable_forecast'
        assert layer['heat_source'] == 'forecast_high' and layer['cold_source'] == 'forecast_low'
        assert layer['components']['heat'] == pytest.approx(9 / 11)


def test_fan_advice_separates_outdoor_and_explicit_indoor_conditions():
    for t in (25, 36, 38, 45):
        fan = evaluate_fan_safety_quadrant(t, 60, age=85, has_anticholinergic=True)
        assert fan['fan_allowed'] is None and fan['fan_upper_limit_c'] is None
        assert fan['fan_alone_sufficient'] is False and not fan['cooling_site_recommended']
        assert '室温' in fan['guidance_zh']
    threshold = (90 - 32) / 1.8
    hot = evaluate_fan_safety_quadrant(26, 50, indoor_temp_c=threshold)
    assert hot['fan_allowed'] is False and hot['status'] == 'ok'
    moderate = evaluate_fan_safety_quadrant(45, 15, indoor_temp_c=threshold - 0.1, indoor_rh_pct=65)
    assert moderate['fan_allowed'] is None and moderate['fan_alone_sufficient'] is False


def test_mix_and_caregiver_copy_do_not_leak_private_data_or_imply_relay():
    data = sample(temperature=3, temperature_min=2, temperature_max=37, wind_speed=12, aqi=210)
    result = evaluate(data)
    assert set(result['active_hazards']) == {'heat', 'cold', 'air', 'wind'}
    actions = _action_plan('高风险', weather_data=data, heat_result=result)
    assert {'wind_check', 'air_check', 'cold_morning_peak', 'stay_indoor'} <= {i['id'] for i in actions}
    pair = SimpleNamespace(short_code='synthetic_only')
    member = SimpleNamespace(name='不应出现的合成姓名', relation='母亲', chronic_diseases='["合成健康标签"]')
    draft = _build_caregiver_message(pair, 'cold', data, member, '/fixture', result)
    assert '预报最高' in draft and '预报最低' in draft and '空气质量' in draft
    assert not any(term in draft for term in ('不应出现', '合成健康标签', '寒潮', '多喝水', '已接替'))


def test_contribution_breakdown_matches_formula_with_ties_interaction_and_streak():
    for data, days in ((sample(temperature=39, temperature_max=39, temperature_min=29, aqi=220), 1),
                       (sample(temperature_max=35), 5), (sample(temperature_min=-5), 1)):
        result = evaluate(data, days)
        factors = result['factor_scores']
        assert sum(i['weight'] for i in HeatActionService().build_risk_reasons(result)) == 100
        assert result['risk_score'] == round(100 * min(1.0, sum(i['contribution'] for i in factors)), 1)
    full = evaluate(sample(temperature=39, temperature_max=39, temperature_min=29, aqi=220))
    values = full['layer1_hazard']['contributions_before_cap']
    assert values['heat'] == values['night'] == values['air']
    assert values['synergy'] == pytest.approx(0.15)
    assert 'hot_streak' in {f['key'] for f in evaluate(sample(temperature_max=35), 5)['factor_scores']}


@pytest.mark.parametrize('invalid', [False, 1.5, '3', 'abc', -1, 367, 10 ** 500])
def test_invalid_streak_does_not_create_days_or_erase_a_real_notice(invalid):
    result = evaluate(sample(), invalid)
    assert result['streak_status'] == 'missing' and result['consecutive_hot_days'] is None
    assert result['heat_notice'] and result['risk_level'] == 'high'


@pytest.mark.parametrize('raw', [
    '2026-07-12', '2026-07-12T06:00', '2026-07-12T06:00-00:00',
    '2026-07-12T06:00+14:30', '9999-12-31T23:59-03:00', '0001-01-01T00:00+08:00',
    '2026-07-99T06:00+08:00', True, [], NOW.replace(tzinfo=None),
])
def test_ambiguous_or_overflow_timestamps_are_invalid(raw):
    assert parse_stamp(raw) is None


def test_only_adjacent_days_with_matching_local_observation_count(app, db_session, monkeypatch):
    from core.db_models import WeatherData

    monkeypatch.setitem(app.config, 'QWEATHER_CANONICAL_LOCATION', '116.20,29.27')
    monkeypatch.setitem(app.config, 'DEMO_MODE', False)
    monkeypatch.setitem(app.config, 'HEAT_HOT_DAY_THRESHOLD', 35)
    target = NOW.date()

    def row(ago, observed_ago, value, site='都昌县'):
        return WeatherData(
            date=target - timedelta(days=ago), location=site,
            observed_at=UTC_NOW - timedelta(days=observed_ago),
            temperature=value, temperature_max=39, data_source='QWeather', quality_version=1,
        )

    # 昨天的 UTC 日期实际为前天，必须还原到都昌当地日期。
    yesterday = row(1, 1, 35)
    previous = row(2, 2, 36)
    db_session.add_all([yesterday, previous, row(3, 4, 35), row(4, 4, 38), row(3, 3, 39, site='外地')])
    db_session.flush()

    def count(data=None, **kwargs):
        return weather.get_consecutive_hot_days('都昌', weather_data=sample() if data is None else data, **kwargs)

    assert count() == 3
    assert count(max_days=2) == 2
    assert count(sample(temperature=37, temperature_max=29)) == 3
    assert count(sample(temperature_max=34)) == 0
    assert count(sample(location='外地')) is None
    assert count(sample(data_source='Open-Meteo')) == 1
    assert count(sample(location=None)) == 1
    assert count(sample(is_stale=True)) is None
    assert count(sample(temperature_estimated=True)) is None
    assert count(today_max=36) is None
    assert count(target_date=target - timedelta(days=1)) is None
    for bad_threshold in (None, False, 'bad', 0, -1, math.inf):
        monkeypatch.setitem(app.config, 'HEAT_HOT_DAY_THRESHOLD', bad_threshold)
        assert count() is None
    monkeypatch.setitem(app.config, 'HEAT_HOT_DAY_THRESHOLD', 35)
    yesterday.temperature = 26
    assert count() == 1
    yesterday.temperature = 37
    yesterday.quality_version = 0
    assert count() == 1
    yesterday.quality_version = 1
    yesterday.observed_at = None
    assert count() == 1
    db_session.delete(yesterday)
    db_session.flush()
    assert count() == 1
    monkeypatch.setitem(app.config, 'DEMO_MODE', True)
    assert count() is None


def test_public_risk_page_separates_peak_air_and_unavailable_inputs(client, monkeypatch):
    from core.weather_evidence import point_hash

    client.application.config.update(QWEATHER_CANONICAL_LOCATION='116.20,29.27')
    monkeypatch.setattr('services.public_service.utcnow', lambda: UTC_NOW)
    monkeypatch.setattr('services.family_revision.cached_week', lambda *a: None)
    data = sample(weather_point_hash=point_hash('116.20,29.27'), is_mock=False)
    monkeypatch.setattr('services.public_service.get_weather_with_cache', lambda *_: (data, False))
    monkeypatch.setattr('services.public_service.get_consecutive_hot_days', lambda *_, **kw: None)

    def rendered():
        response = client.get('/risk')
        assert response.status_code == 200
        return response.get_data(as_text=True)

    body = rendered()
    assert '今日预报最高 37°C' in body
    assert '连续高温 记录不足' in body and '连续高温 0天' not in body
    assert '今日天气行动参考 · 高风险' in body
    data.update(temperature=20, temperature_max=22, temperature_min=17, aqi=220)
    air = rendered()
    assert '空气质量实况' in air and 'AQI 220' in air
    assert '提前备好饮用水' not in air
    data.update(air_observed_at=(NOW - timedelta(hours=3)).isoformat())
    expired = rendered()
    assert '空气质量暂未核实' in expired and 'AQI 220' not in expired
    assert '这次没有哪一项天气在加分' in expired
    data.update(observed_at=None, temperature_max=37)
    partial = rendered()
    assert '今日预报最高 37°C' in partial
    assert '风险等级暂不显示' in partial
    assert 'data-heat-risk-score=' not in partial


def test_incomplete_short_code_page_retains_notice_and_help_without_stale_grade(app, db_session):
    from flask import render_template

    partial = evaluate(sample(observed_at=None))
    with app.test_request_context('/fixture'):
        body = render_template(
            'action_checkin.html', stage='action', pair=SimpleNamespace(short_code='synthetic_only'),
            status=SimpleNamespace(risk_level='极高'), risk_label=None, weather=None, heat_result=partial,
            actions=[], risk_reasons=[], resources=[], recent_series=[],
        )
    assert '今日预报最高 37°C' in body
    assert '风险等级暂不显示' in body
    assert 'class="elder-help-form"' in body and 'id="btnShowChecklist"' in body
    assert 'data-heat-risk-score=' not in body
    assert 'id="heatRiskAdjust"' not in body


def test_low_optional_air_or_night_does_not_dilute_the_peak():
    for temp in range(24, 40):
        readings = dict(temp_c=temp, tmax_c=max(28, temp), rh_pct=85., wind_ms=2.)
        current = compute_layer1_weather_hazard(**readings)
        day = compute_layer1_weather_hazard(**readings, tmin_c=20.)
        clean = compute_layer1_weather_hazard(**readings, tmin_c=20., aqi=50, pm25=10, air_quality_available=True)
        assert current['H_t'] == day['H_t'] == clean['H_t']
        assert current['unavailable_components'] == ['night', 'air']
        assert 'air' not in day['components']
        assert clean['components']['air'] == 0
    with_air = evaluate(sample(temperature=37, temperature_max=39, temperature_min=22, humidity=20, wind_speed=2))
    no_air = evaluate(sample(temperature=37, temperature_max=39, temperature_min=22, humidity=20,
                             wind_speed=2, air_quality_available=False))
    assert with_air['risk_score'] == no_air['risk_score']
    assert with_air['risk_level'] == no_air['risk_level']


def test_four_term_budget_and_formula_alignment_even_with_five_inputs():
    # 离线接口允许五项同时出现。四项之外不额外占用份额，同值按比例平分。
    for high, low, before, air in product((10, 34, 40), (-5, 5, 24, 27), (10, 26, 35), (50, 90, 230)):
        if high < low:
            continue
        layer = compute_layer1_weather_hazard(temp_c=33, tmax_c=high, tmin_c=low, rh_pct=70,
                                              prev_tmax_c=before, prev_tmin_c=5,
                                              aqi=air, pm25=12, air_quality_available=True)
        values = sorted(layer['components'].values(), reverse=True)
        assert len(values) == 5
        calculated = .65 * values[0] + .0875 * sum(values[:4]) + layer['synergy_bonus']
        assert layer['before_cap'] == pytest.approx(calculated)
        assert layer['H_t'] == pytest.approx(min(1., calculated))
        assert sum(layer['contributions_before_cap'].values()) == pytest.approx(calculated)


def test_hot_feels_and_missing_wind_do_not_impersonate_air_temperature():
    humid = sample(temperature=32, humidity=95, wind_speed=2, temperature_min=27, temperature_max=34)
    notice = heat_notice(humid)
    assert '气温 32°C' in notice and '无辐射体感约 41.' in notice
    assert '达到站内高温参考线' not in notice
    assert heat_notice(dict(humid, humidity=30)) is None
    absent = evaluate(dict(humid, wind_speed_unit=None), 0)
    assert '热指数' in absent['wind_note'] and '热指数' in absent['heat_notice']
    assert 'wind_speed' in absent['missing_fields'] and absent['status'] == 'degraded'
    assert evaluate(humid, 0)['wind_note'] is None


def test_raw_weather_score_controls_both_daily_and_weekly_thresholds():
    from services.forecast_service import ForecastService

    # 气温是唯一非零项，展示时舍入的一位小数不能决定档位。
    for raw, label in ((34.999, 'low'), (35.001, 'medium'), (54.999, 'medium'), (55.001, 'high')):
        high = 28. + 11. * raw / 73.75
        output = evaluate(sample(temperature=24, temperature_max=high), 0)
        assert output['risk_score'] == round(raw, 1)
        assert output['risk_level'] == label
    for raw, label in ((44.999, '低'), (45.001, '中'), (69.999, '中'), (70.001, '高')):
        high = 28. + 11. * raw / 73.75
        output = ForecastService()._composite_exposure_risk((20 + high) / 2, 20., None, temp_max=high)
        assert output['score'] == round(raw, 1)
        assert output['pre_clip_score'] == round(raw, 2)
        assert output['level'] == label
