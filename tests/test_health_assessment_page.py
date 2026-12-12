# -*- coding: utf-8 -*-
import json

import pytest

from core.db_models import Community, HealthRiskAssessment, MedicalRecord, User
from core.time_utils import utcnow
from utils.parsers import safe_json_loads


def _qweather_payload():
    from core.constants import DEFAULT_CITY_LABEL
    from core.time_utils import today_local
    from services.weather_service import WeatherService

    stamp = utcnow().isoformat()
    return {
        'location': DEFAULT_CITY_LABEL, 'weather_point_hash': WeatherService().weather_point_hash(DEFAULT_CITY_LABEL),
        'temperature_range_source': 'daily', 'temperature_range_date': today_local().isoformat(),
        'observed_at': stamp, 'temperature_range_updated_at': stamp, 'wind_speed_unit': 'm/s',
        'aqi_standard': 'cn-mee', 'air_observed_at': stamp, 'air_quality_available': True,
        'temperature': 31,
        'temperature_max': 34,
        'temperature_min': 26,
        'humidity': 68,
        'pressure': 1006,
        'weather_condition': '多云',
        'wind_speed': 2.5,
        'pm25': 38,
        'aqi': 62,
        'data_source': 'QWeather',
        'is_mock': False,
        'is_demo': False,
    }


def _verified_summary(community, start, end):
    """只用于跑通四条路径的合成汇总，真实应用默认没有此来源。"""
    from datetime import datetime, timedelta
    from core.heat_inputs import LOCAL
    recorded = datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=LOCAL)
    return {
        'community': community, 'population': 1200, 'scope': 'community_visits',
        'first_date': start.isoformat(), 'last_date': end.isoformat(),
        'complete_days': 30, 'deduplicated': True, 'verified': True,
        'available_at': recorded.isoformat(), 'visits': 1,
    }


def _enable_summary(monkeypatch):
    from flask import current_app
    monkeypatch.setitem(current_app.extensions, 'community_visit_summary', _verified_summary)


def _seed_health_assessment_user(db_session):
    db_session.add(Community(
        name='测试社区',
        population=1200,
        elderly_ratio=0.34,
        chronic_disease_ratio=0.16,
        vulnerability_index=58.0,
        risk_level='中'
    ))
    user = User.query.filter_by(username='testuser').first()
    user.age = 72
    user.gender = '男'
    user.community = '测试社区'
    user.has_chronic_disease = True
    user.chronic_diseases = json.dumps(['高血压', '慢性支气管炎'], ensure_ascii=False)
    db_session.add(MedicalRecord(
        patient_name='测试病例',
        visit_time=utcnow(),
        community='测试社区'
    ))
    db_session.commit()


def test_health_assessment_page_has_screening_controls(authenticated_client, db_session):
    _seed_health_assessment_user(db_session)

    response = authenticated_client.get('/health-assessment')
    assert response.status_code == 200

    html = response.get_data(as_text=True)
    assert '健康风险评估' in html
    assert '即时状态筛查' in html
    assert 'name="outdoor_exposure"' in html
    assert 'name="symptom_level"' in html
    assert 'name="hydration"' in html
    assert 'name="medication_adherence"' in html
    assert 'name="sleep_quality"' in html
    assert 'type="radio" name="outdoor_exposure"' in html
    assert 'class="assess-choice"' in html
    assert 'btn-outline-secondary assess-choice' not in html
    assert 'function syncGroup(name)' in html
    assert "style.background = 'var(--yl-orange-500)'" not in html


class _TrainedFixture:
    """只测路径组合，不从磁盘加载参数或病历。"""
    model_trained = True

    def calculate_rr(self, temperature, disease_type=None, age=None, lag_temperatures=None):
        assert lag_temperatures is None and temperature == 31 and age == 72
        return 1.08, {'calculation_branch': 'trained_model', 'raw_dlnm_rr': 1.08}


def test_health_assessment_post_persists_academic_payload(
    authenticated_client,
    db_session,
    monkeypatch
):
    _seed_health_assessment_user(db_session)
    _enable_summary(monkeypatch)
    monkeypatch.setattr(
        'services.user.profile_service.get_weather_with_cache',
        lambda _location: (_qweather_payload(), False)
    )
    monkeypatch.setattr('services.dlnm_risk_service.get_dlnm_service', _TrainedFixture)

    response = authenticated_client.post(
        '/health-assessment',
        data={
            'outdoor_exposure': 'high',
            'symptom_level': 'mild',
            'hydration': 'poor',
            'medication_adherence': 'partial',
            'sleep_quality': 'poor',
            'csrf_token': 'test-csrf-token'
        },
        follow_redirects=True
    )

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert '最新评估结果' in html
    assert '评估依据' in html
    assert '少算一项，档位会变吗' in html
    assert '去掉天气与自评' in html and '无法复核当时' not in html
    assert '多云' in html and '温度 31' in html
    assert '发生可能性' not in html and '综合位置' not in html

    assessment = HealthRiskAssessment.query.order_by(HealthRiskAssessment.id.desc()).first()
    assert assessment is not None
    assert assessment.risk_score is not None
    assert assessment.risk_level in ['低风险', '中风险', '高风险']

    explain_payload = safe_json_loads(assessment.explain, {})
    assert 'academic_profile' in explain_payload

    academic = explain_payload['academic_profile']
    assert 'risk_interval' in academic
    assert academic['risk_interval']['high'] is None
    assert set(academic['risk_probabilities'].values()) == {None}
    assert academic['high_risk_probability'] is None
    assert academic['probability_status'] == 'disabled_uncalibrated'
    assert len(academic['path_sensitivity']['scenarios']) == 4
    assert 'cap_semantics' in academic
    assert 'impact_likelihood' in academic
    assert 'model_paths' in academic
    assert len(academic['model_paths']) == 4
    assert 'fusion_breakdown' in academic
    assert abs(
        sum(path['contribution'] for path in academic['model_paths'])
        - academic['fusion_breakdown']['final_score']
    ) <= 0.2
    assert academic['impact_likelihood']['matrix_score'] is None
    assert academic['impact_likelihood']['impact_score'] is None
    assert academic['impact_likelihood']['likelihood_score'] is None
    assert 'component_scores' in academic
    assert 'community_context' in academic
    community_context = academic['community_context']
    assert community_context['community'] == '测试社区'
    assert community_context['source'] == 'community_table'
    assert community_context['vulnerability_source'] == 'community_table'
    assert community_context['vulnerability_index'] == 58.0
    assert 'cases_30d' not in community_context and 'burden_score' not in community_context
    assert community_context['burden_available'] is True
    assert 'burden_per_1000' not in community_context
    assert community_context['imputed'] is False
    assert '所在社区的参考情况' in html
    assert '社区资料' in html
    assert '社区脆弱性' in html
    assert '1 条' not in html and '0.833 条 / 千人' not in html
    assert '仅作社区背景参考' in html and 'QWeather' in html
    assert 'weather_point_hash' not in assessment.weather_condition
    assert len(assessment.weather_condition) <= 100
    assert json.loads(assessment.weather_condition) == {'temperature': 31, 'humidity': 68}
    assert 'weather_point_hash' not in assessment.explain
    assert '路径 C' not in html
    assert '代理值' not in html
    assert 'methodology' in academic
    assert len(academic['methodology']) >= 4

    disease_risks = safe_json_loads(assessment.disease_risks, {})
    assert isinstance(disease_risks, dict)


@pytest.mark.parametrize(
    'weather_data',
    [
        {
            'temperature': 37,
            'humidity': 70,
            'data_source': 'Demo',
            'is_demo': True,
        },
        {
            'temperature': 30,
            'humidity': 70,
            'data_source': 'Mock',
            'is_mock': True,
        },
        {
            'temperature': 30,
            'humidity': 70,
            'data_source': 'LocalFallback',
        },
        {
            'temperature': None,
            'humidity': 70,
            'data_source': 'QWeather',
        },
    ],
    ids=['demo', 'mock', 'non-qweather', 'missing-temperature']
)
def test_health_assessment_post_waits_for_real_weather_without_side_effects(
    authenticated_client,
    db_session,
    app,
    monkeypatch,
    weather_data
):
    _seed_health_assessment_user(db_session)
    app.config['FEATURE_NOTIFICATIONS'] = True
    monkeypatch.setattr(
        'services.user.profile_service.get_weather_with_cache',
        lambda _location: (weather_data, False)
    )

    def unexpected_assessment(*_args, **_kwargs):
        raise AssertionError('无效天气不应进入评估服务')

    def unexpected_notification(*_args, **_kwargs):
        raise AssertionError('无效天气不应发送通知')

    monkeypatch.setattr(
        'services.health_risk_service.HealthRiskService.assess_personal_weather_health_risk',
        unexpected_assessment
    )
    monkeypatch.setattr(
        'services.user.profile_service.create_notification',
        unexpected_notification
    )

    response = authenticated_client.post(
        '/health-assessment',
        data={
            'outdoor_exposure': 'medium',
            'symptom_level': 'none',
            'hydration': 'normal',
            'medication_adherence': 'good',
            'sleep_quality': 'good',
            'csrf_token': 'test-csrf-token'
        },
        follow_redirects=True
    )

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert '天气正在更新，本次评估暂未完成' in html
    assert '未保存记录' not in html
    assert HealthRiskAssessment.query.count() == 0


def test_community_context_never_fills_in_default_vi_or_burden(db_session):
    from services.health_risk_service import HealthRiskService

    db_session.add(Community(
        name='人口缺失社区',
        population=None,
        elderly_ratio=0.25,
        chronic_disease_ratio=0.12,
        vulnerability_index=None,
        risk_level=None
    ))
    db_session.commit()

    service = HealthRiskService()
    missing_community = service._build_community_context('')
    assert missing_community['source'] == 'user_profile_missing'
    assert missing_community['vulnerability_source'] == 'missing'
    assert missing_community['burden_available'] is False
    assert missing_community['vulnerability_index'] is None
    assert missing_community['burden_score'] is None
    assert missing_community['imputed_fields'] == []

    missing_population = service._build_community_context('人口缺失社区')
    assert missing_population['source'] == 'community_table'
    assert missing_population['vulnerability_source'] == 'missing'
    assert missing_population['vulnerability_index'] is None
    assert missing_population['population_available'] is False
    assert missing_population['population_source'] == 'missing'
    assert 'cases_30d' not in missing_population
    assert missing_population['burden_available'] is False
    assert missing_population['burden_score'] is None
    assert missing_population['burden_source'] == 'unavailable_missing_population'
    assert set(missing_population['missing_fields']) == {
        'population',
        'vulnerability_index',
        'burden_score'
    }
    assert any('每千人负担无法计算' in item for item in missing_population['warnings'])


def test_legacy_assessment_without_matrix_does_not_render_false_low_bucket(
    authenticated_client,
    db_session
):
    _seed_health_assessment_user(db_session)
    user = User.query.filter_by(username='testuser').first()
    db_session.add(HealthRiskAssessment(
        user_id=user.id,
        assessment_date=utcnow(),
        weather_condition=json.dumps({'temperature': 30}, ensure_ascii=False),
        risk_score=52,
        risk_level='中风险',
        disease_risks='{}',
        recommendations='[]',
        explain=json.dumps({'academic_profile': {}}, ensure_ascii=False),
    ))
    db_session.commit()

    response = authenticated_client.get('/health-assessment')

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert '这条历史记录没有完整的评估依据' in html
    assert '发生可能性' not in html
    assert '综合位置' not in html
    assert '影响程度：<strong>' not in html


_COMPLETE = {
    'symptom_level': 'mild', 'outdoor_exposure': 'high', 'hydration': 'poor',
    'sleep_quality': 'poor', 'medication_adherence': 'partial',
}


@pytest.mark.parametrize('changes,reason,visible', [
    ({'humidity': None}, '天气正在更新', '今日预报最高 39°C'),
    ({'observed_at': '2026-02-30'}, '天气正在更新', '今日预报最高 39°C'),
    ({'air_observed_at': None}, '空气质量', '今日预报最高 39°C'),
    ({'aqi_standard': 'cn-mee-1h'}, '空气质量', '今日预报最高 39°C'),
    ({'aqi_estimated': True}, '空气质量', '今日预报最高 39°C'),
    ({'aqi': 501}, '空气质量', '今日预报最高 39°C'),
    ({'air_quality_available': 1}, '空气质量', '今日预报最高 39°C'),
    ({'wind_speed_unit': 'km/h'}, '风速或单位', '今日预报最高 39°C'),
    ({'wind_speed': True}, '风速或单位', '今日预报最高 39°C'),
    ({'weather_point_hash': 'f' * 64}, '天气正在更新', None),
    ({'location': '外地'}, '天气正在更新', None),
    ({'is_demo': True}, '天气正在更新', None),
])
def test_partial_assessment_keeps_only_verified_guidance(
    changes, reason, visible, authenticated_client, db_session, app, monkeypatch,
):
    _seed_health_assessment_user(db_session)
    app.config['FEATURE_NOTIFICATIONS'] = True
    weather = dict(_qweather_payload(), temperature_max=39)
    weather.update(changes)
    monkeypatch.setattr('services.user.profile_service.get_weather_with_cache', lambda _: (weather, False))

    def deny(*_args, **_kwargs):
        pytest.fail('资料不足时不能运行模型或创建通知')
    monkeypatch.setattr('services.user.profile_service.create_notification', deny)
    monkeypatch.setattr('services.health_risk_service.HealthRiskService.assess_personal_weather_health_risk', deny)
    r = authenticated_client.post('/health-assessment', data=dict(
        _COMPLETE, csrf_token='test-csrf-token', age='53', name='自由文本不回显',
    ))
    text = r.get_data(as_text=True)
    assert r.status_code == 200 and r.cache_control.private and r.cache_control.no_store
    assert reason in text and '今天可以先做什么' in text and '漏服后先问医生或药师' in text
    assert '家人陪同' in text and '有饮水限制' in text and '不适' in text
    assert '自由文本不回显' not in text and '最新评估结果' not in text
    assert '低风险' not in text and '高风险' not in text and 'value="poor" class="assess-opt" checked' in text
    if visible:
        assert visible in text and '都昌县参考点' in text
    else:
        assert '39°C' not in text and '都昌县参考点' not in text
    assert HealthRiskAssessment.query.count() == 0


@pytest.mark.parametrize('updates', [
    {'age': None}, {'age': True}, {'age': 151}, {'age': -1}, {'gender': '未知'}, {'community': ''},
    {'has_chronic_disease': None}, {'chronic_diseases': None}, {'chronic_diseases': 'bad'},
    {'has_chronic_disease': False}, {'chronic_diseases': ['自由文本']},
    {'chronic_diseases': ['高血压', '高血压']}, {'chronic_diseases': [None]},
])
def test_no_proxy_profile_for_valid_screening(updates):
    from services.health_risk_service import HealthRiskService
    p = dict(age=72, gender='女', has_chronic_disease=True, chronic_diseases=['高血压'], community='测试社区')
    p.update(updates)
    result = HealthRiskService().assess_personal_weather_health_risk(p, {}, _COMPLETE)
    assert result == {'status': 'unavailable', 'reason': 'profile', 'risk_score': None, 'risk_level': None}


@pytest.mark.parametrize('kind,reason', [
    ('no_age', '个人资料不全'), ('no_diseases', '个人资料不全'),
    ('no_vi', '社区资料不足'), ('no_pop', '社区资料不足'), ('bad_vi', '社区资料不足'),
    ('untrained', '可靠的模型结果'), ('fallback', '可靠的模型结果'),
    ('bad_score', '可靠的模型结果'), ('missing_score', '可靠的模型结果'),
    ('disease_fallback', '可靠的模型结果'),
])
def test_incomplete_paths_never_lower_the_result(
    kind, reason, authenticated_client, db_session, app, monkeypatch,
):
    from types import SimpleNamespace

    _seed_health_assessment_user(db_session)
    _enable_summary(monkeypatch)
    app.config['FEATURE_NOTIFICATIONS'] = True
    weather = dict(_qweather_payload(), temperature_max=39, temperature_lags=[58, 59, 60])
    monkeypatch.setattr('services.user.profile_service.get_weather_with_cache', lambda _: (weather, False))
    monkeypatch.setattr('services.user.profile_service.create_notification',
                        lambda *_args, **_kw: pytest.fail('不完整路径不得创建通知'))
    model = _TrainedFixture()
    if kind == 'untrained':
        model.model_trained = False
    elif kind == 'fallback':
        model.calculate_rr = lambda *_args, **_kw: (1.08, {'calculation_branch': 'untrained_fallback'})
    monkeypatch.setattr('services.dlnm_risk_service.get_dlnm_service', lambda: model)
    if kind in ('bad_score', 'missing_score', 'disease_fallback'):
        disease = {'dlnm_calculation_branch': 'trained_model', 'risk_score': 15}
        if kind == 'disease_fallback':
            disease['dlnm_calculation_branch'] = 'untrained_fallback'
        bad = {'overall_risk': {'score': 15}, 'disease_risks': {'general': disease}}
        if kind == 'bad_score':
            bad['overall_risk']['score'] = float('nan')
        if kind == 'missing_score':
            bad.pop('overall_risk')
        monkeypatch.setattr('services.chronic_risk_service.get_chronic_service',
                            lambda: SimpleNamespace(predict_individual_risk=lambda *_: bad))
    community = Community.query.filter_by(name='测试社区').one()
    who = User.query.filter_by(username='testuser').one()
    if kind == 'no_age':
        who.age = None
    elif kind == 'no_diseases':
        who.chronic_diseases = None
    elif kind == 'no_vi':
        community.vulnerability_index = None
    elif kind == 'bad_vi':
        community.vulnerability_index = 103
    elif kind == 'no_pop':
        community.population = None
    db_session.commit()
    r = authenticated_client.post('/health-assessment', data=dict(_COMPLETE, csrf_token='test-csrf-token'))
    body = r.get_data(as_text=True)
    assert r.status_code == 200 and reason in body and '今日预报最高 39°C' in body
    assert '低风险' not in body and HealthRiskAssessment.query.count() == 0
    assert who.age == (None if kind == 'no_age' else 72)


def test_local_form_labels_keep_the_same_gender_and_medical_history_meaning():
    from services.assessment_guidance import checked_profile, complete_assessment

    profile = dict(age=72, gender='男', community='测试社区', has_chronic_disease=False, chronic_diseases=None)
    assert checked_profile(profile) == checked_profile(dict(profile, gender='男性', chronic_diseases='[]'))
    assert checked_profile(dict(profile, gender='女性'))['gender'] == '女'
    assert checked_profile(dict(profile, chronic_diseases='malformed')) is None
    base = dict(status='complete', risk_score=40, risk_level='中风险')
    assert complete_assessment(base)
    for bad in [{'status': None}, {'risk_score': float('nan')}, {'risk_score': True},
                {'risk_score': 39.9}, {'risk_level': '高风险'}]:
        assert not complete_assessment({**base, **bad})


@pytest.mark.parametrize('patch', [
    None, {'population': 1201}, {'community': '其他'}, {'scope': 'county_visits'}, {'complete_days': 29},
    {'complete_days': 30.0}, {'deduplicated': False}, {'verified': 1}, {'visits': -1}, {'visits': True},
    {'available_at': '2099-04-04T00:00:00+08:00'}, {'first_date': '2025-01-01'},
    {'last_date': '2025-01-30'}, {'extra': '禁止透传'},
])
def test_visit_summary_rejects_incomplete_or_mismatched_coverage(
    patch, authenticated_client, db_session, monkeypatch, app
):
    from services.health_risk_service import HealthRiskService

    _seed_health_assessment_user(db_session)
    if patch is not None:
        def reader(name, start, end):
            return dict(_verified_summary(name, start, end), **patch)
        monkeypatch.setitem(app.extensions, 'community_visit_summary', reader)
    monkeypatch.setattr('services.user.profile_service.get_weather_with_cache',
                        lambda _: (_qweather_payload(), False))
    monkeypatch.setattr('services.dlnm_risk_service.get_dlnm_service',
                        lambda: pytest.fail('社区资料未核实，不进入模型'))
    assert HealthRiskService()._community_recent_burden('测试社区', 1200)['score'] is None
    response = authenticated_client.post('/health-assessment', data=dict(_COMPLETE, csrf_token='test-csrf-token'))
    assert '社区资料不足' in response.get_data(as_text=True)
    assert HealthRiskAssessment.query.count() == 0


def test_confirmed_zero_is_distinct_from_a_missing_month(app, monkeypatch):
    from datetime import datetime, timezone
    from services.health_risk_service import HealthRiskService

    now = datetime(2026, 3, 1, 16, 0, tzinfo=timezone.utc)
    monkeypatch.setattr('services.health_risk_service.utcnow', lambda: now)

    def reader(name, start, end):
        assert (start.isoformat(), end.isoformat()) == ('2026-01-31', '2026-03-01')
        return dict(_verified_summary(name, start, end), visits=0, available_at=now.isoformat())

    with app.app_context():
        assert HealthRiskService._community_recent_burden('测试社区', 1200)['score'] is None
        monkeypatch.setitem(app.extensions, 'community_visit_summary', reader)
        assert HealthRiskService._community_recent_burden('测试社区', 1200)['score'] == 0.0
