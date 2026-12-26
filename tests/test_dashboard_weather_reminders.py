"""用临时数据库验证首页按本次天气更新用药提醒。"""
from datetime import datetime, timezone

import pytest

from core.db_models import MedicationReminder, User, WeatherAlert, WeatherData
from services.user import dashboard_service


OBSERVATION_TIME = datetime(2026, 1, 15, 8)
PREVIOUS_NOTIFICATION = datetime(2026, 1, 14, 8)


@pytest.fixture
def aqi_reminder(client, db_session, monkeypatch):
    user = User(
        username='test_dashboard_aqi', password_hash='unused', community='都昌',
        has_chronic_disease=True,
    )
    db_session.add(user)
    db_session.flush()
    reminder = MedicationReminder(
        user_id=user.id, medicine_name='测试提醒', weather_triggers='{"high_aqi":1}',
        last_notified_at=PREVIOUS_NOTIFICATION,
    )
    db_session.add(reminder)
    db_session.commit()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    monkeypatch.setattr(dashboard_service, 'today_local', OBSERVATION_TIME.date)
    monkeypatch.setattr(dashboard_service, 'utcnow', lambda: OBSERVATION_TIME.replace(tzinfo=timezone.utc))
    monkeypatch.setattr(
        dashboard_service, 'get_qweather_forecast_with_cache', lambda _, days=7: ([], False, {})
    )
    return reminder


def _visit_dashboard(client, monkeypatch, observations, used_cache):
    weather = {
        'data_source': 'QWeather', 'temperature': 24, 'temperature_max': 27,
        'temperature_min': 22, 'humidity': 60, **observations,
    }
    monkeypatch.setattr(dashboard_service, 'get_weather_with_cache', lambda _: (weather, used_cache))
    assert client.get('/dashboard').status_code == 200


@pytest.mark.parametrize(('old_aqi', 'observations', 'should_notify'), [
    (180, {}, False),
    (0, {'aqi': '1'}, True),
])
def test_cached_reminder_uses_current_observation_even_when_rebuilding_alert(
    client, db_session, monkeypatch, aqi_reminder, old_aqi, observations, should_notify,
):
    daily_weather = WeatherData(
        date=OBSERVATION_TIME.date(), location='都昌', temperature=36, temperature_max=37,
        temperature_min=29, humidity=60, aqi=old_aqi, is_extreme=True,
    )
    db_session.add(daily_weather)
    db_session.commit()

    _visit_dashboard(client, monkeypatch, observations, used_cache=True)

    db_session.expire_all()
    assert WeatherAlert.query.filter_by(location='都昌').count() == 1
    assert daily_weather.aqi == old_aqi
    expected = OBSERVATION_TIME if should_notify else PREVIOUS_NOTIFICATION
    assert aqi_reminder.last_notified_at == expected


@pytest.mark.parametrize('invalid_aqi', [True, False, 'Infinity', '缺测', []])
def test_fresh_invalid_aqi_is_missing_in_history_and_does_not_notify(
    client, db_session, monkeypatch, aqi_reminder, invalid_aqi,
):
    _visit_dashboard(client, monkeypatch, {'aqi': invalid_aqi}, used_cache=False)

    db_session.expire_all()
    assert aqi_reminder.last_notified_at == PREVIOUS_NOTIFICATION
    assert WeatherData.query.filter_by(date=OBSERVATION_TIME.date(), location='都昌').one().aqi is None
    assert WeatherAlert.query.filter_by(location='都昌').count() == 0


def test_fresh_measured_zero_aqi_can_meet_a_zero_threshold(client, db_session, monkeypatch, aqi_reminder):
    aqi_reminder.weather_triggers = '{"high_aqi":0}'
    db_session.commit()

    _visit_dashboard(client, monkeypatch, {'aqi': '0'}, used_cache=False)

    db_session.expire_all()
    assert aqi_reminder.last_notified_at == OBSERVATION_TIME
    assert WeatherData.query.filter_by(date=OBSERVATION_TIME.date(), location='都昌').one().aqi == 0
