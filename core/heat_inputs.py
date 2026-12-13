"""为热、冷和空气提示分别核验实况与本地日预报，避免借用另一个来源的时刻。"""

from datetime import datetime, timedelta, timezone
import math
import re
from zoneinfo import ZoneInfo

from core.time_utils import utcnow

LOCAL = ZoneInfo('Asia/Shanghai')
# 沿用本地审阅的工程时效，不能解释成医学阈值或供应商保证。
CURRENT_LIMIT = timedelta(hours=2)
DAILY_LIMIT = timedelta(hours=12)
HOT_DAY_C = 35.0
COLD_DAY_C = 5.0
_TIMESTAMP = re.compile(
    r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?'
    r'(?:Z|[+-](?:(?:0[0-9]|1[0-3]):[0-5][0-9]|14:00))'
)
_DECIMAL = re.compile(r'[+-]?[0-9]+(?:\.[0-9]+)?')


def measurement(raw, low=-90, high=60):
    """拒绝布尔值、缺测码、非有限数和越界数。"""
    if type(raw) is str:
        if len(raw) > 32 or not _DECIMAL.fullmatch(raw):
            return None
    elif type(raw) not in (float, int):
        return None
    try:
        value = float(raw)
    except (ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and low <= value <= high else None


def parse_stamp(raw):
    """实况与预报都要求明确时区，不把无偏移日期推断成当地午夜。"""
    if isinstance(raw, str):
        if len(raw) > 32 or not _TIMESTAMP.fullmatch(raw) or raw.endswith('-00:00'):
            return None
        try:
            raw = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        except ValueError:
            return None
    if not isinstance(raw, datetime) or raw.tzinfo is None:
        return None
    try:
        return raw.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def recent(raw, at=None, limit=CURRENT_LIMIT):
    at = utcnow() if at is None else parse_stamp(at)
    stamp = parse_stamp(raw)
    return at is not None and stamp is not None and timedelta(0) <= at - stamp <= limit


def trusted(data):
    """只接受站内支持的明确来源，互相矛盾的别名不能覆盖。"""
    if not isinstance(data, dict) or any(
        data.get(key, False) is not False for key in ('is_mock', 'is_demo', 'is_stale')
    ) or type(data.get('is_forecast', False)) is not bool:
        return False
    if (data.get('error') or data.get('negative_cache') or data.get('success', True) is not True
            or data.get('available', True) is not True or data.get('data_tier') in ('mock', 'demo', 'stale', 'unavailable')
            or data.get('temperature_unit', '°C') != '°C'):
        return False
    sources = [data[k] for k in ('data_source', 'source') if k in data]
    return bool(sources) and sources[0] in ('QWeather', 'Open-Meteo') and all(
        s == sources[0] for s in sources
    )


def wind_speed_ms(data):
    """裸 wind_speed 没有单位时不推断。双写时允许 0.01 m/s 以内的舍入误差。"""
    if not isinstance(data, dict):
        return None
    explicit = data.get('wind_speed_ms')
    parsed = measurement(explicit, 0, 150)
    if explicit is not None and parsed is None:
        return None
    raw, unit = data.get('wind_speed'), data.get('wind_speed_unit')
    if raw is None or unit is None:
        return parsed
    if unit not in ('m/s', 'km/h'):
        return None
    divisor = 3.6 if unit == 'km/h' else 1.0
    speed = measurement(raw, 0, 150 * divisor)
    if speed is None:
        return None
    converted = speed / divisor
    if parsed is None:
        return converted
    return parsed if math.isclose(converted, parsed, abs_tol=0.01) else None


def observed_temperature(data, at=None):
    """只校验气温自身。失效空气和无日极值不应抹掉一次有效实况。"""
    if not trusted(data) or data.get('is_forecast') or not recent(data.get('observed_at'), at):
        return None
    return measurement(data.get('temperature'))


def verified_air(data):
    """空气单独验时和验标准，且继承全站空气质量能力检查。"""
    from core.weather import is_air_quality_available

    now = utcnow()
    return (
        observed_temperature(data, now) is not None
        and data.get('air_quality_available') is True
        and data.get('aqi_standard') == 'cn-mee'
        and recent(data.get('air_observed_at'), now)
        and data.get('aqi_estimated', False) is False
        and data.get('air_quality_estimated', False) is False
        and measurement(data.get('aqi'), 0, 500) is not None
        and measurement(data.get('pm25'), 0, 1000) is not None
        and is_air_quality_available(data)
    )


def daily_extremes(data, at=None):
    """当天日预报须有独立更新时刻。小时极值和旧缓存不能当成日范围。"""
    now = utcnow() if at is None else parse_stamp(at)
    if (not now or not trusted(data) or data.get('temperature_range_source') != 'daily'
            or data.get('temperature_estimated', False) is not False
            or data.get('temperature_range_date') != now.astimezone(LOCAL).date().isoformat()
            or not recent(data.get('temperature_range_updated_at'), now, DAILY_LIMIT)):
        return None, None
    low, high = measurement(data.get('temperature_min')), measurement(data.get('temperature_max'))
    if (low is None or high is None or high < low
            or (data.get('tmax') is not None and measurement(data['tmax']) != high)
            or (data.get('tmin') is not None and measurement(data['tmin']) != low)):
        return None, None
    return low, high


def heat_ready(data, day=None, at=None):
    """同一当地日的实况与日预报才可合成。跨午夜仍可分别显示两条独立提示。"""
    now = utcnow() if at is None else parse_stamp(at)
    if now is None or observed_temperature(data, now) is None:
        return False
    today = now.astimezone(LOCAL).date()
    return (
        (day is None or day == today)
        and parse_stamp(data['observed_at']).astimezone(LOCAL).date() == today
        and measurement(data.get('humidity'), 0, 100) is not None
        and daily_extremes(data, now)[0] is not None
    )


def _hourly_peak(data, now):
    """小时温度限未来 24 小时，连续同源同起报。跨日显示具体时间，不回填今日最高。"""
    if not trusted(data):
        return None
    from core.weather_evidence import normalize_hours

    source = data.get('data_source', data.get('source'))
    hourly = data.get('temperature_range_source') == 'hourly'
    issue = data.get('temperature_range_updated_at') if hourly else None
    rows = data.get('hourly_series')
    if hourly and (rows is None or rows == []):
        pairs = data.get('temperature_range_hours')
        if not isinstance(pairs, list) or not 4 <= len(pairs) <= 24:
            return None
        if not all(isinstance(r, list) and len(r) == 2 for r in pairs):
            return None
        rows = [{'time': t, 'temperature': value, 'data_source': source} for t, value in pairs]
    if not isinstance(rows, list) or not 4 <= len(rows) <= 24:
        return None
    series = []
    for row in rows:
        if not isinstance(row, dict) or row.get('data_source') != source:
            return None
        if issue is not None and parse_stamp(row.get('update_time', issue)) != parse_stamp(issue):
            return None
        series.append({'update_time': issue, **row})
    peaks = []
    for row in normalize_hours(series, at=now):
        when, value = parse_stamp(row['time']), row['temperature']
        if now <= when <= now + timedelta(hours=24) and value >= HOT_DAY_C:
            peaks.append((value, when))
    return max(peaks, default=None)


def feels_hot_detail(t, humidity, speed):
    """核对同一时刻的体感。只作站内提示，绝不把空气温度的预报名称套到体感上。"""
    from core.normalization import apparent_temperature_c, rothfusz_heat_index_c

    if t is None or t >= HOT_DAY_C:
        return None
    apparent = apparent_temperature_c(t, humidity, speed)
    if apparent is not None:
        if apparent >= HOT_DAY_C:
            return f'气温 {t:g}°C，无辐射体感约 {apparent:.1f}°C'
        return None
    hi = rothfusz_heat_index_c(t, humidity)
    if hi['domain_valid'] and hi['heat_index_c'] >= HOT_DAY_C:
        return f"气温 {t:g}°C，阴凉轻风下热指数约 {hi['heat_index_c']:.1f}°C"
    if hi['reason'] == 'outside_display_range':
        return f'气温 {t:g}°C，温湿组合超出热指数显示范围'
    return None


def heat_notice(data, at=None):
    """实况、日预报、未来小时分别校验。35°C 是站内提示参考线。"""
    now = utcnow() if at is None else parse_stamp(at)
    if now is None:
        return None
    t = observed_temperature(data, now)
    _, high = daily_extremes(data, now)
    signals = []
    if t is not None and t >= HOT_DAY_C:
        stamp = parse_stamp(data['observed_at']).astimezone(LOCAL)
        signals.append(f'实况 {stamp:%m月%d日 %H:%M} 为 {t:g}°C')
    if high is not None and high >= HOT_DAY_C:
        signals.append(f'今日预报最高 {high:g}°C')
    extra = feels_hot_detail(t, measurement(data.get('humidity'), 0, 100), wind_speed_ms(data)) if t is not None else None
    context = ''
    if extra:
        stamp = parse_stamp(data['observed_at']).astimezone(LOCAL)
        context = f'实况 {stamp:%m月%d日 %H:%M} {extra}。'
    if signals:
        return context + '，'.join(signals) + '，达到站内高温参考线。出门前请核对往返时段的气温。'
    peak = _hourly_peak(data, now)
    if peak:
        value, when = peak
        return context + f'小时预报中，{when.astimezone(LOCAL):%m月%d日 %H:%M} 可能达到 {value:g}°C。请核对外出时段。'
    return context + '请核对往返时段的体感、日晒和休息条件。' if context else None


def outdoor_notices(data, at=None):
    """低温与强风提示只描述室外条件，风寒不等于实测气温或路面温度。"""
    from core.normalization import wind_chill_c

    now = utcnow() if at is None else parse_stamp(at)
    if now is None:
        return {}
    t = observed_temperature(data, now)
    low, _ = daily_extremes(data, now)
    speed = wind_speed_ms(data) if t is not None else None
    chill = wind_chill_c(t, speed)
    result = {}
    signals = []
    if t is not None and (t <= COLD_DAY_C or (chill is not None and chill <= COLD_DAY_C)):
        stamp = parse_stamp(data['observed_at']).astimezone(LOCAL)
        signals.append(f'实况 {stamp:%m月%d日 %H:%M} 气温 {t:g}°C')
        if chill is not None and chill < t:
            signals.append(f'风寒体感约 {chill:.1f}°C')
    if low is not None and low <= COLD_DAY_C:
        signals.append(f'今日预报最低 {low:g}°C')
    if signals:
        result['cold'] = '，'.join(signals) + '。准备保暖衣物，出门前核对路况和接送安排。'
    if speed is not None and speed > 10.0:
        result['wind'] = f'实况风速 {speed:.1f} m/s。请核对当地大风预警和沿途情况。'
    return result
