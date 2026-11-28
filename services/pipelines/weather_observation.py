"""天气同步、照护日报和缓存预热共享的日观测写入。"""
from core.db_models import WeatherData
from core.extensions import db
from services.care_guidance import heat_weather_available
from services.weather_alerts import identify_extreme_weather


def write_daily_observation(location, day, weather, *, overwrite=True):
    """按地点和日期更新观测。调用方决定提交时机，已有记录可选择跳过。"""
    row = WeatherData.query.filter_by(date=day, location=location).first()
    if row is None:
        row = WeatherData(date=day, location=location)
        db.session.add(row)
    elif not overwrite:
        return False

    for field in ('temperature', 'temperature_max', 'temperature_min', 'humidity', 'pressure',
                  'weather_condition', 'wind_speed', 'pm25', 'aqi'):
        setattr(row, field, weather.get(field))

    # 缓存任务还能存储其他来源的原始观测。只用获准的实况刷新极端天气结论。
    if heat_weather_available(weather):
        extreme = identify_extreme_weather(weather)
        row.is_extreme = extreme['is_extreme']
        row.extreme_type = '、'.join(item['type'] for item in extreme['conditions']) or None
    return True
