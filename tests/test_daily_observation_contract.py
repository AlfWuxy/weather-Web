"""用临时日记录核对九个归档字段、天气来源和调用者的事务边界。"""
from datetime import date

import pytest

from core.db_models import WeatherData
from services.weather_observation import write_daily_observation


DAY = date(2026, 1, 15)
LOCATION = '观测试点甲'
NUMBERS = ('temperature', 'temperature_max', 'temperature_min', 'humidity',
           'pressure', 'wind_speed', 'pm25', 'aqi')
MILD = {
    'data_source': 'QWeather', 'temperature': 24, 'temperature_max': 26, 'temperature_min': 22,
    'humidity': 60, 'pressure': 1002, 'wind_speed': 2, 'pm25': 5, 'aqi': 38,
    'weather_condition': '阴',
}


def _read(db_session):
    db_session.flush()
    db_session.expire_all()
    return WeatherData.query.filter_by(date=DAY, location=LOCATION).one()


@pytest.mark.parametrize('invalid', [True, False, 'NaN', float('inf'), 10**450],
                         ids=['true', 'false', 'nan', 'infinite', 'overflow'])
def test_invalid_measurements_do_not_turn_into_daily_values(db_session, invalid):
    weather = {**dict.fromkeys(NUMBERS, invalid), 'data_source': 'Open-Meteo', 'weather_condition': False}
    assert not write_daily_observation(LOCATION, DAY, weather)
    assert WeatherData.query.count() == 0
    assert write_daily_observation(LOCATION, DAY, {**weather, 'temperature': 0})
    row = _read(db_session)
    assert row.temperature == 0
    assert all(getattr(row, key) is None for key in NUMBERS if key != 'temperature')
    assert row.weather_condition is None


def test_measured_zero_and_air_quality_bounds(db_session):
    zeros = {**dict.fromkeys(NUMBERS, '0'), 'data_source': 'QWeather', 'weather_condition': '晴'}
    assert write_daily_observation(LOCATION, DAY, zeros)
    row = _read(db_session)
    assert [getattr(row, field) for field in NUMBERS] == [0] * len(NUMBERS)
    assert (row.weather_condition, row.is_extreme, row.extreme_type) == ('晴', False, None)

    for aqi, pm25, expected in [
        (501, -1, (None, None)), (-1, 'NaN', (None, None)),
        ('48.6', '12.5', (49, 12.5)), (500, 0, (500, 0)),
    ]:
        assert write_daily_observation(LOCATION, DAY, {**MILD, 'aqi': aqi, 'pm25': pm25})
        row = _read(db_session)
        assert (row.aqi, row.pm25) == expected


def test_only_trusted_observations_replace_archive_labels(db_session):
    hot = {**MILD, 'temperature': 36, 'temperature_max': 36}
    assert write_daily_observation(LOCATION, DAY, hot)
    row = _read(db_session)
    assert (row.is_extreme, row.extreme_type) == (True, '高温')

    for details in [{'data_source': 'Open-Meteo'}, {'humidity': False}]:
        assert write_daily_observation(LOCATION, DAY, {**MILD, 'temperature': 20, **details})
        row = _read(db_session)
        assert (row.temperature, row.is_extreme, row.extreme_type) == (20, True, '高温')

    hourly = {**MILD, 'temperature_max': 36, 'temperature_min': 10,
              'temperature_range_source': 'hourly', 'temperature_range_confidence': 'none'}
    assert write_daily_observation(LOCATION, DAY, hourly)
    row = _read(db_session)
    assert (row.temperature_max, row.temperature_min, row.is_extreme, row.extreme_type) == (36, 10, False, None)
    assert write_daily_observation(LOCATION, DAY, {**hourly, 'temperature_range_confidence': 'high'})
    assert _read(db_session).extreme_type == '温差过大'


def test_writer_honors_overwrite_and_caller_rollback(db_session):
    assert write_daily_observation(LOCATION, DAY, MILD, overwrite=False) is True
    _read(db_session)
    db_session.rollback()
    assert WeatherData.query.filter_by(date=DAY, location=LOCATION).count() == 0

    assert write_daily_observation(LOCATION, DAY, MILD) is True
    db_session.commit()
    replacement = {**MILD, 'pressure': 990}
    assert write_daily_observation(LOCATION, DAY, replacement, overwrite=False) is False
    assert _read(db_session).pressure == 1002
    assert write_daily_observation(LOCATION, DAY, replacement) is True
    assert _read(db_session).pressure == 990
    db_session.rollback()
    assert _read(db_session).pressure == 1002


@pytest.mark.parametrize('changes', [
    {'is_mock': True}, {'is_demo': True}, {'data_source': 'Mock'},
    {'data_source': ''}, {'data_source': 'unknown'}, {'temperature': None},
])
def test_daily_writer_never_replaces_history_with_unverified_sources(db_session, changes):
    assert write_daily_observation(LOCATION, DAY, MILD)
    assert not write_daily_observation(LOCATION, DAY, {**MILD, 'temperature': 39, **changes})
    assert _read(db_session).temperature == 24
