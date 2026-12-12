"""以封闭的合成选择验证不适提示与评分的优先顺序。"""
from datetime import datetime, timedelta, timezone
from itertools import product
import json
from types import SimpleNamespace

import pytest
from werkzeug.datastructures import MultiDict

from core.db_models import HealthRiskAssessment, User
from core.time_utils import utcnow
from services.assessment_inputs import OPTIONS, check_screening
from services.health_risk_service import HealthRiskService
from services.user.profile_service import _assessment_stamp

NORMAL = {key: choices[0] for key, choices in OPTIONS.items()}
ENDPOINT = '/health-assessment'


def old_record(session, delta=timedelta(minutes=1)):
    record = HealthRiskAssessment(
        user_id=User.query.filter_by(username='testuser').first().id,
        assessment_date=utcnow() - delta,
        weather_condition='{}', risk_score=12, risk_level='低风险',
        disease_risks='{}',
        recommendations=json.dumps([{'advice': '旧建议测试'}]),
        explain=json.dumps({'explain': {'actions': ['上次建议测试']}}),
    )
    session.add(record)
    session.commit()
    return record


def test_all_screening_choices_and_extra_fields():
    states = {'care_first': 0, 'complete': 0}
    for row in product(*OPTIONS.values()):
        data = dict(zip(OPTIONS, row), ignored='ignore')
        outcome = check_screening(data)
        states[outcome.status] += 1
        if data['symptom_level'] in ('moderate', 'severe'):
            assert outcome.status == 'care_first'
            assert outcome.answers is None
        else:
            assert outcome.status == 'complete'
            assert outcome.answers == {k: data[k] for k in OPTIONS}
    assert states == {'care_first': 216, 'complete': 216}


@pytest.mark.parametrize('key', list(OPTIONS))
def test_no_silent_default_or_duplicate(key):
    minimal = {k: v for k, v in NORMAL.items() if k != key}
    for raw in [None, {}, minimal, dict(NORMAL, **{key: 'other'}),
                dict(NORMAL, **{key: [NORMAL[key]]}), MultiDict([*NORMAL.items(), (key, NORMAL[key])])]:
        assert check_screening(raw).status == 'incomplete'
        value = HealthRiskService().assess_personal_weather_health_risk(None, None, raw)
        assert value == {'status': 'incomplete', 'risk_score': None, 'risk_level': None}


@pytest.mark.parametrize('values', [['severe'], ['moderate'], ['none', 'severe'], [' MODERATE ', 'none']])
def test_priority_even_with_missing_answers_and_recent_low(
    values, authenticated_client, db_session, monkeypatch, app
):
    old_record(db_session)
    app.config['FEATURE_NOTIFICATIONS'] = True

    def block(*_args, **_kwargs):
        pytest.fail('应在读取位置、天气、旧建议、保存记录或创建通知前分流')

    raw = MultiDict([('symptom_level', val) for val in values])
    assert HealthRiskService().assess_personal_weather_health_risk(None, None, raw) == {
        'status': 'care_first', 'risk_score': None, 'risk_level': None,
    }
    raw.add('csrf_token', 'test-csrf-token')
    for key in ('ensure_user_location_valid', 'get_weather_with_cache', 'create_notification',
                'get_guest_assessment', 'save_guest_assessment', '_assessment_stamp'):
        monkeypatch.setattr('services.user.profile_service.' + key, block)
    response = authenticated_client.post(ENDPOINT, data=raw)
    assert response.status_code == 200
    assert response.cache_control.private and response.cache_control.no_store
    assert 'Cookie' in response.vary
    body = response.get_data(as_text=True)
    assert '先处理身体不适' in body and 'href="tel:120"' in body
    assert '这次没有评分' in body and '网页没有代你' in body
    assert all(x not in body for x in ('旧建议测试', 'assessmentRecord', 'assessForm', '最新评估结果'))
    assert HealthRiskAssessment.query.count() == 1


def test_timestamp_is_local_and_uncertain_times_stay_unknown(monkeypatch):
    dt = datetime(2026, 3, 4, 16, 1, 0, tzinfo=timezone.utc)
    monkeypatch.setattr('services.user.profile_service.utcnow', lambda: dt)
    for when in [dt, dt.replace(tzinfo=None), dt.astimezone(timezone(timedelta(hours=-7)))]:
        assert _assessment_stamp(SimpleNamespace(assessment_date=when)) == '2026-03-05 00:01'
    for when in (None, 'text', dt + timedelta(seconds=1), datetime.max):
        assert _assessment_stamp(SimpleNamespace(assessment_date=when)) is None


def test_previous_record_only_under_dated_summary(authenticated_client, db_session):
    record = old_record(db_session)
    stamp = _assessment_stamp(record)
    response = authenticated_client.get(ENDPOINT)
    assert response.cache_control.private and response.cache_control.no_store
    body = response.get_data(as_text=True)
    assert '查看 ' + stamp + '（北京时间）保存的评估' in body
    assert '旧建议测试' in body.split('<details id="assessmentRecord">')[1].split('</details>')[0]
    assert 'class="d-none assess-opt"' not in body


@pytest.mark.parametrize('reason', ['weather', 'incomplete', 'failure'])
def test_stopped_attempt_does_not_show_an_old_result(
    reason, authenticated_client, db_session, monkeypatch
):
    old_record(db_session)

    def weather(*_args):
        if reason == 'failure':
            raise RuntimeError('天气读取中断')
        if reason == 'incomplete':
            pytest.fail('未填写症状时不应获取天气')
        return None, False

    monkeypatch.setattr('services.user.profile_service.get_weather_with_cache', weather)
    data = dict(NORMAL, csrf_token='test-csrf-token')
    if reason == 'incomplete':
        data['symptom_level'] = 'invalid_entry'
    result = authenticated_client.post(ENDPOINT, data=data)
    text = result.get_data(as_text=True)
    assert result.status_code == 200 and 'href="tel:120"' in text
    assert '旧建议测试' not in text and 'invalid_entry' not in text and '最新评估结果' not in text
    assert HealthRiskAssessment.query.count() == 1
