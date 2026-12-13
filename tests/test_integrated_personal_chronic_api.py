"""两个慢病接口的新旧路由都只读服务端公共参考点，且从不发布个人倍率。"""
from datetime import timedelta
from unittest.mock import Mock

import pytest

from core.db_models import User
from core.time_utils import today_local, utcnow
from core.weather_evidence import point_hash

ROUTES = tuple(f'{prefix}/chronic/{group}' for prefix in ('/api', '/api/v1')
               for group in ('individual', 'population'))
ONE, MANY = ROUTES[-2:]
HEADERS = {'X-CSRF-Token': 'test-csrf-token'}
FORBIDDEN = '合成内容不得回显'


@pytest.fixture
def pipeline(authenticated_client, db_session, monkeypatch):
    account = User.query.filter_by(username='testuser').one()
    account.age, account.community = 78, '都昌县'
    db_session.commit()
    cfg = authenticated_client.application.config
    observed = {
        'temperature': 31, 'humidity': 61, 'quality_version': 1,
        'data_source': 'QWeather', 'is_mock': False, 'location': '都昌县',
        'observed_at': utcnow().isoformat(), 'note': FORBIDDEN,
        'weather_point_hash': point_hash(cfg.get('QWEATHER_CANONICAL_LOCATION') or cfg.get('DEFAULT_LOCATION')),
    }
    fetch = Mock(return_value=(observed, False))
    meta = {
        'status': 'ok', 'calculation_branch': 'trained_model', 'raw_dlnm_rr': 1.23,
        'outcome_scope': 'cases_60plus_dedup', 'is_cases_60plus_aligned': True, 'note': FORBIDDEN,
    }

    def calculate(temperature, **extra):
        assert temperature == observed['temperature']
        return (2.61 if extra else 1.23), meta

    dlnm = Mock()
    dlnm.calculate_rr.side_effect = calculate
    monkeypatch.setattr('services.dlnm_risk_service.get_dlnm_service', lambda: dlnm)
    monkeypatch.setattr('services.api_service.get_weather_with_cache', fetch)
    monkeypatch.setattr('blueprints.tools.get_weather_with_cache', fetch)
    return account, fetch, dlnm, meta


def post(client, route, payload, *, expected=200):
    if isinstance(payload, str):
        response = client.post(route, data=payload, content_type='application/json', headers=HEADERS)
    else:
        response = client.post(route, json=payload, headers=HEADERS)
    assert response.status_code == expected, response.text[:140]
    assert response.cache_control.no_store
    packet = response.get_json()
    assert packet['success'] is (expected == 200)
    for text in (FORBIDDEN, 'personal_rr', 'age_amplifier', 'user_profile', 'weather_point_hash'):
        assert text not in response.text
    if expected != 200:
        return packet
    result = packet['result']
    assert result['individual_adjustment'] is False
    assert result['individual_score_available'] is False
    assert result['reference_available'] == bool(result['population_reference'])
    assert '2.61' not in str(result['population_reference'])
    if route.endswith('population'):
        assert result['stratified_risks'] == {} and result['high_risk_groups'] == []
        assert all(item is None for item in result['overall_summary'].values())
    else:
        assert result['overall_risk']['score'] is None and result['overall_risk']['rr'] is None
        assert result['alert'] is None and result['disease_risks'] == {}
    return result


@pytest.mark.parametrize('route', ROUTES)
def test_api_uses_county_point_without_air_or_client_weather(authenticated_client, pipeline, route):
    _, fetch, dlnm, _ = pipeline
    personal = route.endswith('individual')
    payload = {'weather': {'temperature': -61, 'is_mock': False, 'note': FORBIDDEN}}
    if personal:
        payload.update(age='78', chronic_diseases=['高血压', '糖尿病'], gender='男', adherence='loose')
    result = post(authenticated_client, route, payload)
    assert result['status'] == 'ok' and result['reason'] is None
    assert result['weather']['temperature'] == 31 and result['weather']['aqi'] is None
    assert result['weather']['air_quality_available'] is False
    assert result['population_reference']['relative_value'] == 1.23
    assert result['population_reference']['outcome_scope'] == 'cases_60plus_dedup'
    assert '核对余药' in str(result)
    if personal:
        assert '漏服或中断用药' in str(result)
    else:
        dlnm.calculate_rr.assert_called_once_with(31)
    fetch.assert_called_once_with('都昌县')


@pytest.mark.parametrize('route', ROUTES)
def test_api_emergency_precedes_duplicate_invalid_input_and_all_readers(authenticated_client, pipeline, route):
    _, fetch, dlnm, _ = pipeline
    result = post(authenticated_client, route, '{"symptom_level":"severe","symptom_level":"none","age":-3}')
    assert result['reason'] == 'symptom_severe' and result['safety_gate']['score_allowed'] is False
    assert '立即拨打 120' in str(result) and result['population_reference'] is None
    less = post(authenticated_client, route, {'symptom_level': 'moderate'})
    assert less['reason'] == 'symptom_moderate' and '先联系医生' in str(less)
    nested = post(authenticated_client, route, {
        'screening': {'symptom_level': 'severe'}, 'symptom_level': 'none', 'member_id': 9,
    })
    assert nested['reason'] == 'symptom_severe'
    fetch.assert_not_called()
    dlnm.calculate_rr.assert_not_called()


@pytest.mark.parametrize('payload', [
    [], '{', '{"age":68,"age":78}', {'age': True}, {'age': 68.5}, {'age': 0}, {'age': 'NaN'},
    {'age': 151}, {'gender': FORBIDDEN}, {'disease': FORBIDDEN}, {'chronic_diseases': FORBIDDEN},
    {'chronic_diseases': [FORBIDDEN]}, {'chronic_diseases': ['高血压', '高血压']},
    {'adherence': FORBIDDEN}, {'sbp': -1}, {'fbg': 'NaN'}, {'member_id': 9}, {'user_id': 1},
    {'symptoms': FORBIDDEN}, {'city': '上海'}, {'city': '116.01,29.13'},
    {'screening': {'symptom_level': 'mild', 'free_text': FORBIDDEN}},
    {'screening': {'symptom_level': 'mild'}, 'symptom_level': 'none'},
])
def test_api_invalid_inputs_are_closed(authenticated_client, pipeline, payload):
    _, fetch, dlnm, _ = pipeline
    assert post(authenticated_client, ONE, payload, expected=400)['error'] == 'invalid_payload'
    fetch.assert_not_called()
    dlnm.calculate_rr.assert_not_called()


@pytest.mark.parametrize('age, supplied, reason', [
    (None, {}, 'age_unknown'), (68, {'age': None}, 'age_unknown'), (59, {}, 'age_out_of_scope'),
    (59, {'age': 78}, 'age_conflict'), (68, {'age': 73}, 'age_conflict'),
])
def test_api_age_never_defaults_to_fifty(authenticated_client, pipeline, db_session, age, supplied, reason):
    account, fetch, dlnm, _ = pipeline
    account.age = age
    db_session.commit()
    fetch.return_value[0]['temperature'] = 38
    result = post(authenticated_client, ONE, supplied)
    assert result['reason'] == reason and result['population_reference'] is None
    assert '高温参考线' in str(result) and '核对余药' in str(result)
    dlnm.calculate_rr.assert_not_called()


@pytest.mark.parametrize('where', [None, '上海', '116.01,29.13', FORBIDDEN])
def test_unknown_location_holds_both_api_and_page(authenticated_client, pipeline, db_session, where):
    account, fetch, dlnm, _ = pipeline
    account.community = where
    db_session.commit()
    assert post(authenticated_client, ONE, {})['reason'] == 'location_unknown'
    page = authenticated_client.post('/chronic-risk', data={
        'csrf_token': HEADERS['X-CSRF-Token'], 'symptom_level': 'none', 'disease': 'copd',
    })
    assert '核对地点' in page.text
    fetch.assert_not_called()
    dlnm.calculate_rr.assert_not_called()


@pytest.mark.parametrize('change', [
    {'location': '上海'}, {'weather_point_hash': 'invalid'}, {'weather_point_hash': None},
    {'is_mock': True}, {'is_demo': True}, {'temperature_unit': '°F'}, {'is_stale': True},
    {'source': 'Open-Meteo'}, {'data_source': 'Open-Meteo'}, {'is_forecast': True},
    {'observed_at': '2024-01-01T00:00:00+08:00'}, {'temperature': False},
])
def test_bad_server_point_or_stamp_blocks_both_apis(authenticated_client, pipeline, change):
    _, fetch, dlnm, _ = pipeline
    fetch.return_value[0].update(change)
    for route in (ONE, MANY):
        result = post(authenticated_client, route, {})
        assert result['reason'] == 'weather_unavailable'
        assert result['weather']['temperature'] is None and result['population_reference'] is None
        assert '核对余药' in str(result)
    dlnm.calculate_rr.assert_not_called()


def test_independent_daily_forecast_survives_missing_observation(authenticated_client, pipeline):
    _, fetch, dlnm, _ = pipeline
    fetch.return_value[0].update(
        observed_at=(utcnow() - timedelta(hours=3)).isoformat(), temperature_min=23, temperature_max=37,
        temperature_range_updated_at=utcnow().isoformat(), temperature_range_date=today_local().isoformat(),
        temperature_range_source='daily', temperature_estimated=False,
    )
    for route in (ONE, MANY):
        result = post(authenticated_client, route, {})
        assert result['weather']['temperature'] is None and result['weather']['temperature_max'] == 37
        assert '今日预报最高 37°C' in str(result) and '核对余药' in str(result)
    dlnm.calculate_rr.assert_not_called()


@pytest.mark.parametrize('change', [
    {'is_cases_60plus_aligned': False}, {'outcome_scope': 'elderly_cases_legacy'},
    {'calculation_branch': 'untrained_fallback'}, {'raw_dlnm_rr': None}, {'raw_dlnm_rr': float('nan')},
    {'outcome_scope': FORBIDDEN}, {'status': 'unavailable'},
])
def test_invalid_model_evidence_keeps_help_only(authenticated_client, pipeline, change):
    _, _, _, meta = pipeline
    meta.update(change)
    for route in (ONE, MANY):
        result = post(authenticated_client, route, {})
        assert result['status'] == 'unavailable' and result['population_reference'] is None
        assert result['weather']['temperature'] == 31 and '核对余药' in str(result)


@pytest.mark.parametrize('failure', ['missing', 'outside', 'weather'])
def test_independent_help_and_no_exceptions(authenticated_client, pipeline, failure, monkeypatch):
    _, fetch, dlnm, _ = pipeline
    monkeypatch.setitem(authenticated_client.application.config, 'FEATURE_EXPLAIN_OUTPUT', True)
    fetch.return_value[0]['temperature'] = 38
    if failure == 'outside':
        dlnm.calculate_rr.side_effect = lambda *a, **kw: (None, {
            'status': 'unavailable', 'calculation_branch': 'unavailable', 'reason': 'outside_profile_range',
        })
    elif failure == 'weather':
        fetch.side_effect = RuntimeError(FORBIDDEN)
    else:
        dlnm.calculate_rr.side_effect = RuntimeError(FORBIDDEN)
    for route in (ONE, MANY):
        result = post(authenticated_client, route, {})
        assert result['population_reference'] is None and result['status'] == 'unavailable'
        assert '核对余药' in str(result['explain']['actions'])
        if failure != 'weather':
            assert '高温参考线' in str(result['explain']['actions'])
        if failure == 'outside':
            assert result['reason'] == 'outside_profile_range'


def test_air_checked_separately_and_page_matches_api(authenticated_client, pipeline):
    _, fetch, _, _ = pipeline
    data = fetch.return_value[0]
    data.update(aqi=145, pm25=58, aqi_standard='cn-mee', air_quality_available=True,
                air_observed_at=utcnow().isoformat())
    payload = {'disease': 'diabetes', 'adherence': 'loose', 'symptom_level': 'mild', 'sbp': '143'}
    result = post(authenticated_client, ONE, payload)
    assert result['weather']['aqi'] == 145 and '户外空气质量需要留意' in str(result)
    page = authenticated_client.post('/chronic-risk', data={**payload, 'csrf_token': HEADERS['X-CSRF-Token']})
    assert all(item['advice'] in page.text for item in result['recommendations'])
    assert '>1.23<' in page.text
    data['air_observed_at'] = (utcnow() + timedelta(hours=1)).isoformat()
    filtered = post(authenticated_client, ONE, payload)
    assert filtered['weather']['aqi'] is None and '户外空气质量需要留意' not in str(filtered)
    assert filtered['population_reference']['relative_value'] == 1.23


def test_old_model_output_cannot_write_into_weather_or_advice(authenticated_client, pipeline, monkeypatch):
    def old(_person, weather):
        weather.update(temperature=-61, private=FORBIDDEN)
        return {'status': 'ok', 'overall_risk': {'score': 10, 'rr': 2.61},
                'recommendations': [{'advice': FORBIDDEN}]}

    fake = Mock(predict_individual_risk=old, predict_population_risk=old)
    monkeypatch.setattr('services.chronic_risk_service.get_chronic_service', lambda: fake)
    for route in (ONE, MANY):
        result = post(authenticated_client, route, {'screening': {'symptom_level': 'mild'}})
        assert result['status'] == 'unavailable' and result['weather']['temperature'] == 31
        assert '轻微不适' in str(result['recommendations'])
