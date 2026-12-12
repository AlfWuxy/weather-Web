"""页面与 API 共用的七日合成预报，不依赖真实天气或病历。"""

from datetime import timedelta

from flask import current_app

from core.constants import DEFAULT_CITY_LABEL
from core.time_utils import today_local, utcnow


def weather_week():
    at = utcnow()
    start = today_local()
    stamp = at.isoformat()
    point = current_app.config.get('QWEATHER_CANONICAL_LOCATION') or current_app.config['DEFAULT_LOCATION']
    meta = {'source': 'QWeather', 'update_time': stamp,
            'location': DEFAULT_CITY_LABEL, 'location_code': point}
    rows = []
    for offset, (low, high) in enumerate([(14, 24), (18, 26), (5, 35), (0, 10), (24, 37), (6, 34.99), (9, 21)]):
        day = (start + timedelta(days=offset)).isoformat()
        rows.append({
            'date': day, 'forecast_date': day, 'update_time': stamp,
            'temperature_max': high, 'temperature_min': low,
            'temperature_mean': round((low + high) / 2, 2),
            'condition': '阴' if offset == 1 else '多云',
            'humidity': 70, 'data_source': 'QWeather', 'is_mock': False,
        })
    return rows, False, meta


def no_clinical_model(*args, **kwargs):
    import pytest
    pytest.fail('缺少独立的未来日空气数据和可核验就诊基线时不应构造模型')
