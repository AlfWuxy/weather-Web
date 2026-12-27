"""天气条件、预警等级及公开服务兼容入口。"""
import pytest

from services.weather_alerts import generate_weather_alert, identify_extreme_weather


def test_alert_thresholds_and_low_confidence_temperature_range():
    boundary = {'temperature': 35, 'humidity': 85, 'wind_speed': 10, 'aqi': 100,
                'temperature_max': 36, 'temperature_min': 20,
                'temperature_range_source': 'hourly', 'temperature_range_confidence': 'low'}
    assert [item['type'] for item in identify_extreme_weather(boundary)['conditions']] == ['温差过大']
    assert not identify_extreme_weather({**boundary, 'temperature_range_confidence': 'none'})['is_extreme']
    cleared = {**boundary, 'temperature_max': 35}
    assert identify_extreme_weather(cleared) == {'is_extreme': False, 'conditions': []}
    assert generate_weather_alert('样本', cleared) is None
    weather = {**cleared, 'temperature': 36, 'aqi': 201}
    assert [item['type'] for item in identify_extreme_weather(weather)['conditions']] == ['高温', '重度空气污染']
    assert generate_weather_alert('样本', weather)['alert_level'] == '红色预警'


def test_legacy_weather_methods_share_the_rule_functions():
    from services.weather_service import WeatherService

    assert WeatherService.identify_extreme_weather is identify_extreme_weather
    assert WeatherService.generate_weather_alert is generate_weather_alert


@pytest.mark.parametrize('field,value', [
    ('temperature', '-inf'), ('humidity', float('inf')), ('wind_speed', 'inf'),
    ('aqi', float('inf')), ('temperature_min', False), ('temperature_min', 10**450),
])
def test_invalid_observations_do_not_trigger_alerts(field, value):
    weather = {'temperature': '0', 'humidity': '50.5', 'wind_speed': 0,
               'temperature_max': '22', 'temperature_min': '20', field: value}
    assert identify_extreme_weather(weather) == {'is_extreme': False, 'conditions': []}
    assert generate_weather_alert('合成地点', weather) is None


def test_usable_zero_still_triggers_large_temperature_range():
    result = identify_extreme_weather({'temperature_max': '16', 'temperature_min': '0'})
    assert [item['type'] for item in result['conditions']] == ['温差过大']


@pytest.mark.parametrize('maximum, minimum, kind, label, push, humidity, listed', [
    ('35', '5', 'heat', '站内高温提醒（35°C）', '最高气温预计 ≥ 35°C（当前估计 35.0°C）', 54, True),
    (35.75, 20, 'heat', '站内高温提醒（36°C）', '最高气温预计 ≥ 35°C（当前估计 35.8°C）', 54, True),
    (34.99, 5.01, None, '未触发站内高低温提醒', None, 54, True),
    (20, 5, 'cold', '站内低温提醒（5°C）', '最低气温预计 ≤ 5°C（当前估计 5.0°C）', 54, True),
    ('8', '0', 'cold', '站内低温提醒（0°C）', '最低气温预计 ≤ 5°C（当前估计 0.0°C）', 54, True),
    (35, None, 'heat', '天气待更新', '最高气温预计 ≥ 35°C（当前估计 35.0°C）', 54, False),
    (None, 0, 'cold', '天气待更新', '最低气温预计 ≤ 5°C（当前估计 0.0°C）', 54, False),
    (35, False, None, '天气待更新', None, 54, False),
    pytest.param(35, 12, 'heat', '天气待更新', '最高气温预计 ≥ 35°C（当前估计 35.0°C）', None, True,
                 id='missing-humidity'),
])
def test_care_temperature_across_channels(monkeypatch, maximum, minimum, kind, label, push, humidity, listed):
    from blueprints import mp_api
    from services import care_guidance
    from services.push.dispatch import _threshold_alert
    from services.user import caregiver_service

    weather = {'data_source': 'QWeather', 'temperature': 22,
               'temperature_max': maximum, 'temperature_min': minimum}
    if humidity is not None:
        weather['humidity'] = humidity
    for module in (mp_api, care_guidance):
        monkeypatch.setattr(module, 'get_weather_with_cache', lambda code: (weather, False))
    monkeypatch.setattr(care_guidance, 'assess_heat_weather', lambda code, data: ({}, '低风险'))

    card = caregiver_service._location_card_weather('synthetic')
    today = mp_api._elder_today('synthetic')
    available = label != '天气待更新'
    # 卡片还要计算热风险，长者列表只要求可信实况及两端日极值。
    assert card['weather_available'] is available and card['alert_label'] == label
    assert card['alert_kind'] == (kind if available else None)
    if available:
        assert (card['risk_label'], card['heat_result']) == ('低风险', {})
        assert (card['temperature_max'], card['temperature_min']) == (maximum, minimum)
    assert today['weather_available'] is listed
    assert today['trigger'] == (kind if listed else None)
    if listed:
        assert (today['temperature_max'], today['temperature_min']) == (float(maximum), float(minimum))
    assert _threshold_alert(weather) == ((kind + '_threshold', '阈值', push) if push else None)
