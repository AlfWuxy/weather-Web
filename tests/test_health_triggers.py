"""家庭档案与用药提醒的天气阈值回归。"""
import json
import re
from types import SimpleNamespace

import pytest

from core.health_profiles import (
    compute_member_risk,
    compute_profile_completion,
    member_weather_triggered,
    profile_to_context,
    reminder_triggered,
)


def _assert_both_channels(stored, weather, reasons):
    profile = SimpleNamespace(weather_thresholds=stored)
    reminder = SimpleNamespace(weather_triggers=stored)
    assert member_weather_triggered(profile, weather) == reasons
    assert reminder_triggered(reminder, weather) == (bool(reasons), '、'.join(reasons) or None)


def test_inclusive_boundaries_preserve_reason_order_and_number_format():
    stored = json.dumps({'high_aqi': 100, 'high_humidity': 70.0, 'low_temp': 0.0, 'high_temp': 0})
    weather = SimpleNamespace(temperature=0, humidity=70, aqi=100)
    _assert_both_channels(stored, weather, ['高温≥0°C', '低温≤0.0°C', '高湿度≥70.0%', 'AQI≥100'])


def test_numeric_strings_are_compared_as_numbers_and_keep_the_threshold_text():
    stored = json.dumps({'high_temp': '10', 'low_temp': '9.0', 'high_humidity': '70.50', 'high_aqi': 100})
    weather = SimpleNamespace(temperature='9', humidity='71', aqi='99')
    _assert_both_channels(stored, weather, ['低温≤9.0°C', '高湿度≥70.50%'])


def test_values_just_outside_all_thresholds_do_not_trigger():
    stored = json.dumps({'high_temp': 20.1, 'low_temp': 19.9, 'high_humidity': 70.1, 'high_aqi': 101})
    _assert_both_channels(stored, SimpleNamespace(temperature=20, humidity=70, aqi=100), [])


@pytest.mark.parametrize('invalid', [None, '', '缺测', True, False, 'NaN', float('inf'), float('-inf'), [], {}])
def test_invalid_threshold_or_observation_is_skipped_independently(invalid):
    stored = json.dumps({'high_temp': 0, 'low_temp': 0, 'high_humidity': 0, 'high_aqi': 0})
    _assert_both_channels(stored, SimpleNamespace(temperature=invalid, humidity=invalid, aqi=invalid), [])

    stored = json.dumps({'high_temp': invalid, 'low_temp': invalid, 'high_humidity': 60, 'high_aqi': invalid})
    _assert_both_channels(stored, SimpleNamespace(temperature=0, humidity=60, aqi=1), ['高湿度≥60%'])


@pytest.mark.parametrize('stored', [None, '', '{', 'null', '[]', '[1]', '"10"', 'true', '0', '{}'])
def test_absent_or_non_object_thresholds_do_not_trigger(stored):
    _assert_both_channels(stored, SimpleNamespace(temperature=0, humidity=0, aqi=0), [])


def test_missing_weather_and_omitted_fields_are_not_zero_measurements():
    stored = json.dumps({'high_temp': 0, 'low_temp': 0, 'high_humidity': 0, 'high_aqi': 0})
    _assert_both_channels(stored, None, [])
    _assert_both_channels(stored, SimpleNamespace(humidity=0), ['高湿度≥0%'])


@pytest.mark.parametrize(('high', 'low', 'expected'), [
    (32, 5, ['高温敏感', '低温敏感']),
    ('32', '5', ['高温敏感', '低温敏感']),
    (32.1, 4.9, []),
    (True, 'Infinity', []),
])
def test_member_sensitivity_uses_existing_boundaries_and_scores(high, low, expected):
    member = SimpleNamespace(age=None, chronic_diseases=None)
    profile = SimpleNamespace(risk_tags=None, metrics=None, weather_thresholds=json.dumps({
        'high_temp': high, 'low_temp': low
    }))
    risk = compute_member_risk(member, profile)
    assert risk['reasons'] == expected
    assert risk['score'] == 15 + 6 * len(expected)


@pytest.mark.parametrize(('thresholds', 'enabled', 'expect_alert'), [
    ({'high_temp': '32'}, True, True),
    ({'high_temp': '32'}, False, False),
    ([1], True, False),
])
def test_family_pages_handle_stored_thresholds_before_rendering_alerts(
    authenticated_client, db_session, monkeypatch, thresholds, enabled, expect_alert
):
    from core.db_models import FamilyMember, FamilyMemberProfile, User

    user = User.query.filter_by(username='testuser').one()
    member = FamilyMember(user_id=user.id, name='测试成员')
    db_session.add(member)
    db_session.flush()
    db_session.add(FamilyMemberProfile(
        member_id=member.id, weather_thresholds=json.dumps(thresholds), alert_enabled=enabled
    ))
    db_session.commit()
    monkeypatch.setattr('blueprints.health.get_weather_with_cache', lambda _: (
        {'data_source': 'QWeather', 'temperature': 32, 'humidity': 60}, False
    ))

    for path in ('/family-members', f'/family-members/{member.id}'):
        response = authenticated_client.get(path)
        assert response.status_code == 200
        assert ('高温≥32°C' in response.get_data(as_text=True)) == expect_alert


def test_dashboard_records_only_active_chronic_reminders_with_observed_weather(
    authenticated_client, db_session, monkeypatch
):
    from core.db_models import FamilyMember, MedicationReminder, User

    user = User.query.filter_by(username='testuser').one()
    user.has_chronic_disease = True
    member = FamilyMember(user_id=user.id, name='无慢病成员')
    db_session.add(member)
    db_session.flush()
    no_chronic = MedicationReminder(
        user_id=user.id, member_id=member.id, medicine_name='无慢病', weather_triggers='{"high_temp":20}'
    )
    missing_aqi = MedicationReminder(user_id=user.id, medicine_name='缺测', weather_triggers='{"high_aqi":0}')
    matched = MedicationReminder(user_id=user.id, medicine_name='已匹配', weather_triggers='{"high_temp":"20"}')
    inactive = MedicationReminder(
        user_id=user.id, medicine_name='已停用', weather_triggers='{"high_temp":20}', is_active=False
    )
    db_session.add_all([no_chronic, missing_aqi, matched, inactive])
    db_session.commit()
    weather = {
        'data_source': 'QWeather', 'temperature': 20, 'temperature_max': 22,
        'temperature_min': 18, 'humidity': 60,
    }
    monkeypatch.setattr('services.user.dashboard_service.get_weather_with_cache', lambda _: (weather, False))
    monkeypatch.setattr(
        'services.user.dashboard_service.get_qweather_forecast_with_cache', lambda _, days=7: ([], False, {})
    )

    assert authenticated_client.get('/dashboard').status_code == 200
    assert no_chronic.last_notified_at is None
    assert missing_aqi.last_notified_at is None
    assert matched.last_notified_at is not None
    assert inactive.last_notified_at is None


@pytest.mark.parametrize(('submitted', 'expected'), [
    (
        {'high_temp': 'NaN', 'low_temp': '0', 'high_humidity': '70.50', 'high_aqi': 'Infinity', 'future': '4'},
        {'low_temp': 0.0, 'high_humidity': 70.5},
    ),
    (
        {'high_temp': '-Infinity', 'low_temp': 'NaN', 'high_humidity': '无效', 'high_aqi': '1e999', 'future': '4'},
        None,
    ),
])
def test_family_and_medication_forms_persist_only_known_finite_thresholds(
    authenticated_client, db_session, submitted, expected
):
    from core.db_models import FamilyMemberProfile, MedicationReminder

    with authenticated_client.session_transaction() as session:
        csrf_token = session['_csrf_token']
    family_fields = {f'threshold_{key}': value for key, value in submitted.items()}
    response = authenticated_client.post('/family-members/new', data={
        'name': '测试成员', 'csrf_token': csrf_token, **family_fields
    })
    assert response.status_code == 302
    response = authenticated_client.post('/medication-reminders', data={
        'medicine_name': '测试提醒', 'csrf_token': csrf_token, **submitted
    })
    assert response.status_code == 302

    db_session.expire_all()
    for stored in (FamilyMemberProfile.query.one().weather_thresholds, MedicationReminder.query.one().weather_triggers):
        if expected is None:
            assert stored is None
        else:
            values = json.loads(stored)
            assert values == expected
            assert all(isinstance(value, float) for value in values.values())


@pytest.mark.parametrize(('legacy', 'expected', 'conditions'), [
    (
        {'high_temp': '32.00', 'low_temp': 0, 'high_humidity': 70.5, 'high_aqi': '0'},
        {'high_temp': '32.00', 'low_temp': 0, 'high_humidity': 70.5, 'high_aqi': '0'},
        '高温≥32.00°C 低温≤0°C 湿度≥70.5% AQI≥0',
    ),
    (
        {'high_temp': '无效阈值', 'low_temp': 0, 'high_humidity': '70.50', 'high_aqi': True, 'future': 7},
        {'low_temp': 0, 'high_humidity': '70.50'},
        '低温≤0°C 湿度≥70.50%',
    ),
    (
        {'high_temp': float('nan'), 'low_temp': '无效阈值', 'high_humidity': False, 'high_aqi': [], 'future': 7},
        {},
        '-',
    ),
    ({'future': 7}, {}, '-'),
])
def test_legacy_thresholds_in_completion_and_medication_list(
    authenticated_client, db_session, legacy, expected, conditions
):
    from core.db_models import FamilyMember, FamilyMemberProfile, MedicationReminder, User

    user = User.query.filter_by(username='testuser').one()
    member = FamilyMember(user_id=user.id, name='测试成员')
    db_session.add(member)
    db_session.flush()
    stored = json.dumps(legacy, ensure_ascii=False)
    profile = FamilyMemberProfile(member_id=member.id, weather_thresholds=stored)
    reminder = MedicationReminder(user_id=user.id, medicine_name='测试提醒', weather_triggers=stored)
    db_session.add_all([profile, reminder])
    db_session.commit()
    db_session.expire_all()

    assert profile_to_context(profile)['weather_thresholds'] == expected
    assert compute_profile_completion(member, profile)['percent'] == (10 if expected else 0)
    response = authenticated_client.get('/medication-reminders')
    assert response.status_code == 200
    table_body = response.get_data(as_text=True).split('<tbody>', 1)[1].split('</tbody>', 1)[0]
    cells = re.findall(r'<td>(.*?)</td>', table_body, re.DOTALL)
    assert ' '.join(cells[5].split()) == conditions
    db_session.expire_all()
    assert profile.weather_thresholds == reminder.weather_triggers == stored


@pytest.mark.parametrize(('observations', 'expected'), [
    ({'temperature': 7, 'humidity': 60, 'aqi': 8}, '天气：7°C / 湿度 60% / AQI 8'),
    ({'temperature': '0'}, '天气：0.0°C / 湿度 -- / AQI --'),
    ({'temperature': '8.25', 'humidity': '0', 'aqi': 0}, '天气：8.2°C / 湿度 0.0% / AQI 0'),
    ({'temperature': 7.0, 'humidity': 60.0, 'aqi': True}, '天气：7.0°C / 湿度 60.0% / AQI --'),
    ({'temperature': 0, 'is_demo': True}, '天气更新中'),
    ({'temperature': False}, '天气更新中'),
])
def test_family_detail_displays_only_available_measurements(
    authenticated_client, db_session, monkeypatch, observations, expected
):
    from core.db_models import FamilyMember, User

    member = FamilyMember(user_id=User.query.filter_by(username='testuser').one().id, name='临时成员')
    db_session.add(member)
    db_session.commit()
    monkeypatch.setattr('blueprints.health.get_weather_with_cache', lambda _: (
        {'data_source': 'QWeather', **observations}, True
    ))
    response = authenticated_client.get(f'/family-members/{member.id}')
    assert response.status_code == 200
    assert expected in response.get_data(as_text=True)


@pytest.mark.parametrize(('age', 'diseases', 'tags', 'metrics', 'score', 'level'), [
    (49, 0, 0, {}, 15, 'low'), (50, 0, 0, {}, 25, 'low'), (59, 0, 0, {}, 25, 'low'),
    (60, 0, 0, {}, 35, 'low'), (69, 0, 0, {}, 35, 'low'), (70, 0, 0, {}, 40, 'medium'),
    (79, 0, 0, {}, 40, 'medium'), (80, 0, 0, {}, 45, 'medium'),
    (40, 3, 0, {}, 39, 'low'), (40, 4, 0, {}, 45, 'medium'), (40, 5, 0, {}, 45, 'medium'),
    (40, 0, 3, {}, 30, 'low'), (40, 0, 4, {}, 35, 'low'), (40, 0, 5, {}, 35, 'low'),
    (70, 3, 1, {}, 69, 'medium'), (70, 0, 4, {'blood_pressure': '140/89'}, 70, 'high'),
    (40, 0, 0, {'blood_pressure': '139/89', 'blood_sugar': 6.9, 'heart_rate': 99}, 15, 'low'),
    (40, 0, 0, {'blood_pressure': '139/90', 'blood_sugar': '7.0', 'heart_rate': '100'}, 43, 'medium'),
    (80, 5, 5, {'blood_pressure': '140/90', 'blood_sugar': 7.0, 'heart_rate': 100}, 100, 'high'),
])
def test_member_risk_legacy_boundaries_with_minimal_python_inputs(age, diseases, tags, metrics, score, level):
    member = SimpleNamespace(age=age, chronic_diseases=json.dumps(['样本'] * diseases))
    profile = SimpleNamespace(risk_tags=json.dumps(['标签'] * tags), metrics=json.dumps(metrics), weather_thresholds=None)
    risk = compute_member_risk(member, profile)
    assert (risk['score'], risk['level']) == (score, level)


def test_completion_keeps_the_existing_denominator_for_missing_and_present_profiles():
    member = SimpleNamespace(relation='家人', age=65, gender=None, chronic_diseases=None)
    assert compute_profile_completion(member, None) == {'filled': 2, 'total': 4, 'percent': 50}
    profile = SimpleNamespace(allergies=None, medications=None, risk_tags=None, metrics=None,
                              weather_thresholds='{"future":1}', contact_prefs='{}')
    assert compute_profile_completion(member, profile) == {'filled': 2, 'total': 10, 'percent': 20}
