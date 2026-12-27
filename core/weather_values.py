"""天气实况与逐日预报的字段规则。不读取配置、缓存或数据库。"""
from utils.parsers import parse_finite_number


DEFAULT_SUNSHINE_SECONDS = 20000.0


def sunshine_seconds(payload, *, default_seconds=DEFAULT_SUNSHINE_SECONDS, clamp_explicit_hours=False):
    """按显式秒、显式小时、旧小时字段的优先级取日照时长。只有模型直调允许截断超限的显式小时。"""
    if not isinstance(payload, dict):
        return default_seconds

    for field in ('sunshine_duration_seconds', 'sunshine_duration_hours', 'sunshine_hours'):
        raw = payload.get(field)
        if raw is not None:
            break
    else:
        field, raw = 'sunshine_duration_seconds', default_seconds

    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default_seconds
    if field != 'sunshine_duration_seconds':
        if value > 24.0 and not (clamp_explicit_hours and field == 'sunshine_duration_hours'):
            raise ValueError(
                "sunshine_hours 已废弃且存在单位歧义；请改用 "
                "sunshine_duration_seconds 或 sunshine_duration_hours"
            )
        value *= 3600.0
    return max(0.0, min(value, 86400.0))


def weather_source_label(weather_data):
    """返回显式天气来源标签，缺少 provenance 时保持未知。"""
    if not isinstance(weather_data, dict):
        return ''
    source = str(weather_data.get('data_source') or weather_data.get('source') or '').strip()
    if source:
        return source
    if weather_data.get('is_demo'):
        return 'Demo'
    if weather_data.get('is_mock'):
        return 'Mock'
    return ''


def is_live_observation(weather_data):
    """允许真实主、备用源展示实况；演示和来源不明的记录不能进入生产缓存。"""
    return (
        isinstance(weather_data, dict)
        and not weather_data.get('is_mock') and not weather_data.get('is_demo')
        and weather_source_label(weather_data) in ('QWeather', 'Open-Meteo')
        and parse_finite_number(weather_data.get('temperature')) is not None
    )


def is_qweather_online_weather(weather_data):
    """健康风险只认和风实况。热行动等业务还需自行校验必填字段。"""
    if not is_live_observation(weather_data):
        return False
    # 旧实况可以只有气温，日极值获取失败时允许为空。已提供的观测仍须有效。
    if 'humidity' in weather_data and parse_finite_number(weather_data['humidity']) is None:
        return False
    for field in ('temperature_max', 'temperature_min'):
        value = weather_data.get(field)
        if value is not None and parse_finite_number(value) is None:
            return False
    return weather_source_label(weather_data) == 'QWeather'


def observed_aqi(value):
    """沿用和风空气质量输入范围，供阈值判断的测量值保留原精度。"""
    number = parse_finite_number(value)
    return number if number is not None and 0 <= number <= 500 else None


def observed_pm25(value):
    """实测浓度允许为零，负值和不可解析值视为缺测。"""
    number = parse_finite_number(value)
    return number if number is not None and number >= 0 else None


def observed_air_quality(weather):
    """保留源数据中已有的字段。供应商标记为估算的占位值不属于实测。"""
    measured = {}
    for key, parse in (('aqi', observed_aqi), ('pm25', observed_pm25)):
        if key in weather:
            raw = weather[key]
            number = None if weather.get('aqi_estimated') else parse(raw)
            measured[key] = raw if type(raw) is int and number is not None else number
    return measured


def condition_text(value):
    """供应商文本和旧缓存都可能缺项，不能从缺失描述推断晴雨。"""
    return value.strip() if isinstance(value, str) and value.strip() else '未知'


def current_observation(payload):
    """从供应商或历史缓存读取真实观测，保留原载荷和字段可选性。"""
    if not is_live_observation(payload):
        return None
    observation = {**payload, **observed_air_quality(payload)}
    if 'weather_condition' in observation:
        observation['weather_condition'] = condition_text(payload['weather_condition'])
    return observation


def openmeteo_condition(weather_code, default='多云'):
    """Open-Meteo 天气代码转中文描述"""
    weather_map = {
        0: '晴', 1: '晴', 2: '多云', 3: '阴',
        45: '雾', 48: '雾', 51: '小雨', 53: '中雨', 55: '大雨',
        61: '小雨', 63: '中雨', 65: '大雨', 71: '小雪', 73: '中雪', 75: '大雪',
        80: '阵雨', 81: '阵雨', 82: '暴雨', 95: '雷阵雨', 96: '雷雨夹冰雹', 99: '强雷雨'
    }
    code = parse_finite_number(weather_code)
    if code is None or not code.is_integer():
        return default
    return weather_map.get(int(code), default)


def forecast_extremes(day):
    """完整日极值必须成对可读且最高不低于最低。"""
    high = parse_finite_number(day.get('temperature_max'))
    low = parse_finite_number(day.get('temperature_min'))
    if high is None or low is None or high < low:
        return None
    return high, low


def is_live_forecast_day(day):
    """通用预报接受单源和融合结果。历史均温记录不必补造日极值。"""
    if not isinstance(day, dict) or day.get('is_mock') or day.get('is_demo'):
        return False
    if day.get('data_source') not in ('QWeather', 'Open-Meteo', 'QWeather+Open-Meteo'):
        return False
    if day.get('temperature_max') is None and day.get('temperature_min') is None:
        return any(parse_finite_number(day.get(key)) is not None
                   for key in ('temperature_ensemble_mean', 'temperature_mean'))
    return forecast_extremes(day) is not None


def is_qweather_forecast_day(day):
    """严格预报逐日核验来源和四个数值。天数和日期连续性由调用方按窗口检查。"""
    return (
        isinstance(day, dict) and day.get('data_source') == 'QWeather'
        and not day.get('is_mock') and not day.get('is_demo')
        and forecast_extremes(day) is not None
        and parse_finite_number(day.get('temperature_mean')) is not None
        and parse_finite_number(day.get('humidity')) is not None
    )
