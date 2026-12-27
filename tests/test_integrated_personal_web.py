"""本人评估、家档授权、时间与缺资料的合成端到端回归。"""
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from werkzeug.datastructures import MultiDict

from core.db_models import FamilyMember, FamilyMemberProfile, HealthRiskAssessment, User
from core.time_utils import utcnow

CSRF = 'test-csrf-token'
SELF = '/health-assessment'
ANSWERS = {
    'symptom_level': 'none', 'outdoor_exposure': 'low', 'hydration': 'normal',
    'medication_adherence': 'not_applicable', 'sleep_quality': 'good', 'csrf_token': CSRF,
}
PREP = {
    'med_supply_buffer_code': 'lt_7d', 'med_storage_env_code': 'uncooled_high_heat',
    'med_climate_review_code': 'pending_review',
}


@pytest.fixture
def sources(monkeypatch, app):
    # 任何取数、通知或农业调用都必须可数且不联网。
    app.config['FEATURE_NOTIFICATIONS'] = True
    readers = {}
    for key, dotted, value in (
        ('weather', 'services.user.profile_service.get_weather_with_cache', (None, None)),
        ('family', 'blueprints.health.get_weather_with_cache', (None, None)),
        ('hours', 'core.weather.with_care_hours', {}),
        ('agriculture', 'services.agriculture_workbench.extract_closed_agricultural_exposure_summary', {}),
        ('alert', 'services.user.profile_service.create_notification', None),
    ):
        readers[key] = Mock(return_value=value)
        monkeypatch.setattr(dotted, readers[key])
    return readers


@pytest.fixture
def owner(authenticated_client, db_session):
    user = User.query.filter_by(username='testuser').one()
    user.age, user.community = 69, '都昌县'
    db_session.commit()
    return user


def observation(**updates):
    return {
        'data_source': 'QWeather', 'temperature': 29.0, 'observed_at': utcnow().isoformat(),
        'wind_speed': 3.6, 'wind_speed_unit': 'km/h', 'humidity': 65,
        'quality_version': 1, 'unsafe_unstructured': '排除模拟自由字段',
        **updates,
    }


def other_user(db_session):
    other = User(username='qa_other', role='user')
    other.set_password('testpass')
    db_session.add(other)
    db_session.flush()
    return other


def member(db_session, user_id, **profile):
    person = FamilyMember(name='合成对象', user_id=user_id, age=73, gender='女性')
    db_session.add(person)
    db_session.flush()
    db_session.add(FamilyMemberProfile(member_id=person.id, **profile))
    db_session.commit()
    return person


def stored(user_id, dt=None):
    return HealthRiskAssessment(
        user_id=user_id, assessment_date=dt or utcnow(), weather_condition='{}', risk_level='低风险',
        risk_score=13.5, disease_risks='{}', recommendations='["旧记录不应重现"]', explain='{}',
    )


@pytest.mark.parametrize(('levels', 'title'), [
    (['severe'], '明显不适，请先寻求医疗帮助'),
    (['moderate'], '身体不适，请先联系医生'),
    (['unknown', 'severe', 'moderate'], '明显不适，请先寻求医疗帮助'),
    (['none', 'moderate'], '身体不适，请先联系医生'),
])
def test_gate_beats_missing_forms_stale_history_and_weather(
    authenticated_client, owner, db_session, sources, levels, title,
):
    db_session.add(stored(owner.id))
    db_session.commit()
    form = MultiDict([('symptom_level', s) for s in levels] + [
        ('csrf_token', CSRF), ('member_id', '123'), ('med_storage_env_code', '应丢弃的自由文本'),
    ])
    response = authenticated_client.post(SELF, data=form)
    assert response.status_code == 200
    html = response.text
    assert 'id="safety-result"' in html and title in html
    assert 'href="tel:120"' in html and '网站没有代你呼救' in html
    assert '应丢弃的自由文本' not in html
    assert '旧记录不应重现' not in html and 'id="assessment-history"' not in html
    assert 'id="assessment-result"' not in html and 'id="assessForm"' not in html
    assert 'no-store' in response.headers['Cache-Control']
    assert HealthRiskAssessment.query.count() == 1
    for call in sources.values():
        call.assert_not_called()


@pytest.mark.parametrize('extra', [
    {'user_id': '2026'}, {'member_id': '77'}, {'medication_class_codes': 'MED_RAAS'},
    {'med_storage_env_code': ['cool_shaded', 'ac_room']}, {'med_supply_buffer_code': '应丢弃的自由文本'},
    {'symptom_level': ['none', 'mild']},
])
def test_unapproved_subject_or_conflicting_choices_are_rejected(authenticated_client, owner, sources, extra):
    result = authenticated_client.post(SELF, data={**ANSWERS, **extra})
    assert '请核对这次填写的内容' in result.text
    assert '应丢弃的自由文本' not in result.text
    assert HealthRiskAssessment.query.count() == 0
    for call in sources.values():
        call.assert_not_called()


@pytest.mark.parametrize('error', ['no-data', 'exception', 'unknown-age', 'demo', 'stale'])
def test_no_weather_and_no_age_retain_plain_preparation(
    authenticated_client, owner, db_session, sources, error,
):
    if error == 'unknown-age':
        owner.age = None
        db_session.commit()
    elif error == 'exception':
        sources['weather'].side_effect = TimeoutError('不应回显的错误')
    elif error == 'demo':
        sources['weather'].return_value = observation(is_mock=True), None
    elif error == 'stale':
        sources['weather'].return_value = observation(observed_at=(utcnow() - timedelta(hours=4)).isoformat()), None
    form = {**ANSWERS, **PREP, 'symptom_level': 'mild', 'medication_adherence': 'partial'}
    html = authenticated_client.post(SELF, data=form).text
    assert '这次暂不评分' in html and '不应回显的错误' not in html
    for phrase in ['取药时间', '存放处可能过热', '复核', '如有漏服', '如不适持续或加重']:
        assert phrase in html
    assert 'id="assessment-evidence"' not in html
    assert HealthRiskAssessment.query.count() == 0
    if error == 'unknown-age':
        sources['weather'].assert_not_called()
        assert '前往个人设置' in html
    for key in ('hours', 'alert', 'agriculture'):
        sources[key].assert_not_called()


def test_valid_self_uses_verified_id_only_and_hourly_failure_is_optional(
    authenticated_client, owner, db_session, sources,
):
    member(db_session, owner.id, medication_class_codes='["MED_INSULIN"]', **PREP)
    sources['weather'].return_value = observation(), None
    sources['hours'].side_effect = TimeoutError('不可见异常')
    sources['agriculture'].return_value = {
        'enabled': True, 'source': 'owned_plan_summary', 'exposure_mode': 'planned_work_duration',
        'planned_work_minutes': 120.0, 'agri_intensity_code': 'heavy',
    }
    response = authenticated_client.post(SELF, data=ANSWERS, follow_redirects=True)
    page = response.text
    assert '今天出门前' in page and '120 分钟' in page
    assert '存放处可能过热' not in page and '胰岛素' not in page
    assert '没有完整的逐时资料' in page and '不可见异常' not in page
    sources['hours'].assert_called_once()
    sources['agriculture'].assert_called_once_with(user_id=owner.id)
    record = HealthRiskAssessment.query.one()
    data = json.loads(record.explain)['academic_profile']
    assert record.user_id == owner.id
    assert data['subject'] == 'self' and data['screening']['outdoor_exposure'] == 'low'
    assert data['weather']['aqi'] is None and data['weather']['wind_speed_ms'] == 1
    assert data['hourly_status'] == 'hourly_incomplete'
    assert '排除模拟自由字段' not in (record.weather_condition + record.explain + record.recommendations)
    again = authenticated_client.get(SELF).text
    assert '本人上次评估' in again and 'id="assessment-result"' not in again
    assert '120 分钟' not in again and 'id="assessment-evidence"' not in again


def test_hourly_enabled_and_timed_actions_are_anchored_in_shanghai(authenticated_client, owner, sources):
    now = utcnow().astimezone(ZoneInfo('Asia/Shanghai'))
    start = now.replace(minute=0, second=0, microsecond=0)
    rows = [
        {'data_source': 'QWeather', 'update_time_kind': 'provider', 'update_time': now.isoformat(),
         'time': (start + timedelta(hours=i)).isoformat(), 'temperature': 38 if i == 5 else 27}
        for i in range(24)
    ]
    sources['weather'].return_value = observation(), None
    sources['hours'].return_value = {'hourly_series': rows, 'temperature': 56}
    response = authenticated_client.post(SELF, data=ANSWERS, follow_redirects=True)
    assert (start + timedelta(hours=5)).strftime('%m月%d日 %H:%M') in response.text
    assert '预报更新于' in response.text
    profile = json.loads(HealthRiskAssessment.query.one().explain)['academic_profile']
    assert profile['hourly_status'] == 'verified_hourly'
    assert profile['weather']['temperature'] == 29
    assert 'hourly_series' not in profile['weather']


def test_legacy_history_converts_utc_date_and_never_displays_other_user(
    authenticated_client, owner, db_session, sources,
):
    other = other_user(db_session)
    db_session.add(stored(other.id))
    db_session.add(stored(owner.id, datetime(2025, 8, 30, 21, 4, tzinfo=timezone.utc)))
    db_session.commit()
    html = authenticated_client.get(SELF + f'?user_id={other.id}').text
    assert '本人上次评估 · 2025-08-31 05:04' in html
    assert '旧记录不应重现' not in html
    assert 'id="assessment-result"' not in html
    for call in sources.values():
        call.assert_not_called()


def test_guest_choices_do_not_persist_in_session_or_use_someone_elses_age(client, db_session, sources):
    client.get('/guest')
    with client.session_transaction() as sess:
        sess['_csrf_token'] = CSRF
        sess['guest_assessment'] = {'recommendations': ['旧记录不应重现']}
    page = client.post(SELF, data={**ANSWERS, **PREP})
    assert '游客模式下可先核对' in page.text and '取药时间' in page.text
    assert '旧记录不应重现' not in page.text
    with client.session_transaction() as sess:
        assert 'guest_assessment' not in sess and '_recent_self_assessment' not in sess
        assert 'lt_7d' not in str(dict(sess))
    assert HealthRiskAssessment.query.count() == 0
    for call in sources.values():
        call.assert_not_called()


def test_family_details_are_owner_only_and_weather_independent(authenticated_client, owner, db_session, sources):
    other = other_user(db_session)
    hidden = member(db_session, other.id, medication_class_codes='["MED_RAAS"]')
    own = member(
        db_session, owner.id, medication_class_codes='["MED_INSULIN"]', medications='不要回显历史药名',
        alert_enabled=False, **PREP,
    )
    own.age = None
    db_session.commit()
    path = f'/family-members/{hidden.id}'
    for suffix in ('', '/edit'):
        assert authenticated_client.get(path + suffix).status_code == 404
    assert authenticated_client.post(path + '/edit', data={'csrf_token': CSRF}).status_code == 404
    sources['family'].assert_not_called()
    sources['family'].side_effect = TimeoutError('不应回显的错误')
    page = authenticated_client.get(f'/family-members/{own.id}')
    assert page.status_code == 200
    body = page.text
    assert '胰岛素' in body and 'ACEI/ARB' not in body
    assert '不要回显历史药名' not in body and '不应回显的错误' not in body
    assert '年龄待核对' in body and '阈值检查已暂停' in body
    assert '曾填余药不足 7 天' in body and '存放处可能过热' in body
    listing = authenticated_client.get('/family-members?risk_level=unknown').text
    assert '年龄待核对' in listing and '#medication-checklist' in listing
    assert 'None岁' not in listing
    sources['hours'].assert_not_called()


def test_family_form_rejects_bad_codes_without_echo_or_overwriting_previous(
    authenticated_client, owner, db_session, sources,
):
    person = member(db_session, owner.id, medication_class_codes='["MED_RAAS"]', medications='历史补充记录')
    route = f'/family-members/{person.id}/edit'
    for invalid in (
        {'medication_class_codes': ['NONE', 'MED_NSAID']},
        {'medication_class_codes': '应丢弃的自由文本'},
        {'medications': '应丢弃的自由文本'},
        {'med_climate_review_code': ['unknown', 'pending_review']},
    ):
        result = authenticated_client.post(route, data={'csrf_token': CSRF, 'name': '禁止改动', **invalid},
                                           follow_redirects=True)
        assert '应丢弃的自由文本' not in result.text
        db_session.refresh(person)
        assert person.name == '合成对象'
        assert json.loads(FamilyMemberProfile.query.filter_by(member_id=person.id).one().medication_class_codes) == ['MED_RAAS']
    result = authenticated_client.post(route, data={
        'csrf_token': CSRF, 'name': '合成对象', 'age': '73', 'medication_class_codes': 'NONE', **PREP,
    })
    assert result.status_code == 302
    db_session.refresh(person)
    assert json.loads(FamilyMemberProfile.query.filter_by(member_id=person.id).one().medication_class_codes) == ['NONE']
    assert FamilyMemberProfile.query.filter_by(member_id=person.id).one().medications == '历史补充记录'


@pytest.mark.parametrize('layer,key', [
    ('compute_layer2_exposure_modulation', 'E_tilde'),
    ('compute_layer3_vulnerability', 'V_i'),
])
def test_partial_component_keeps_hot_weather_and_stops_new_score(
    authenticated_client, owner, db_session, sources, monkeypatch, layer, key,
):
    from services import health_risk_service

    original = getattr(health_risk_service, layer)

    def missing(*args, **kwargs):
        return dict(original(*args, **kwargs), **{key: None})

    monkeypatch.setattr(health_risk_service, layer, missing)
    sources['weather'].return_value = observation(temperature=36), None
    page = authenticated_client.post(SELF, data=ANSWERS, follow_redirects=True)
    assert page.status_code == 200
    assert '本次评估的资料不完整' in page.text and '现在气温 36°C' in page.text
    assert 'id="assessment-evidence"' not in page.text
    assert HealthRiskAssessment.query.count() == 0
