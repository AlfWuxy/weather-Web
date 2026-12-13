"""只用合成输入核对个人行动分流、来源和时钟。不会触发网络、通知或问卷读取。"""
from datetime import datetime, timedelta, timezone
import json
import math
from zoneinfo import ZoneInfo

import pytest
from werkzeug.datastructures import MultiDict

from core import heat_inputs, weather
from core.db_models import Community
from core.normalization import build_hourly_weights
from services import health_risk_service as service
from services.chronic_risk_service import ChronicRiskService
from services.emergency_triage import screening_safety_gate
from services.health_risk_service import HealthRiskService


LOCAL = ZoneInfo('Asia/Shanghai')
NOW = datetime(2025, 8, 24, 7, 23, tzinfo=LOCAL)
PROFILE = {'age': 75, 'gender': '男', 'chronic_diseases': []}
ANSWERS = {
    'symptom_level': 'none', 'outdoor_exposure': 'low', 'hydration': 'good',
    'medication_adherence': 'good', 'sleep_quality': 'good',
}


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    # 使用同一世界时，避免时区或本机日期影响逐时测试。
    for module in (service, weather, heat_inputs):
        monkeypatch.setattr(module, 'utcnow', lambda: NOW.astimezone(timezone.utc))


def observation(**overrides):
    return {
        'data_source': 'QWeather', 'observed_at': NOW.isoformat(), 'quality_version': 1,
        'temperature': 24.0, 'temperature_min': 23.0, 'temperature_max': 31.0,
        'temperature_range_date': NOW.date().isoformat(), 'temperature_range_source': 'daily',
        'temperature_range_updated_at': NOW.isoformat(), 'temperature_estimated': False,
        'aqi_standard': 'cn-mee',
        'humidity': 75, 'pressure': 1006, 'wind_speed': 3.6, 'wind_speed_unit': 'km/h',
        'weather_condition': '多云',
        **overrides,
    }


def hours(start=None):
    # 第一条是今天 08 时，最后一条是明天 07 时。最热在下标 6，对应今天 14 时。
    start = start or NOW.replace(minute=0) + timedelta(hours=1)
    return [
        {'time': (start + timedelta(hours=i)).isoformat(), 'temperature': 38 if i == 6 else 22,
         'data_source': 'QWeather', 'update_time_kind': 'provider', 'update_time': NOW.isoformat()}
        for i in range(24)
    ]


def assess(payload, answers=ANSWERS, profile=PROFILE):
    return HealthRiskService().assess_personal_weather_health_risk(profile, payload, answers)


@pytest.mark.parametrize('code', ['moderate', 'severe'])
@pytest.mark.parametrize('weather_data', [None, {}, {'is_mock': True}, observation()])
def test_gate_before_weather_history_and_assessment(code, weather_data, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail('主动求助提示应先于档案和天气解析')

    monkeypatch.setattr(HealthRiskService, '_normalize_user_profile', unexpected)
    monkeypatch.setattr(HealthRiskService, '_parse_weather_strict', unexpected)
    # 重复值中可能含冲突和非法值。即使其他问题没答，仍必须优先看到行动信息。
    answers = MultiDict([('symptom_level', 'none'), ('symptom_level', 'unknown'),
                         ('symptom_level', f' {code.upper()} ')])
    out = assess(weather_data, answers, None)
    assert out['status'] == 'needs_attention'
    assert out['safety_gate'] == screening_safety_gate(answers)
    assert out['safety_gate']['code'] == f'symptom_{code}'
    assert out['safety_gate']['score_allowed'] is False
    assert '120' in out['explain']['actions'][0]
    assert '120' in out['recommendations'][0]['advice']
    assert out['risk_level'] == 'unavailable'
    assert all(out[key] is None for key in ('action_priority_score', 'final_score', 'risk_score', 'aps_score'))
    assert 'unknown' not in json.dumps(out)


def test_duplicate_form_reordered_values_prefer_highest_report():
    for values in (['severe', 'moderate'], ['moderate', 'severe'], ('none', 'severe')):
        assert screening_safety_gate({'symptom_level': values})['code'] == 'symptom_severe'
    for level in ('none', 'mild', None, 'other'):
        assert screening_safety_gate({'symptom_level': level}) is None


@pytest.mark.parametrize('answers', [
    {}, {'symptom_level': 'none'}, {**ANSWERS, 'symptom_level': 'unknown'},
    {**ANSWERS, 'outdoor_exposure': []}, MultiDict([*ANSWERS.items(), ('sleep_quality', 'good')]),
])
def test_incomplete_cannot_be_normalized_to_symptom_free(answers):
    result = assess(observation(), answers)
    assert result['status'] == 'unavailable' and result['reason'] == 'invalid_screening'
    assert result['risk_score'] is None


@pytest.mark.parametrize('age', [None, True, 0, -1, 65.8, '不确定', 999])
def test_missing_age_does_not_default_to_45(age):
    result = assess(observation(), profile={'age': age, 'med_supply_buffer_code': 'lt_7d'})
    assert result['reason'] == 'age_unknown' and result['risk_score'] is None
    assert result['layer3_vulnerability']['V_i'] is None
    assert 'SUPPLY_BUFFER_LT_7D' in {it['code'] for it in result['preparedness_checklist']['items']}


@pytest.mark.parametrize('bad', [
    None, {}, {'temperature': 25}, observation(observed_at=None), observation(is_forecast=True),
    observation(is_mock=True), observation(is_demo=True), observation(data_source='LocalFallback'),
    observation(temperature=True), observation(temperature=math.nan), observation(temperature=10 ** 520),
    observation(temperature_min=40), observation(observed_at=(NOW - timedelta(hours=3)).isoformat()),
])
def test_unverified_weather_never_claims_mild_or_suggests_window(bad):
    result = assess(bad)
    assert result['status'] == 'unavailable'
    assert result['risk_score'] is None
    window = result['preparedness_checklist']['outing_window']
    assert window['season_mode'] == 'unknown'
    assert not window['recommended_windows']
    assert all('今日温和' not in item['advice'] for item in result['recommendations'])


def test_community_not_required_and_high_temperature_is_not_lost():
    cold_morning = assess(observation())
    hot_later = assess(observation(temperature_max=37))
    assert hot_later['status'] == cold_morning['status'] == 'ok'
    assert hot_later['recommendations'][0]['category'] == '今天的高温'
    assert '回程' in hot_later['explain']['actions'][0]
    assert all(item['category'] != '今天的高温' for item in cold_morning['recommendations'])
    assert hot_later['community_context']['vulnerability_index'] is None
    assert hot_later['community_context']['cases_30d'] is None
    assert hot_later['community_context']['burden_score'] is None
    assert hot_later['community_context']['imputed'] is False
    assert hot_later['fusion_breakdown']['community_used_in_score'] is False
    assert hot_later['high_risk_probability'] is None
    assert hot_later['risk_interval']['low'] is None
    assert hot_later['impact_likelihood']['matrix_score'] is None
    assert len(hot_later['model_paths']) == 3
    assert not any('contribution' in row for row in hot_later['model_paths'])
    assert hot_later['score_role'] == 'exploratory_action_priority'


@pytest.mark.parametrize('corrupt', [
    {'air_observed_at': None},
    {'air_observed_at': (NOW - timedelta(minutes=180)).isoformat()},
    {'air_observed_at': (NOW + timedelta(days=1)).isoformat()},
    {'air_quality_available': False},
    {'aqi_estimated': True}, {'aqi': True}, {'pm25': None}, {'aqi': -1}, {'aqi': 600},
])
def test_unavailable_air_does_not_enter_assessment_ventilation_or_chronic(corrupt):
    live = {
        'aqi': 220, 'pm25': 90, 'air_quality_available': True, 'air_observed_at': NOW.isoformat()
    }
    result = assess(observation(**{**live, **corrupt}))
    plain = assess(observation())
    assert result['status'] == 'ok'
    assert result['risk_score'] == plain['risk_score']
    assert result['component_scores']['空气质量分量'] is None
    assert result['weather']['aqi'] is None
    assert 'air' not in result['layer1_weather_hazard']['components']
    assert result['ventilation_gate']['window_action'] == 'hold_no_blind_open'
    assert all(row.get('rule_id') != 'high_aqi' for row in result['triggered_rules'])
    observed = assess(observation(**live))
    assert observed['risk_score'] > result['risk_score']
    assert observed['component_scores']['空气质量分量'] > 0
    assert observed['ventilation_gate']['air_quality_available'] is True


def test_measured_wind_units_and_missing_units():
    reference = assess(observation(wind_speed=5, wind_speed_unit='m/s'))
    km = assess(observation(wind_speed=18))
    no_units = assess(observation(wind_speed=18, wind_speed_unit=None))
    inconsistent = assess(observation(wind_speed=18, wind_speed_ms=18))
    assert reference['weather']['wind_speed_ms'] == km['weather']['wind_speed_ms'] == 5
    assert km['layer1_weather_hazard'] == reference['layer1_weather_hazard']
    assert no_units['weather']['wind_speed_ms'] is None
    assert inconsistent['weather']['wind_speed_ms'] is None


def test_midnight_and_offsets_are_clock_hours_not_array_positions():
    series = hours()
    for item in series[::2]:
        stamp = datetime.fromisoformat(item['time'])
        item['time'] = stamp.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
    raw = observation(hourly_series=series[::-1], hourly_temps=[49] * 24)
    layer = assess(raw)['layer2_exposure_modulation']
    expected = [22] * 24
    expected[14] = 38
    assert layer['hourly_status'] == 'verified_hourly'
    assert layer['temperatures_by_hour'] == expected
    assert layer['hourly_times_by_hour'][14] == '2025-08-24T14:00:00+08:00'
    assert layer['hourly_times_by_hour'][6] == '2025-08-25T06:00:00+08:00'
    assert layer['hourly_weights'] == pytest.approx(build_hourly_weights(season='warm', hourly_temps=expected))
    assert HealthRiskService._extract_hourly_24_temps(raw) == expected
    assert HealthRiskService._extract_hourly_24_temps(observation(hourly_temps=expected)) is None


@pytest.mark.parametrize(('row', 'status'), [
    ({'time': '2025-08-24T13:00:00'}, 'hourly_invalid_time'),
    ({'time': '2025-08-24T14:30:00+08:00'}, 'hourly_invalid_time'),
    ({'time': '2025-08-24T07:00:00Z'}, 'hourly_invalid_time'),
    ({'time': '2025-08-25T11:00:00+08:00'}, 'hourly_gap'),
    ({'temperature': None}, 'hourly_invalid_temperature'),
    ({'temperature': False}, 'hourly_invalid_temperature'),
    ({'temperature': float('inf')}, 'hourly_invalid_temperature'),
    ({'temperature_unit': '°F'}, 'hourly_invalid_temperature'),
    ({'temp': 41}, 'hourly_invalid_temperature'),
    ({'fxTime': '2025-08-24T15:00:00+08:00'}, 'hourly_invalid_time'),
    ({'data_source': 'Open-Meteo'}, 'hourly_unverified'),
    ({'is_demo': True}, 'hourly_unverified'),
    ({'update_time_kind': None}, 'hourly_unknown_update_kind'),
    ({'update_time_kind': 'retrieved'}, 'hourly_unknown_update_kind'),
    ({'update_time': None}, 'hourly_not_fresh'),
    ({'update_time': '2025-08-24T07:12:00'}, 'hourly_not_fresh'),
    ({'update_time': '2025-08-24T07:24:00+08:00'}, 'hourly_not_fresh'),
    ({'update_time': '2025-08-24T05:22:59+08:00'}, 'hourly_not_fresh'),
    ({'update_time': '2025-08-24T07:22:00+08:00'}, 'hourly_mixed_updates'),
])
def test_hourly_time_gaps_or_bad_source_fall_back_to_labeled_baseline(row, status):
    series = hours()
    series[6].update(row)
    raw = observation(hourly_series=series, hourly_temps=[48] * 24)
    layer = assess(raw)['layer2_exposure_modulation']
    assert layer['hourly_status'] == status
    assert layer['temperatures_by_hour'] is None
    assert layer['hourly_times_by_hour'] is None
    assert layer['hourly_weights'] == pytest.approx(build_hourly_weights(season='warm'))


@pytest.mark.parametrize(('source', 'kind'), [('QWeather', 'provider'), ('Open-Meteo', 'retrieved')])
def test_hourly_current_clock_is_kept_but_previous_minutes_are_not_a_future_peak(source, kind):
    start = NOW.replace(minute=0)
    series = hours(start)
    series[0]['temperature'] = 48
    for row in series:
        row.update(data_source=source, update_time_kind=kind)
    series[2]['update_time'] = NOW.astimezone(timezone.utc).isoformat()
    result = assess(observation(data_source=source, hourly_series=series))
    layer = result['layer2_exposure_modulation']
    assert layer['hourly_status'] == 'verified_hourly'
    assert layer['hourly_update_time_kind'] == kind
    assert layer['temperatures_by_hour'][7] == 48
    assert layer['forward_peak'] == {'time': '2025-08-24T13:00:00+08:00', 'temperature': 38}
    assert '08月24日 13:00' in result['recommendations'][0]['advice']
    assert '48°C' not in result['recommendations'][0]['advice']


def test_yesterdays_and_unstamped_lists_are_not_a_forecast():
    for series, reason in [
        (hours(NOW.replace(minute=0) - timedelta(days=1)), 'hourly_outside_window'),
        (hours(NOW.replace(minute=0) + timedelta(hours=2)), 'hourly_outside_window'),
        (hours()[:23], 'hourly_incomplete'),
        (hours() + [hours()[0]], 'hourly_incomplete'),
    ]:
        layer = assess(observation(hourly_series=series))['layer2_exposure_modulation']
        assert layer['hourly_status'] == reason


def test_outdoor_duration_cannot_be_misread_as_work_intensity():
    short = assess(observation(), {**ANSWERS, 'outdoor_exposure': 'low'})
    long = assess(observation(), {**ANSWERS, 'outdoor_exposure': 'high'})
    assert short['risk_score'] == long['risk_score']
    for result in [short, long]:
        layer = result['layer2_exposure_modulation']
        assert layer['outdoor_duration_used_as_intensity'] is False
        assert layer['sleep_basis'] == 'single_self_report'
    assert long['layer2_exposure_modulation']['self_reported_outdoor_duration'] == 'high'
    assert any(row['category'] == '长时间在户外' for row in long['recommendations'])
    assert not any(row['category'] == '长时间在户外' for row in short['recommendations'])


def test_duration_never_overrides_self_report(monkeypatch):
    from services import agriculture_workbench

    plain = assess(observation(), profile={**PROFILE, 'user_id': 101})
    def summary(user_id):
        assert user_id == 101
        return {
            'enabled': True, 'source': 'owned_plan_summary', 'exposure_mode': 'planned_work_duration',
            'planned_work_minutes': 120, 'agri_intensity_code': 'moderate',
        }

    monkeypatch.setattr(agriculture_workbench, 'extract_closed_agricultural_exposure_summary', summary)
    with_work = assess(observation(), profile={**PROFILE, 'user_id': 101})
    assert with_work['risk_score'] == plain['risk_score']
    assert with_work['layer2_exposure_modulation'] == plain['layer2_exposure_modulation']
    assert any('120 分钟' in r['advice'] for r in with_work['recommendations'])


def test_community_read_only_verified_aggregate(db_session, app):
    db_session.add(Community(name='测试社区', population=1200, elderly_ratio=0.18,
                             chronic_disease_ratio=0.20, vulnerability_index=58, risk_level='中'))
    db_session.commit()
    profile = {**PROFILE, 'community': '测试社区'}
    without = assess(observation(), profile=profile)
    assert without['status'] == 'ok'
    assert without['community_context']['vulnerability_index'] is None
    assert without['community_context']['population_available'] is False
    app.extensions['community_profile_summary'] = lambda name, today: {
        'community': name, 'scope': 'residents', 'population': 1200,
        'as_of': '2024-12-31', 'available_at': '2025-01-31T10:00:00+08:00',
        'verified': True, 'indicators': None,
    }
    assert without['community_context']['burden_score'] is None
    packet = {
        'community': '测试社区', 'population': 1200, 'scope': 'community_visits',
        'first_date': '2025-07-25', 'last_date': '2025-08-23',
        'available_at': (NOW - timedelta(minutes=1)).isoformat(),
        'complete_days': 30, 'visits': 6, 'deduplicated': True, 'verified': True,
    }
    def read(name, start, end):
        assert name == packet['community']
        assert start.isoformat() == '2025-07-25'
        assert end.isoformat() == '2025-08-23'
        return packet

    app.extensions['community_visit_summary'] = read
    result = assess(observation(), profile=profile)
    context = result['community_context']
    assert context['burden_available'] is True and context['cases_30d'] == 6
    assert context['burden_per_1000'] == 5.0
    assert result['risk_score'] == without['risk_score']

    for delta in (
        {'visits': True}, {'visits': -3}, {'population': 1201}, {'complete_days': 29},
        {'verified': False}, {'deduplicated': False}, {'available_at': '2025-08-24T07:22:00'},
        {'available_at': (NOW + timedelta(minutes=1)).isoformat()}, {'scope': 'other'},
        {'first_date': '2025-07-24'}, {'notes': 'not-a-closed-code'},
    ):
        app.extensions['community_visit_summary'] = lambda *args: {**packet, **delta}
        held = assess(observation(), profile=profile)
        assert held['risk_score'] == without['risk_score']
        assert held['community_context']['burden_available'] is False
        assert held['community_context']['cases_30d'] is None
        assert held['community_context']['burden_score'] is None
        assert 'not-a-closed-code' not in json.dumps(held)


@pytest.mark.parametrize('temp', [35.0, 38.0, -6.0])
def test_curve_outside_range_can_still_prepare(temp):
    weather_data = observation(temperature=temp, temperature_min=temp - 1, temperature_max=temp + 1)
    individual = assess(weather_data)
    assert individual['status'] == 'ok'
    assert individual['chronic_reference_status'] == 'unavailable'
    assert individual['weather']['temperature'] == temp
    assert individual['recommendations']
    assert individual['disease_risks'] == {}
    chronic = ChronicRiskService().predict_individual_risk(PROFILE, weather_data)
    assert chronic['reason'] == 'outside_profile_range'
    assert chronic['overall_risk']['rr'] is None and chronic['overall_risk']['score'] is None
    assert chronic['alert'] is None
    assert any(item['rule_id'] == 'check_trip_weather' for item in chronic['recommendations'])
    population = ChronicRiskService().predict_population_risk({}, weather_data)
    assert population['status'] == 'unavailable'
    assert population['overall_summary']['high_risk_count'] is None
    assert population['overall_summary']['highest_rr'] is None
