"""慢病工具只使用合成账号、实况和替身。防止缺值输入及人群曲线冒充个人结论。"""
from datetime import timedelta
from unittest.mock import Mock

import pytest
from flask import url_for
from werkzeug.datastructures import MultiDict

from core.db_models import User
from core.time_utils import utcnow
from core.weather_evidence import point_hash
from services.chronic_risk_service import ChronicRiskService

ROUTE = '/chronic-risk'
FORM = {'symptom_level': 'none', 'csrf_token': 'test-csrf-token', 'disease': 'chd', 'adherence': 'loose'}
ROW = {
    'raw_dlnm_rr': 1.32, 'dlnm_calculation_branch': 'trained_model',
    'outcome_scope': 'cases_60plus', 'is_cases_60plus_aligned': True,
}


@pytest.fixture
def isolated(authenticated_client, db_session, monkeypatch):
    owner = User.query.filter_by(username='testuser').one()
    owner.age, owner.community = 69, '都昌县'
    db_session.commit()
    cfg = authenticated_client.application.config
    weather = Mock(return_value=({
        'is_mock': False, 'location': '都昌县',
        'weather_point_hash': point_hash(cfg.get('QWEATHER_CANONICAL_LOCATION') or cfg.get('DEFAULT_LOCATION')),
        'data_source': 'QWeather', 'temperature': 38, 'observed_at': utcnow().isoformat(),
        'quality_version': 1, 'humidity': 61,
    }, False))
    model = Mock(return_value=ChronicRiskService())
    monkeypatch.setattr('blueprints.tools.get_weather_with_cache', weather)
    monkeypatch.setattr('blueprints.tools.get_chronic_service', model)
    return owner, weather, model


def post(client, data):
    response = client.post(ROUTE, data=data)
    assert response.status_code == 200
    assert response.cache_control.no_store
    assert '综合风险评分' not in response.text
    assert 'Personal RR' not in response.text
    assert '不应回显的测试内容' not in response.text
    return response.text


@pytest.mark.parametrize('levels, message', [
    (['moderate'], '身体不适，请先联系医生'),
    (['severe'], '明显不适，请先寻求医疗帮助'),
    (['moderate', 'severe', 'none'], '明显不适，请先寻求医疗帮助'),
])
def test_chronic_gate_even_if_rest_missing_or_malformed(authenticated_client, isolated, levels, message):
    _, weather, model = isolated
    fields = MultiDict([('symptom_level', level) for level in levels] + [
        ('csrf_token', FORM['csrf_token']), ('symptoms', '不应回显的测试内容'), ('sbp', 'nan'),
    ])
    body = post(authenticated_client, fields)
    assert message in body and 'href="tel:120"' in body and '网站没有代你呼救' in body
    assert 'id="chronic-summary"' not in body and 'id="chronic-form"' not in body
    weather.assert_not_called()
    model.assert_not_called()


@pytest.mark.parametrize('override', [
    {'disease': ''}, {'disease': 'other'}, {'disease': ['copd', 'diabetes']},
    {'symptom_level': ''}, {'symptom_level': ['none', 'none']},
    {'adherence': 'other'}, {'symptoms': '不应回显的测试内容'}, {'member_id': '91'},
    {'sbp': '不应回显的测试内容'}, {'sbp': 'NaN'}, {'sbp': '999'}, {'fbg': '6e0'},
    {'fbg': '1'}, {'fbg': '1.2.3'}, {'fbg': ['6', '9']},
])
def test_chronic_form_no_invented_defaults(authenticated_client, isolated, override):
    _, weather, model = isolated
    body = post(authenticated_client, {**FORM, **override})
    assert 'id="chronic-form"' in body and 'role="alert"' in body
    assert '今天先核对这些事' not in body
    weather.assert_not_called()
    model.assert_not_called()


@pytest.mark.parametrize('change, expected', [
    ({'age': None}, '核对年龄'), ({'age': 59}, '只覆盖 60 岁及以上人群'),
    ({'community': None}, '核对地点'), ({'community': '不应回显的测试内容'}, '核对地点'),
])
def test_no_substitute_age_or_location(authenticated_client, isolated, db_session, change, expected):
    owner, weather, model = isolated
    for key, value in change.items():
        setattr(owner, key, value)
    db_session.commit()
    body = post(authenticated_client, FORM)
    assert expected in body and '漏服或中断用药' in body and '核对余药' in body
    assert '了解历史人群曲线' not in body
    if 'community' in change:
        weather.assert_not_called()
    else:
        assert '实况 38°C' in body
    if change.get('age') != 59:
        with authenticated_client.application.test_request_context():
            assert f'href="{url_for("user.profile")}"' in body
    model.assert_not_called()


@pytest.mark.parametrize('change', ['absent', 'forecast', 'mock', 'expired', 'unknown_source', 'raised'])
def test_chronic_no_weather_preserves_care(authenticated_client, isolated, change):
    _, weather, model = isolated
    data = dict(weather.return_value[0])
    if change == 'raised':
        weather.side_effect = RuntimeError('不应回显的测试内容')
    else:
        data.update({
            'absent': {}, 'forecast': {'is_forecast': True}, 'mock': {'is_mock': True},
            'expired': {'observed_at': (utcnow() - timedelta(hours=3)).isoformat()},
            'unknown_source': {'data_source': '不应回显的测试内容'},
        }[change])
        weather.return_value = (None if change == 'absent' else data, False)
    body = post(authenticated_client, {**FORM, 'fbg': '6.1', 'symptom_level': 'mild'})
    assert '轻微不适' in body and '核对测量时间和单位' in body
    assert '暂时无法核对实况' in body and '漏服或中断用药' in body and '核对余药' in body
    assert '实况 38°C' not in body and '了解历史人群曲线' not in body
    model.assert_not_called()


@pytest.mark.parametrize('change', ['exception', 'none', 'bad_status', 'legacy', 'untrained',
                                     'different', 'missing', 'invalid', 'flag', 'bool', 'zero'])
def test_chronic_unverified_curve_cannot_supply_individual_advice(authenticated_client, isolated, change):
    _, _, model = isolated
    row = {**ROW, **{
        'legacy': {'outcome_scope': 'elderly_cases_legacy'},
        'untrained': {'dlnm_calculation_branch': 'untrained_fallback'},
        'flag': {'is_cases_60plus_aligned': 1}, 'invalid': {'raw_dlnm_rr': float('nan')},
        'bool': {'raw_dlnm_rr': True}, 'zero': {'raw_dlnm_rr': 0},
    }.get(change, {})}
    if change == 'missing':
        del row['outcome_scope']
    rows = {'general': row}
    if change == 'different':
        rows['respiratory'] = {**row, 'raw_dlnm_rr': 2.12}
    model.return_value = Mock()
    if change == 'exception':
        model.side_effect = RuntimeError('不应回显的测试内容')
    else:
        model.return_value.predict_individual_risk.return_value = None if change == 'none' else {
            'status': 'unavailable' if change == 'bad_status' else 'ok', 'disease_risks': rows,
            'recommendations': ['不应回显的测试内容'], 'overall_risk': {'score': 97},
        }
    body = post(authenticated_client, FORM)
    assert '实况 38°C' in body and '高温参考线' in body
    assert '没有可核对的历史人群曲线' in body and '核对余药' in body
    assert '了解历史人群曲线' not in body


def test_outside_curve_keeps_independent_input_and_verified_links(authenticated_client, isolated):
    _, _, model = isolated
    body = post(authenticated_client, FORM)
    model.assert_called_once_with()
    assert '超出历史曲线覆盖的范围' in body and '高温参考线' in body
    assert '空气质量暂未核实' in body and '核对余药' in body
    with authenticated_client.application.test_request_context():
        for endpoint in ('user.health_assessment', 'health.family_members', 'tools.chronic_risk'):
            assert f'href="{url_for(endpoint)}"' in body


@pytest.mark.parametrize('disease', ['hypertension', 'chd', 'copd', 'diabetes'])
def test_mild_weather_with_no_medication_always_has_a_checklist(authenticated_client, isolated, disease):
    _, weather, model = isolated
    weather.return_value[0]['temperature'] = 21
    model.return_value = Mock()
    model.return_value.predict_individual_risk.return_value = {
        'status': 'ok', 'disease_risks': {'general': ROW, 'respiratory': dict(ROW)},
    }
    body = post(authenticated_client, {**FORM, 'disease': disease, 'adherence': 'not_applicable'})
    assert '实况只反映观测时刻' in body and '实况 21°C' in body
    assert '核对余药' not in body and '漏服或中断用药' not in body
    assert '了解历史人群曲线' in body and '>1.32<' in body


def test_guest_cannot_generate_current_guidance(authenticated_client, isolated, monkeypatch):
    _, weather, model = isolated
    monkeypatch.setattr('blueprints.tools._guest_demo_flag', lambda: True)
    assert '登录正式账号' in post(authenticated_client, FORM)
    assert '网站没有代你呼救' in post(authenticated_client, {**FORM, 'symptom_level': 'severe'})
    weather.assert_not_called()
    model.assert_not_called()


@pytest.mark.parametrize('age', [None, 0, -1, '未知', 69.5, True, 151])
def test_chronic_service_no_age_means_no_population_model(age, monkeypatch):
    factory = Mock()
    monkeypatch.setattr('services.dlnm_risk_service.get_dlnm_service', factory)
    result = ChronicRiskService().predict_individual_risk(
        {'age': age, 'chronic_diseases': ['高血压']}, {'temperature': 38}
    )
    assert result['status'] == 'unavailable' and result['reason'] == 'age_unknown'
    assert result['user_profile']['age'] is None and result['overall_risk']['score'] is None
    assert {x['rule_id'] for x in result['recommendations']} == {'check_trip_weather', 'check_medication_plan'}
    factory.assert_not_called()


def test_chronic_curve_alignment_passes_through_without_daily_min_becoming_tonight(monkeypatch):
    def trained(*args, **kwargs):
        return 2.02, {
            'status': 'ok', 'calculation_branch': 'trained_model',
            'raw_dlnm_rr': 1.32, 'outcome_scope': 'cases_60plus_dedup', 'is_cases_60plus_aligned': True,
        }

    monkeypatch.setattr('services.dlnm_risk_service.get_dlnm_service', lambda: Mock(calculate_rr=trained))
    result = ChronicRiskService().predict_individual_risk(
        {'age': 70, 'chronic_diseases': ['高血压']},
        {'temperature': 29, 'temperature_min': 25, 'temperature_range_source': 'daily'},
    )
    row = next(iter(result['disease_risks'].values()))
    assert row['is_cases_60plus_aligned'] and row['outcome_scope'] == 'cases_60plus_dedup'
    assert row['raw_dlnm_rr'] == 1.32 and row['personal_rr'] > 1.32
    assert '预计夜间最低温度为' not in str(result['recommendations'])
    assert '风险显著增加' not in str(result['recommendations'])
