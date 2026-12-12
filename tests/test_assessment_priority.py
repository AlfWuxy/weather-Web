"""以封闭的合成选择验证不适提示与评分的优先顺序。"""
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from itertools import product
import json
from types import SimpleNamespace

import pytest
from werkzeug.datastructures import MultiDict

from core.db_models import HealthRiskAssessment, User
from core.time_utils import today_local, utcnow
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
    for key in ('get_weather_with_cache', 'create_notification',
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


@pytest.mark.parametrize('path', ['/dashboard', '/elder-mode'])
@pytest.mark.parametrize('status', ['low', 'high', 'unknown', 'no_weather'])
def test_current_checklist_never_recycles_a_dated_assessment(
    authenticated_client, db_session, monkeypatch, path, status
):
    from core.db_models import MedicationReminder, WeatherData
    from services.user import dashboard_service as srv

    old_record(db_session, delta=timedelta(days=110))
    user = User.query.filter_by(username='testuser').first()
    user.has_chronic_disease = True
    reminder = MedicationReminder(
        user_id=user.id, medicine_name='合成提示项', weather_triggers='{"high_temp": 22}',
        is_active=True, last_notified_at=None,
    )
    db_session.add(reminder)
    saved = WeatherData(
        date=today_local(), location='都昌', temperature=32, temperature_min=23,
        temperature_max=36, weather_condition='上一时次天气', humidity=85, is_extreme=False,
    )
    db_session.add(saved)
    db_session.commit()

    now = dict(observed_at=utcnow().isoformat(), temperature_range_date=today_local().isoformat(),
               temperature_range_updated_at=utcnow().isoformat(), temperature_range_source='daily',
               temperature='24', temperature_max=37, temperature_min=22, humidity=70, aqi=40,
               weather_condition='合成新时次', data_source='QWeather')
    monkeypatch.setattr(srv, 'ensure_user_location_valid', lambda: '都昌')
    monkeypatch.setattr(srv, 'get_weather_with_cache',
                        lambda *_: (None if status == 'no_weather' else now, True))
    monkeypatch.setattr(srv, 'verified_heat_window', lambda *_a, **_k: 1)
    monkeypatch.setattr(srv, '_dashboard_forecast_days', lambda *_a, **_k: [])
    monkeypatch.setattr('services.weather_service.WeatherService.identify_extreme_weather',
                        lambda *_a: dict(conditions=[], is_extreme=False))
    monkeypatch.setattr(srv.HeatActionService, 'calculate_heat_risk', lambda *_a, **_k: {
        'risk_level': status, 'risk_score': {'low': 0., 'high': 61., 'unknown': None}.get(status),
        'consecutive_hot_days': 1, 'heat_index': 24., 'night_min': 22.,
    })
    response = authenticated_client.get(path)
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert '上次建议测试' not in body and '旧建议测试' not in body and '上一时次天气' not in body
    assert '今天风险较低' not in body and '可以按平常来' not in body and '合成提示项' not in body
    if status == 'no_weather':
        assert '天气更新中' in body and '合成新时次' not in body
    else:
        assert '合成新时次' in body and '请核对去程、返程和接送安排' in body
    if status == 'unknown':
        assert '热环境分数待核实' in body or '热环境参考为暂不可用' in body
        assert '规律补水' not in body
    if status == 'high':
        assert '尽量待在阴凉通风处' in body and '安排每日确认' in body
    if status == 'low':
        assert '回程' in body and '先看返程时段' in body and '规律补水' not in body
    db_session.refresh(reminder)
    db_session.refresh(saved)
    assert reminder.last_notified_at is None
    assert saved.temperature == 32 and saved.weather_condition == '上一时次天气'


@pytest.mark.parametrize('changes', [
    {'humidity': True}, {'humidity': -1}, {'humidity': 101},
    {'temperature_max': 'nan'}, {'temperature_min': 36},
    {'data_source': 'Mock'}, {'is_mock': True}, {'temperature': 10 ** 500},
])
def test_rejects_corrupt_dashboard_inputs(changes):
    from services.user.dashboard_service import _dashboard_weather_available
    data = dict(observed_at=utcnow().isoformat(), temperature_range_date=today_local().isoformat(),
                temperature_range_updated_at=utcnow().isoformat(), temperature_range_source='daily',
                temperature=22., temperature_min=15., temperature_max=35., humidity=63., data_source='QWeather')
    assert _dashboard_weather_available(data)
    assert not _dashboard_weather_available({**data, **changes})


def test_four_omissions_match_integer_reference():
    weights = [3825, 2550, 2125, 1500]
    paths = [{'weight': value / 10000, 'name': str(j)} for j, value in enumerate(weights)]

    def band(dot, total):
        return '低风险' if dot < 40 * total else '中风险' if dot < 70 * total else '高风险'

    for scores in product((0, 39, 40, 69, 70, 100), repeat=4):
        total = sum(x * w for x, w in zip(scores, weights))
        reference = band(total, 10000)
        value, label, check = HealthRiskService._weighted_scenarios(paths, scores)
        assert label == reference and value == float(round(Fraction(total, 10000), 1))
        expected = 0
        for j, row in enumerate(check['scenarios']):
            num, denom = total - weights[j] * scores[j], 10000 - weights[j]
            changed = band(num, denom) != reference
            assert row['score'] == float(round(Fraction(num, denom), 1))
            assert row['level'] == band(num, denom)
            assert row['changed'] == changed
            assert row['omit'] == str(j)
            expected += changed
        assert expected == check['changed_count']


def test_stored_legacy_matrix_is_not_reactivated(authenticated_client, db_session):
    record = old_record(db_session)
    record.explain = json.dumps({'academic_profile': {
        'high_risk_probability': .8352,
        'impact_likelihood': {
            'matrix_score': 15, 'likelihood_bucket': 'old_likelihood', 'likelihood_score': 89.7,
            'impact_bucket': 'old_impact',
        },
    }})
    db_session.commit()
    before = record.explain
    text = authenticated_client.get(ENDPOINT).get_data(as_text=True)
    assert '旧建议测试' in text and '无法复核当时' in text
    assert all(k not in text for k in ('old_likelihood', 'old_impact', '发生可能性', '100×P(high)'))
    db_session.refresh(record)
    assert record.explain == before


@pytest.mark.parametrize('scores, cut, below, at', [
    ([32.3, 49.8, 42.1, 40], 40, '低风险', '中风险'),
    ([67.6, 79.1, 63.4, 70], 70, '中风险', '高风险'),
])
def test_omissions_cannot_change_bands_by_numeric_noise(scores, cut, below, at):
    import math
    weights = [0.3825, 0.255, 0.2125, 0.15]
    paths = [{'weight': weight, 'name': str(j)} for j, weight in enumerate(weights)]
    for first, expected in [(scores[0], at), (math.nextafter(scores[0], 0), below),
                            (math.nextafter(scores[0], 100), at)]:
        value, label, changes = HealthRiskService._weighted_scenarios(paths, [first, *scores[1:]])
        assert value == cut and label == expected
        assert changes['scenarios'][3]['level'] == expected
        assert not changes['scenarios'][3]['changed']

    with pytest.raises(ValueError):
        HealthRiskService._weighted_scenarios([*paths[:3], dict(paths[3], weight=0.1500000000001)], scores)
    for bad in (None, True, -1, 101, math.nan, math.inf, 10 ** 500):
        with pytest.raises(ValueError):
            HealthRiskService._weighted_scenarios(paths, [bad, *scores[1:]])


def test_scored_range_after_priority_check():
    service = HealthRiskService()
    scores = []
    for row in product(*OPTIONS.values()):
        check = check_screening(dict(zip(OPTIONS, row)))
        if check.status == 'complete':
            scores.append(service._screening_score(check.answers))
    assert len(scores) == 216
    assert (min(scores), max(scores)) == pytest.approx((3.75, 44.30))
    assert [round(x * .85 * .30 * .25, 2) for x in (min(scores), max(scores))] == [.24, 2.82]


@pytest.mark.parametrize('academic', [
    None, 'bad', {'weather': None, 'fusion_breakdown': None, 'community_context': None},
    {'model_paths': [None] * 4, 'path_sensitivity': {'scenarios': 'abcd'}},
    {'model_paths': [{'weight': 'oops'}] * 4, 'path_sensitivity': {'scenarios': [None] * 4}},
])
def test_partial_legacy_fields_do_not_restore_missing_details(academic, authenticated_client, db_session):
    record = old_record(db_session)
    record.explain = json.dumps({'academic_profile': academic})
    record.recommendations = '{"advice": "结构错误项"}'
    db_session.commit()
    response = authenticated_client.get(ENDPOINT)
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert '结构错误项' not in text and '无法复核当时' in text
    assert '当时天气未记录' in text and '以最近一次可用天气为准' not in text
    assert '四次中有' not in text and '四次的档位都没变' not in text


def test_valid_record_after_a_future_clock_error(authenticated_client, db_session):
    later = old_record(db_session, timedelta(days=-250))
    later.recommendations = '["未来记录测试"]'
    db_session.commit()
    assert '时间无法核实' in authenticated_client.get(ENDPOINT).get_data(as_text=True)
    previous = old_record(db_session)
    previous.explain = json.dumps({'academic_profile': {'weather': {
        'temperature': 0, 'weather_condition': '当时阴天', 'condition': '旧键值'
    }}})
    db_session.commit()
    text = authenticated_client.get(ENDPOINT).get_data(as_text=True)
    assert '当时阴天' in text and '温度 0°C' in text and '旧建议测试' in text
    assert '未来记录测试' not in text and '旧键值' not in text
    assert HealthRiskAssessment.query.count() == 2


def test_streak_has_local_cutoff_and_no_row_count_truncation(authenticated_client, db_session, monkeypatch):
    from core import analytics
    from core.db_models import MedicalRecord

    now = datetime(2026, 4, 3, 16, 4, tzinfo=timezone.utc)
    monkeypatch.setattr(analytics, 'utcnow', lambda: now)
    monkeypatch.setattr('services.health_risk_service.utcnow', lambda: now)
    uid = User.query.filter_by(username='testuser').first().id

    def add(minutes, level='高风险'):
        db_session.add(HealthRiskAssessment(
            user_id=uid, assessment_date=now - timedelta(minutes=minutes),
            weather_condition='{}', risk_score=77, risk_level=level,
            disease_risks='{}', recommendations='[]', explain='{}',
        ))

    add(-1500)
    add(5)
    add(1450)
    db_session.flush()
    assert analytics.get_high_risk_streak(uid) == 0
    for _ in range(30):
        add(2)
    db_session.flush()
    assert analytics.get_high_risk_streak(uid) == 3
    assert analytics.get_high_risk_streak(uid, 2) == 2
    add(5, '中风险')
    db_session.flush()
    assert analytics.get_high_risk_streak(uid) == 1
    add(2, '低风险')
    for minutes in (-1, 0, 30 * 1440, 30 * 1440 + 1):
        db_session.add(MedicalRecord(patient_name='合成', community='测试甲',
                                     visit_time=now - timedelta(minutes=minutes)))
    db_session.commit()
    assert analytics.get_high_risk_streak(uid) == 0
    # 即使表内查得记录，也没有窗口完整、去重和覆盖范围的证据。
    assert HealthRiskService()._community_recent_burden('测试甲', 250)['available'] is False
