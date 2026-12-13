# -*- coding: utf-8 -*-
import json

import pytest

from core.db_models import Community, HealthRiskAssessment, User
from core.time_utils import today_local, utcnow
from utils.parsers import safe_json_loads


@pytest.fixture(autouse=True)
def no_optional_calls(monkeypatch):
    """所有页面测试都用合成资料，不写站内通知，不补取网络预报。"""
    monkeypatch.setattr('core.weather.with_care_hours', lambda data: data, raising=False)
    monkeypatch.setattr('services.user.profile_service.create_notification', lambda *_a, **_kw: None)


def _qweather_payload():
    return {
        'temperature': 31,
        'temperature_max': 34,
        'temperature_min': 26,
        'temperature_range_source': 'daily', 'temperature_range_date': today_local().isoformat(),
        'temperature_range_updated_at': utcnow().isoformat(), 'temperature_estimated': False,
        'aqi_standard': 'cn-mee', 'wind_speed_unit': 'm/s',
        'humidity': 68,
        'pressure': 1006,
        'weather_condition': '多云',
        'wind_speed': 2.5,
        'pm25': 38,
        'aqi': 62,
        'air_quality_available': True,
        'observed_at': utcnow().isoformat(),
        'air_observed_at': utcnow().isoformat(),
        'quality_version': 1,
        'data_source': 'QWeather',
        'is_mock': False,
        'is_demo': False,
    }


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
    assert 'class="btn btn-outline-secondary assess-choice"' in html
    assert 'function syncGroup(name)' in html
    assert "style.background = 'var(--yl-orange-500)'" not in html


def test_health_assessment_post_persists_academic_payload(
    authenticated_client,
    db_session,
    monkeypatch
):
    _seed_health_assessment_user(db_session)
    monkeypatch.setattr(
        'services.user.profile_service.get_weather_with_cache',
        lambda _location: (_qweather_payload(), False)
    )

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
    assert '今天出门前，先核对这些事' in html
    assert '评估依据' in html
    assert '探索性行动优先级评分' in html
    assert '尚未按个人健康结局校准' in html
    assert '风险分布' not in html
    assert '如不适持续或加重' in html

    assessment = HealthRiskAssessment.query.order_by(HealthRiskAssessment.id.desc()).first()
    assert assessment is not None
    assert assessment.risk_score is not None
    assert assessment.risk_level in ['低风险', '中风险', '高风险']

    explain_payload = safe_json_loads(assessment.explain, {})
    assert 'academic_profile' in explain_payload

    academic = explain_payload['academic_profile']
    assert academic['subject'] == 'self'
    assert academic['probability_status'] == 'uncalibrated'
    assert 'risk_interval' not in academic
    assert 'risk_probabilities' not in academic
    assert 'impact_likelihood' not in academic
    assert 'cap_semantics' in academic
    assert len(academic['model_paths']) == 3
    assert all('contribution' not in item for item in academic['model_paths'])
    assert academic['fusion_breakdown']['action_priority_score'] == assessment.risk_score
    assert academic['fusion_breakdown']['community_used_in_score'] is False
    assert academic['fusion_breakdown']['med_prep_used_in_score'] is False
    assert len(assessment.weather_condition) <= 100
    assert 'component_scores' in academic
    assert 'community_context' in academic
    community_context = academic['community_context']
    assert community_context['community'] == '测试社区'
    assert community_context['source'] == 'community_table'
    assert community_context['vulnerability_source'] == 'missing'
    assert community_context['vulnerability_index'] is None
    assert community_context['population'] is None
    assert community_context['cases_30d'] is None
    assert community_context['burden_available'] is False
    assert community_context['burden_per_1000'] is None
    assert community_context['imputed'] is False
    assert '所在社区的参考情况' in html
    assert '社区资料' in html
    assert '社区脆弱性' in html
    assert '完整就诊汇总待核实' in html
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


def test_community_context_keeps_missing_vi_and_unavailable_burden(db_session):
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
    assert missing_community['cases_30d'] is None
    assert missing_community['burden_per_1000'] is None
    assert missing_community['imputed_fields'] == []
    assert missing_community['vulnerability_index'] is None

    missing_population = service._build_community_context('人口缺失社区')
    assert missing_population['source'] == 'community_table'
    assert missing_population['vulnerability_source'] == 'missing'
    assert missing_population['vulnerability_index'] is None
    assert missing_population['population_available'] is False
    assert missing_population['population_source'] == 'missing'
    assert missing_population['cases_30d'] is None
    assert missing_population['burden_available'] is False
    assert missing_population['burden_per_1000'] is None
    assert missing_population['burden_source'] == 'unavailable_missing_population'
    assert missing_population['imputed_fields'] == []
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
    assert '本人上次评估' in html
    assert '综合位置' not in html
    assert '发生可能性：<strong>' not in html
    assert 'id="assessment-result"' not in html
    assert '影响程度：<strong>low</strong>' not in html
