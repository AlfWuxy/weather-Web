"""把逐小时预报整理成降雨时间轴。小时缺测不会导致其他列前移或跨缺口拼接雨窗。"""
from datetime import datetime, time, timedelta

from core.weather_values import openmeteo_condition
from utils.parsers import parse_finite_number


_RAIN_THRESHOLD = 40.0


def _hour(stamp: object) -> datetime | time | None:
    if not isinstance(stamp, str):
        return None
    try:
        if len(stamp) == 5 and stamp[2] == ':':
            return time.fromisoformat(stamp)
        if 'T' in stamp:
            return datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return None


def _next_hour(previous: datetime | time, current: datetime | time) -> bool:
    # 旧格式只有时分，可以跨午夜。带日期的记录必须分别核对真实日期和时差。
    if isinstance(previous, time) and isinstance(current, time):
        return (previous.hour + 1) % 24 == current.hour and previous.minute == current.minute
    if isinstance(previous, datetime) and isinstance(current, datetime):
        return (previous.tzinfo is None) == (current.tzinfo is None) and current - previous == timedelta(hours=1)
    return False


def _risk_level(probability):
    if probability is None:
        return None
    if probability >= 70:
        return '高'
    return '中' if probability >= _RAIN_THRESHOLD else '低'


def build_precipitation_nowcast(hourly, hours):
    """按原值分级，按一位小数的显示概率判断降雨窗口。并列峰值取最早一帧。"""
    times = hourly.get('time')
    timeline = []
    windows = []
    window = None
    last_hour = None
    peak = None

    def sample(field, index):
        values = hourly.get(field)
        if isinstance(values, list) and index < len(values):
            return parse_finite_number(values[index])
        return None

    for i, stamp in enumerate(times[:hours] if isinstance(times, list) else []):
        instant = _hour(stamp)
        if instant is None:
            window = None
            continue
        if last_hour is not None and not _next_hour(last_hour, instant):
            window = None
        last_hour = instant

        probability = sample('precipitation_probability', i)
        if probability is not None and not 0 <= probability <= 100:
            probability = None
        displayed = round(probability, 1) if probability is not None else None
        amount = sample('precipitation', i)
        temperature = sample('temperature_2m', i)
        frame = {
            'time': stamp,
            'precipitation_probability': displayed,
            'precipitation_mm': round(amount, 2) if amount is not None and amount >= 0 else None,
            'temperature': round(temperature, 1) if temperature is not None else None,
            'condition': openmeteo_condition(sample('weather_code', i), default='未知'),
            'risk_level': _risk_level(probability),
        }
        timeline.append(frame)
        if displayed is not None and (peak is None or displayed > peak['precipitation_probability']):
            peak = frame
        if displayed is None or displayed < _RAIN_THRESHOLD:
            window = None
        elif window is None:
            window = {'start_time': stamp, 'end_time': stamp, 'max_probability': displayed}
            windows.append(window)
        else:
            window['end_time'] = stamp
            window['max_probability'] = max(window['max_probability'], displayed)

    if peak is None:
        timeline = []
    return {
        'available': bool(timeline),
        'timeline': timeline,
        'peak': peak,
        'rain_window': windows[0] if windows else None,
        'rain_windows': windows,
        'rain_probability_threshold': _RAIN_THRESHOLD,
        'replay': {'frame_interval_minutes': 60, 'total_frames': len(timeline)},
    }
