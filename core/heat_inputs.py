"""单独核对实况、预报日、未来小时与空气资料的来源和时间。"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
import re
from zoneinfo import ZoneInfo

from core.time_utils import utcnow


LOCAL = ZoneInfo("Asia/Shanghai")
# 本地审阅时使用的工程有效期，不代表供应商承诺或医学阈值。
CURRENT_LIMIT = timedelta(hours=2)
DAILY_LIMIT = timedelta(hours=12)
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?"
    r"(?:Z|[+-](?:(?:0[0-9]|1[0-3]):[0-5][0-9]|14:00))"
)
_DECIMAL = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?")


def measurement(raw, low=-90, high=65):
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
    if not isinstance(raw, str) or not _TIMESTAMP.fullmatch(raw) or raw.endswith('-00:00'):
        return None
    try:
        return datetime.fromisoformat(raw.replace('Z', '+00:00')).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def recent(raw, at=None, limit=CURRENT_LIMIT):
    at = at or utcnow()
    stamp = parse_stamp(raw)
    return stamp is not None and timedelta(0) <= at - stamp <= limit


def trusted(data):
    if not isinstance(data, dict) or any(
        data.get(key, False) is not False for key in ('is_mock', 'is_demo', 'is_stale')
    ):
        return False
    sources = [data[k] for k in ('data_source', 'source') if k in data]
    return bool(sources) and all(s == 'QWeather' for s in sources)


def observed_temperature(data, at):
    if not trusted(data) or not recent(data.get('observed_at'), at):
        return None
    return measurement(data.get('temperature'))


def air_available(data, at=None):
    """空气资料单独取时。无观测时间、标准不同或有估算标记时不能用于个人评估。"""
    return (
        trusted(data) and data.get('air_quality_available') is True
        and recent(data.get('air_observed_at'), at or utcnow())
        and data.get('aqi_standard') == 'cn-mee'
        and data.get('aqi_estimated', False) is False
        and data.get('air_quality_estimated', False) is False
        and measurement(data.get('aqi'), 0, 500) is not None
    )


def daily_range(data, at):
    if not trusted(data) or (
        data.get('temperature_range_source') != 'daily'
        or data.get('temperature_estimated', False) is not False
        or data.get('temperature_range_date') != at.astimezone(LOCAL).date().isoformat()
        or not recent(data.get('temperature_range_updated_at'), at, DAILY_LIMIT)
    ):
        return None
    low, high = measurement(data.get('temperature_min')), measurement(data.get('temperature_max'))
    return (low, high) if low is not None and high is not None and low <= high else None


def heat_ready(data, day=None, at=None):
    """只有同一当地日的实况和日预报可以组成当天的热环境参考。"""
    at = at or utcnow()
    today = at.astimezone(LOCAL).date()
    return (
        (day is None or day == today)
        and observed_temperature(data, at) is not None
        and parse_stamp(data.get('observed_at')).astimezone(LOCAL).date() == today
        and measurement(data.get('humidity'), 0, 100) is not None
        and daily_range(data, at) is not None
    )


def hot_threshold():
    from flask import current_app, has_app_context

    value = current_app.config.get('HEAT_HOT_DAY_THRESHOLD', 35) if has_app_context() else 35
    threshold = measurement(value, 0, 65)
    return threshold if threshold is not None and threshold > 0 else None


def heat_notice(data, at=None):
    """只显示各自通过校验的信号。实况不依赖日极值，小时段永远不冒充日极值。"""
    now = at or utcnow()
    t = observed_temperature(data, now)
    bounds = daily_range(data, now)
    # 当日参考线与小程序和推送一致。可配的连续天数判定线仅用于跨日计算。
    threshold = 35
    if t is not None and t >= threshold:
        stamp = parse_stamp(data['observed_at']).astimezone(LOCAL)
        daily = f'，今日预报最高 {bounds[1]:g}°C' if bounds and bounds[1] >= threshold else ''
        return f'实况 {stamp:%m月%d日 %H:%M} 为 {t:g}°C{daily}，达到站内高温参考线'
    if bounds and bounds[1] >= threshold:
        return f'今日预报最高 {bounds[1]:g}°C，达到站内高温参考线'
    if (trusted(data) and data.get('temperature_range_source') == 'hourly'
            and recent(data.get('temperature_range_updated_at'), now)):
        hours = data.get('temperature_range_hours')
        if not isinstance(hours, list) or not 4 <= len(hours) <= 24:
            return None
        previous = None
        peaks = []
        for row in hours:
            if not isinstance(row, list) or len(row) != 2:
                return None
            when, value = parse_stamp(row[0]), measurement(row[1])
            if (not when or value is None or
                    (previous is not None and when - previous != timedelta(hours=1))):
                return None
            previous = when
            if now <= when <= now + timedelta(hours=24) and value >= threshold:
                peaks.append((value, when))
        if peaks:
            value, when = max(peaks)
            return f'小时预报中，{when.astimezone(LOCAL):%m月%d日 %H:%M} 可能达到 {value:g}°C'
    return None


@dataclass(frozen=True)
class HeatWindow:
    """仅区分 0、1、2、3、4、5 天及以上，最后一种已使连热分项饱和。"""
    minimum: int
    maximum: int


def _day_of(stamp):
    return parse_stamp(stamp).astimezone(LOCAL).date()


def _point(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def _temperature(value):
    return type(value) in (float, int) and measurement(value) is not None


def _checked_history(entries, site, now):
    """历史只接受同点、带时刻的独立记录。不能从无来源的日表补齐。"""
    series = {}
    if not isinstance(entries, list) or len(entries) > 5 or not _point(site):
        return {}
    today = now.astimezone(LOCAL).date()
    for row in entries:
        if (not isinstance(row, dict) or row.get('site') != site or row.get('source') != 'QWeather'
                or type(row.get('version')) is not int or row['version'] != 2):
            return {}
        day = None
        if 'observed_temp' in row:
            checked = parse_stamp(row.get('observed_checked_at'))
            if (not checked or checked > now or not _temperature(row.get('observed_temp'))
                    or not recent(row.get('observed_at'), checked)):
                return {}
            day = checked.astimezone(LOCAL).date()
            if _day_of(row['observed_at']) != day:
                return {}
        if 'forecast_high' in row:
            checked = parse_stamp(row.get('forecast_checked_at'))
            if (not checked or checked > now or not _temperature(row.get('forecast_high'))
                    or not _temperature(row.get('forecast_low'))
                    or row['forecast_high'] < row['forecast_low']
                    or type(row.get('conflict', False)) is not bool
                    or not recent(row.get('updated_at'), checked, DAILY_LIMIT)):
                return {}
            stamp = checked.astimezone(LOCAL).date()
            if day and day != stamp:
                return {}
            day = stamp
        if not day or day in series or row.get('date') != day.isoformat():
            return {}
        if 0 <= (today - day).days <= 4:
            series[day] = row
    return series


def record_heat_day(current, previous, at=None):
    """实况峰值和末次日预报各自验时。短暂转入备用源时保留历史，禁止跨点串用。"""
    now = at or utcnow()
    site = current.get('weather_point_hash') if trusted(current) else None
    if not _point(site):
        old_site = (
            previous[0].get('site') if isinstance(previous, list)
            and previous and isinstance(previous[0], dict) else None
        )
        return list(_checked_history(previous, old_site, now).values())
    series = _checked_history(previous, site, now)
    today = now.astimezone(LOCAL).date()
    row = dict(series.get(today, {
        'version': 2, 'source': 'QWeather', 'site': site, 'date': today.isoformat(),
    }))
    temp = observed_temperature(current, now)
    if (temp is not None and _day_of(current['observed_at']) == today
            and ('observed_temp' not in row or temp > row['observed_temp'])):
        row.update(observed_temp=temp, observed_at=current['observed_at'], observed_checked_at=now.isoformat())
    daily = daily_range(current, now)
    if daily:
        raw = current['temperature_range_updated_at']
        update = parse_stamp(raw)
        old = parse_stamp(row.get('updated_at'))
        if not old or update > old:
            row.update(forecast_low=daily[0], forecast_high=daily[1], updated_at=raw,
                       forecast_checked_at=now.isoformat(), conflict=False)
        elif update == old and daily != (row['forecast_low'], row['forecast_high']):
            row['conflict'] = True
    if 'observed_temp' in row or 'forecast_high' in row:
        series[today] = row
    return [series[d] for d in sorted(series)]


def align_daily(current, history, at=None):
    """同一更新时刻数值不一时暂停。较旧响应到达时仍使用已核实且未过期的新版。"""
    now = at or utcnow()
    recovering = (trusted(current) and current.get('temperature_range_source') == 'conflict'
                  and current.get('temperature_estimated', False) is False
                  and current.get('temperature_range_date') == now.astimezone(LOCAL).date().isoformat()
                  and recent(current.get('temperature_range_updated_at'), now, DAILY_LIMIT))
    if not recovering and not daily_range(current, now):
        return current
    series = _checked_history(history, current.get('weather_point_hash'), now)
    row = series.get(now.astimezone(LOCAL).date())
    if not row or not recent(row.get('updated_at'), now, DAILY_LIMIT):
        return current
    if row.get('conflict'):
        return dict(current, temperature_range_source='conflict', temperature_min=None, temperature_max=None,
                    temperature_range_updated_at=row['updated_at'])
    if parse_stamp(row['updated_at']) > parse_stamp(current['temperature_range_updated_at']):
        return dict(current, temperature_range_source='daily', temperature_range_updated_at=row['updated_at'],
                    temperature_min=row['forecast_low'], temperature_max=row['forecast_high'])
    return current


def heat_window(today_max, history=(), site=None, at=None):
    """这是连续快照达线的范围，不能作为历史逐日实测最高温序列。"""
    now = at or utcnow()
    threshold = hot_threshold()
    high = measurement(today_max)
    if high is None or threshold is None:
        raise ValueError('今日高温依据不完整')
    series = _checked_history(history, site, now)
    today = now.astimezone(LOCAL).date()
    high = max(high, series.get(today, {}).get('observed_temp', high))
    if high < threshold:
        return HeatWindow(0, 0)
    lower = 1
    for offset in range(1, 5):
        row = series.get(today - timedelta(days=offset), {})
        values = [row[key] for key in ('observed_temp', 'forecast_high')
                  if key in row and (key != 'forecast_high' or not row.get('conflict'))]
        # 任一项达线即可确认。只有两项均在且都没达线时，才能截断上界。
        if any(value >= threshold for value in values):
            if lower == offset:
                lower += 1
        elif len(values) == 2:
            return HeatWindow(lower, offset)
    return HeatWindow(lower, 5)


def checked_weather(data, day=None, at=None):
    """筛掉未确认时刻的空气、未标明单位的风速和非有限数，保留独立热环境输入。"""
    now = at or utcnow()
    if not heat_ready(data, day, now):
        return None
    clean = dict(data)
    for key in ('temperature', 'temperature_min', 'temperature_max'):
        clean[key] = measurement(data[key])
    clean['humidity'] = measurement(data['humidity'], 0, 100)
    clean['wind_speed'] = (
        measurement(data.get('wind_speed'), 0, 150) if data.get('wind_speed_unit') == 'm/s' else None
    )
    clean['pressure'] = measurement(data.get('pressure'), 100, 1200)
    clean['air_quality_available'] = air_available(data, now)
    if clean['air_quality_available']:
        clean['aqi'] = measurement(data.get('aqi'), 0, 500)
        clean['pm25'] = measurement(data.get('pm25'), 0, 5000)
    else:
        clean['aqi'] = clean['pm25'] = None
        clean.pop('air_quality', None)
    return clean


def outdoor_notices(data, at=None):
    """低温和风与热分并列呈现。日最低温不能单独定义寒潮或道路结冰。"""
    now = at or utcnow()
    t = observed_temperature(data, now)
    bounds = daily_range(data, now)
    result = {}
    if t is not None and t <= 5:
        daily = f'，今日预报最低 {bounds[0]:g}°C' if bounds and bounds[0] <= 5 else ''
        result['cold'] = f'实况气温 {t:g}°C{daily}。注意保暖，出门前核对路面和接送安排。'
    elif bounds and bounds[0] <= 5:
        result['cold'] = f'今日预报最低 {bounds[0]:g}°C。备好衣物，先核对来回时段的气温。'
    if t is not None and data.get('wind_speed_unit') == 'm/s':
        speed = measurement(data.get('wind_speed'), 0, 150)
        if speed is not None and speed > 10:
            result['wind'] = f'实况风速 {speed:.1f} m/s。请核对当地大风预警和沿途情况。'
    return result
