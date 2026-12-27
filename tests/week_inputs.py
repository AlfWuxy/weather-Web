"""仅测试使用的合成报文。固定公共点和单位，随用例当地时钟生成连续日。"""
from datetime import timedelta

from config import DEFAULT_LOCATION
from core.hourly_reference_points import POINTS
from core.time_utils import today_local, utcnow
from core.weather_evidence import point_hash


def week(source='QWeather', *, code=None, at=None, start=None, days=7):
    assert source in ('QWeather', 'Open-Meteo') and (not code or source == 'Open-Meteo')
    stamp = at or utcnow() - timedelta(minutes=1)
    start = start or today_local()
    point = POINTS.get(code)
    raw = f'{point.lon},{point.lat}' if point else DEFAULT_LOCATION
    lon, lat = (float(x) for x in raw.split(','))
    batch = dict(forecast_point_hash=point_hash(raw), update_time=stamp.isoformat(),
                 update_time_kind='provider' if source == 'QWeather' else 'retrieved')
    meta = dict(batch, source=source, location_code=raw, location=point.name if point else '都昌县')
    if point:
        meta['reference_code'] = code
    rows = []
    for i in range(days):
        day = (start + timedelta(days=i)).isoformat()
        low = [0, 25, 23, 26, 22, 10, 11][i]
        high = [12, 35, 34.99, 36, 27, 19, 23][i]
        entry = dict(batch, date=day, forecast_date=day, temperature_min=low, temperature_max=high,
                     temperature_mean=(low + high) / 2, temperature_mean_kind='midpoint', temperature_unit='°C',
                     data_source=source, condition='多云', is_mock=False, humidity=None, wind_speed=None)
        if source == 'QWeather':
            entry.update(precipitation_mm=0.5 if i == 2 else 0., precipitation_unit='mm',
                         sunrise='05:28', sunset='19:10', uv_index=6)
        else:
            entry.update(precip_probability=50 if i == 2 else 0, precip_probability_unit='%',
                         precip_probability_kind='hourly_max', grid_longitude=lon, grid_latitude=lat)
        rows.append(entry)
    return rows, meta


def use_week(monkeypatch, rows, meta, *, module='blueprints.tools', cached=False):
    import pytest
    def primary(location, days=7):
        assert location == '都昌县' and days == 7
        if meta['source'] == 'QWeather':
            return rows, cached, meta
        return [], False, {}

    def backup(location, days=7):
        if meta['source'] != 'Open-Meteo':
            pytest.fail('完整有效的主源预报不应触发备用源')
        assert location == '都昌县' and days == 7
        return rows, cached, meta

    monkeypatch.setattr(module + '.get_qweather_forecast_with_cache', primary)
    monkeypatch.setattr(module + '.get_openmeteo_forecast_with_cache', backup)
    monkeypatch.setattr(module + '.get_weather_with_cache', lambda *_: pytest.fail('不得使用实况或当下空气代替预报'))
