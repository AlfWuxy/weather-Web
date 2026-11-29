"""天气条件、预警等级及公开服务兼容入口。"""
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
