"""县级公共参考点统一核对，分别判断当前温度、预报极值、风速、空气。"""
from datetime import timedelta

from flask import current_app

from core.heat_inputs import (
    daily_extremes, measurement, observed_temperature, parse_stamp, trusted, wind_speed_ms,
)
from core.weather import is_weather_observation_fresh, is_air_quality_available
from core.weather_evidence import grid_at_point, point_hash, point_identity
from services.alert_temperature import validated_point
from services.weather_alerts import safe_public_text


def _reference_point():
    return validated_point(current_app.config.get('QWEATHER_CANONICAL_LOCATION')
                           or current_app.config.get('DEFAULT_LOCATION'))


def validated_reference_weather(raw, now):
    """先核验资料身份，再把实况、风、空气和日预报分开处理，保留仍然可用的独立量。"""
    point = _reference_point()
    if (not point or not trusted(raw) or raw.get('is_mock') is not False
            or raw.get('weather_point_hash') != point_hash(point)
            or not point_identity(raw, point)
            or raw.get('temperature_unit', '°C') != '°C'
            or raw.get('is_forecast') or raw.get('data_tier') == 'unavailable'):
        return {}
    if raw.get('data_source', raw.get('source')) == 'Open-Meteo' and not grid_at_point(
            {'longitude': raw.get('grid_longitude'), 'latitude': raw.get('grid_latitude')}, point):
        return {}
    if 'fetched_at' in raw and (not parse_stamp(raw.get('fetched_at')) or parse_stamp(raw['fetched_at']) > now):
        return {}
    if 'expires_at' in raw and (not parse_stamp(raw.get('expires_at')) or parse_stamp(raw['expires_at']) <= now):
        return {}
    data = dict(raw)
    temp = observed_temperature(data, now)
    if temp is not None and not is_weather_observation_fresh(data, now=now, future_tolerance_minutes=0):
        temp = None
    low, high = daily_extremes(data, now)
    updated = parse_stamp(data.get('temperature_range_updated_at'))
    if (data.get('temperature_estimated') is not False or not updated
            or now - updated >= timedelta(hours=12)):
        low, high = None, None
    speed = wind_speed_ms(data)
    data.update(temperature=temp, temperature_min=low, temperature_max=high,
                humidity=measurement(data.get('humidity'), 0, 100), pressure=measurement(data.get('pressure'), 300, 1200),
                wind_speed=speed, wind_speed_ms=speed, wind_speed_unit='m/s')
    if not isinstance(data.get('weather_condition'), str) or not safe_public_text(data.get('weather_condition')):
        data['weather_condition'] = ''
    if temp is None:
        data.update(wind_speed=None, wind_speed_ms=None, humidity=None, pressure=None,
                    weather_condition='', observed_at=None)
    if not is_air_quality_available(data):
        data.update(aqi=None, pm25=None, air_quality_available=False, air_observed_at=None)
    return data
