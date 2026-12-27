"""用临时数据库验证首页按本次天气更新用药提醒。"""
from datetime import datetime, timedelta, timezone

import pytest
from flask import template_rendered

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


@pytest.mark.parametrize('invalid_aqi', [
    True, False, 'Infinity', '缺测', [], -1, 501, pytest.param(10**450, id='overflow'),
])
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


@pytest.mark.parametrize('used_cache', [False, True])
def test_dashboard_archives_other_values_when_pm25_overflows(client, db_session, monkeypatch, aqi_reminder, used_cache):
    _visit_dashboard(client, monkeypatch, {
        'pm25': 10**450, 'pressure': False, 'wind_speed': '0', 'aqi': '5',
        'temperature_max': 36, 'temperature_min': 10, 'temperature_range_source': 'hourly',
        'temperature_range_confidence': 'none', 'weather_condition': '阴',
    }, used_cache=used_cache)

    db_session.expire_all()
    row = WeatherData.query.filter_by(date=OBSERVATION_TIME.date(), location='都昌').one()
    assert (row.temperature, row.temperature_max, row.temperature_min, row.humidity) == (24, 36, 10, 60)
    assert (row.weather_condition, row.pressure, row.wind_speed, row.pm25, row.aqi) == ('阴', None, 0, None, 5)
    assert (row.is_extreme, row.extreme_type) == (False, None)
    assert WeatherAlert.query.count() == 0
    assert aqi_reminder.last_notified_at == OBSERVATION_TIME


def test_dashboard_extreme_identification_failure_still_renders(client, db_session, monkeypatch, aqi_reminder):
    def unavailable(_weather):
        raise ValueError('测试识别失败')

    monkeypatch.setattr(dashboard_service, 'identify_extreme_weather', unavailable)
    _visit_dashboard(client, monkeypatch, {'pm25': 5}, used_cache=False)
    row = WeatherData.query.filter_by(date=OBSERVATION_TIME.date(), location='都昌').one()
    assert (row.pm25, row.is_extreme, row.extreme_type) == (5, False, None)
    assert WeatherAlert.query.count() == 0


@pytest.mark.parametrize('used_cache', [False, True])
def test_legacy_duplicate_rows_keep_distinct_web_and_collection_selection(
    client, db_session, monkeypatch, aqi_reminder, used_cache,
):
    from services.weather_observation import write_daily_observation

    # 临时表模拟添加唯一约束之前的历史数据，仅在当前测试连接可见。
    conn = db_session.connection()
    conn.exec_driver_sql('CREATE TEMP TABLE weather_data AS SELECT * FROM main.weather_data WHERE 0')
    conn.exec_driver_sql(
        'INSERT INTO temp.weather_data (id, date, location, temperature, pressure) VALUES (?, ?, ?, ?, ?)',
        [(row_id, OBSERVATION_TIME.date().isoformat(), '都昌', 24, pressure)
         for row_id, pressure in [(1, 900), (2, 901)]],
    )
    db_session.commit()
    try:
        rendered_ids = []

        def capture_weather(sender, template, context, **extra):
            rendered_ids.append(context['weather'].id)

        with template_rendered.connected_to(capture_weather, client.application):
            _visit_dashboard(client, monkeypatch, {'pressure': 1000}, used_cache=used_cache)
        assert rendered_ids == [2]
        rows = WeatherData.query.order_by(WeatherData.id).all()
        assert [row.pressure for row in rows] == [900, 901 if used_cache else 1000]

        live = {'data_source': 'Open-Meteo', 'temperature': 24, 'pressure': 990}
        assert write_daily_observation('都昌', OBSERVATION_TIME.date(), live)
        db_session.flush()
        db_session.expire_all()
        assert [row.pressure for row in rows] == [990, 901 if used_cache else 1000]
    finally:
        db_session.rollback()
        db_session.connection().exec_driver_sql('DROP TABLE IF EXISTS temp.weather_data')


@pytest.mark.parametrize('used_cache', [False, True])
@pytest.mark.parametrize(('aqi', 'should_notify'), [(99.6, False), (100.4, True)])
def test_thresholds_use_measured_aqi_before_integer_archive(
    client, db_session, monkeypatch, aqi_reminder, aqi, should_notify, used_cache,
):
    aqi_reminder.weather_triggers = '{"high_aqi":100}'
    db_session.commit()
    _visit_dashboard(client, monkeypatch, {'aqi': aqi}, used_cache=used_cache)

    db_session.expire_all()
    row = WeatherData.query.filter_by(date=OBSERVATION_TIME.date(), location='都昌').one()
    assert row.aqi == 100
    assert aqi_reminder.last_notified_at == (OBSERVATION_TIME if should_notify else PREVIOUS_NOTIFICATION)
    assert row.extreme_type == ('轻度空气污染' if should_notify else None)
    assert WeatherAlert.query.count() == int(should_notify)


@pytest.mark.parametrize(('archived_aqi', 'expected_type'), [(501, None), (201, '重度空气污染')])
def test_rebuilt_alert_validates_archived_aqi_without_overwriting_history(
    client, db_session, monkeypatch, aqi_reminder, archived_aqi, expected_type,
):
    historical = WeatherData(date=OBSERVATION_TIME.date(), location='都昌', temperature=24,
                             temperature_max=26, temperature_min=22, humidity=60, aqi=archived_aqi,
                             is_extreme=True, extreme_type='重度空气污染')
    db_session.add(historical)
    aqi_reminder.weather_triggers = '{"high_aqi":100}'
    db_session.commit()
    _visit_dashboard(client, monkeypatch, {'aqi': 40}, used_cache=True)

    db_session.expire_all()
    assert (historical.aqi, historical.is_extreme, historical.extreme_type) == (archived_aqi, True, '重度空气污染')
    assert aqi_reminder.last_notified_at == PREVIOUS_NOTIFICATION
    alerts = WeatherAlert.query.filter_by(location='都昌').all()
    assert [alert.alert_type for alert in alerts] == ([expected_type] if expected_type else [])


@pytest.mark.parametrize('used_cache', [False, True])
def test_alert_for_new_archive_keeps_hourly_range_confidence(client, db_session, monkeypatch, aqi_reminder, used_cache):
    weather = {'temperature': 36, 'temperature_max': 38, 'temperature_min': 10,
               'temperature_range_source': 'hourly', 'temperature_range_confidence': 'none'}
    _visit_dashboard(client, monkeypatch, weather, used_cache=used_cache)
    row = WeatherData.query.filter_by(date=OBSERVATION_TIME.date(), location='都昌').one()
    assert row.extreme_type == '高温'
    assert WeatherAlert.query.one().alert_type == '高温'

    _visit_dashboard(client, monkeypatch, {'temperature': 24}, used_cache=True)
    assert WeatherAlert.query.one().alert_type == '高温'
    db_session.refresh(row)
    assert row.temperature == 36


@pytest.mark.parametrize(('used_cache', 'elapsed_hours', 'expected_new'), [
    (False, 6, False), (False, 7, True), (True, 7, False), (True, 25, True),
])
def test_dashboard_fresh_alert_and_cached_rebuild_keep_distinct_time_windows(
    client, db_session, monkeypatch, aqi_reminder, used_cache, elapsed_hours, expected_new,
):
    db_session.add(WeatherAlert(alert_date=OBSERVATION_TIME - timedelta(hours=elapsed_hours),
                                location='都昌县', alert_type='已有预警', alert_level='黄色'))
    db_session.commit()
    _visit_dashboard(client, monkeypatch, {'temperature': 36}, used_cache=used_cache)
    assert WeatherAlert.query.filter_by(location='都昌').count() == int(expected_new)
