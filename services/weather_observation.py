"""首页与天气采集共享的日观测整理、归档字段和极端天气标签。"""
from core.db_models import WeatherData
from core.extensions import db
from core.weather_values import is_live_observation, observed_air_quality
from services.care_guidance import heat_weather_available
from services.weather_alerts import identify_extreme_weather
from utils.parsers import parse_finite_number


_FLOAT_FIELDS = ('temperature', 'temperature_max', 'temperature_min', 'humidity',
                 'pressure', 'wind_speed')


def normalize_daily_weather(weather):
    """规范九个归档字段，并保留本次观测的来源、日极值置信度等元数据。"""
    observed = dict(weather)
    for field in _FLOAT_FIELDS:
        raw = weather.get(field)
        number = parse_finite_number(raw)
        # 保留原生整数的展示格式；无法转换为有限浮点的整数也属于缺测。
        observed[field] = raw if type(raw) is int and number is not None else number
    observed.update(observed_air_quality(weather))
    condition = weather.get('weather_condition')
    observed['weather_condition'] = condition if isinstance(condition, str) else None
    return observed


def apply_daily_observation(row, observed, *, extreme=None):
    """写入规范化的九列；未提供可信识别结果时保留已有标签。"""
    for field in _FLOAT_FIELDS:
        setattr(row, field, observed[field])
    row.weather_condition = observed['weather_condition']
    # 库中 AQI 是整数列，计算阈值仍使用本次实测精度。
    row.pm25 = observed.get('pm25')
    aqi = observed.get('aqi')
    row.aqi = int(round(aqi)) if aqi is not None else None
    if extreme is not None:
        row.is_extreme = extreme['is_extreme']
        row.extreme_type = '、'.join(item['type'] for item in extreme['conditions']) or None


def write_daily_observation(location, day, weather, *, overwrite=True):
    """按地点和日期更新观测。调用方决定提交时机，已有记录可选择跳过。"""
    if not is_live_observation(weather):
        return False
    row = WeatherData.query.filter_by(date=day, location=location).first()
    if row is None:
        row = WeatherData(date=day, location=location)
        db.session.add(row)
    elif not overwrite:
        return False

    observed = normalize_daily_weather(weather)
    extreme = identify_extreme_weather(observed) if heat_weather_available(observed) else None
    apply_daily_observation(row, observed, extreme=extreme)
    return True
