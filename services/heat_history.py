"""都昌县公共点的近期温差，及单列的 ERA5-Land 气候阈值研究对照。

窗口以末日标记，采用固定 UTC+08 的本地自然日。这里没有个人位置、医学分级或推送开关。
"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta, timezone
from email.utils import parsedate_to_datetime
from fractions import Fraction
from math import asin, cos, radians, sin, sqrt
from threading import Lock
from time import monotonic

import requests
from flask import current_app, has_app_context

from config import DEFAULT_LOCATION
from core.heat_inputs import parse_stamp
from core.time_utils import utcnow
from core.weather_evidence import om_has_units, point_hash


# 私有地点、会员备注或其他动态配置不能改变请求坐标或气候参照的空间身份。
_POINT = '116.20,29.27'
_POINT_HASH = point_hash(_POINT)
_SOURCE = 'Open-Meteo'
_URL = 'https://api.open-meteo.com/v1/forecast'
_ZONE = 'Asia/Shanghai'
_LOCAL = timezone(timedelta(hours=8))
_DAY = timedelta(days=1)
_TTL = timedelta(minutes=30)
_FIELDS = ('temperature_2m_min', 'temperature_2m_max')
_DAYS = 32
_PRODUCT = 'forecast_best_match_past_days'
_HISTORY = dict(
    source=_SOURCE, product=_PRODUCT, weather_point_hash=_POINT_HASH,
    timezone=_ZONE, utc_offset_seconds=28800, temperature_unit='°C', update_time_kind='retrieved',
)
_ALLOWED = frozenset({
    'latitude', 'longitude', 'timezone', 'utc_offset_seconds', 'timezone_abbreviation',
    'generationtime_ms', 'elevation', 'daily', 'daily_units',
})

# 仅接收天气服务自身的归一化字段与核验用元数据，拦截混入的档案、地址或任意备注。
_FORECAST_FIELDS = frozenset({
    'date', 'forecast_date', 'data_source', 'source', 'model', 'is_test', 'is_mock', 'is_demo',
    'is_stale', 'is_forecast', 'temperature_estimated', 'data_tier', 'error', 'negative_cache',
    'forecast_point_hash', 'weather_point_hash', 'location_code', 'location',
    'grid_latitude', 'grid_longitude', 'elevation', 'timezone', 'utc_offset_seconds',
    'update_time', 'update_time_kind', 'fetched_at', 'expires_at', 'temperature_unit',
    'temperature_min', 'temperature_max', 'temperature_mean', 'temp_min', 'temp_max',
    'condition', 'condition_night', 'humidity', 'wind_dir', 'wind_speed', 'wind_speed_unit',
    'uv_index', 'sunrise', 'sunset', 'precip_probability', 'precip_probability_unit',
    'precip_probability_kind', 'precipitation_mm', 'precipitation_unit', 'temperature_mean_kind',
})


def _local(value):
    stamp = parse_stamp(value)
    if stamp is not None and 1941 <= stamp.year <= 9998:
        return stamp.astimezone(_LOCAL)
    return None


def _fresh(stamp, at):
    return (stamp is not None and stamp.date() == at.date()
            and timedelta(0) <= at - stamp < _TTL)


def _number(value, low, high):
    return type(value) in (int, float) and low <= value <= high


def _grid_valid(lat, lon):
    if not _number(lat, 29, 30) or not _number(lon, 116, 117):
        return False
    y, x, a, b = map(radians, (lat, lon, 29.27, 116.20))
    d = sin((a - y) / 2) ** 2 + cos(a) * cos(y) * sin((b - x) / 2) ** 2
    # 工程上排除明显偏离县参考点的返回格点，不推断水陆、村落或站点代表性。
    return 2 * 6371.0088 * asin(sqrt(d)) <= 10


def _daily_proxy(row, expected):
    if not isinstance(row, dict) or row.get('date') != expected.isoformat():
        return None
    lo, hi = row.get('temperature_min'), row.get('temperature_max')
    if not _number(lo, -90, 60) or not _number(hi, -90, 60) or lo > hi:
        return None
    # 按原始十进制值计算，避免只因舍入产生接近零的正 EHF。
    return (Fraction(str(lo)) + Fraction(str(hi))) / 2


def _as_history(payload, received):
    if (not om_has_units(payload, 'daily', *_FIELDS) or payload.keys() - _ALLOWED
            or type(payload.get('utc_offset_seconds')) is not int
            or payload.get('timezone_abbreviation', 'GMT+8') not in ('GMT+8', 'CST', '+08')
            or not _grid_valid(payload.get('latitude'), payload.get('longitude'))
            or not _number(payload.get('elevation'), -500, 9000)
            or not _number(payload.get('generationtime_ms', 0), 0, 600000)):
        return None
    values = payload.get('daily')
    if (not isinstance(values, dict) or values.keys() != {'time', *_FIELDS}
            or values.keys() != payload['daily_units'].keys()
            or any(not isinstance(a, list) or len(a) != _DAYS + 1 for a in values.values())):
        return None
    rows = [
        dict(date=day, temperature_min=lo, temperature_max=hi)
        for day, lo, hi in zip(values['time'], values[_FIELDS[0]], values[_FIELDS[1]], strict=True)
    ]
    # 今天同时出现在两次请求中。只核对重叠日，不把今天作为完整的历史日。
    result = dict(
        **_HISTORY, status='ok', reason=None, target_start=received.date().isoformat(),
        fetched_at=received.isoformat(), grid_latitude=payload['latitude'],
        grid_longitude=payload['longitude'], elevation=payload['elevation'],
        days=rows[:-1], today_anchor=rows[-1],
    )
    return result if _history_means(result, received) is not None else None


def _history_means(history, at):
    if (not isinstance(history, dict) or history.get('status') != 'ok'
            or history.keys() != _HISTORY.keys() | {
                'status', 'reason', 'target_start', 'fetched_at', 'grid_latitude', 'grid_longitude',
                'elevation', 'days', 'today_anchor',
            }
            or history['reason'] is not None or history['target_start'] != at.date().isoformat()
            or any(history[k] != v for k, v in _HISTORY.items())
            or type(history['utc_offset_seconds']) is not int
            or not isinstance(history['fetched_at'], str) or not _fresh(_local(history['fetched_at']), at)
            or not _grid_valid(history['grid_latitude'], history['grid_longitude'])
            or not _number(history['elevation'], -500, 9000)
            or not isinstance(history['days'], list) or len(history['days']) != _DAYS):
        return None
    means = []
    for i, row in enumerate([*history['days'], history['today_anchor']]):
        proxy = _daily_proxy(row, at.date() + (i - _DAYS) * _DAY)
        if proxy is None or row.keys() != {'date', 'temperature_min', 'temperature_max'}:
            return None
        means.append(proxy)
    return means[:-1]


def _fetch(today):
    params = dict(
        longitude=116.20, latitude=29.27, cell_selection='land', timezone=_ZONE,
        daily=','.join(_FIELDS), past_days=_DAYS, forecast_days=1,
        temperature_unit='celsius', timeformat='iso8601',
    )
    try:
        response = requests.get(
            _URL, params=params, headers={'Accept': 'application/json', 'Cache-Control': 'no-cache'},
            timeout=(3, 6), allow_redirects=False,
        )
        if (response.status_code != 200 or 'Warning' in response.headers
                or response.headers.get('Content-Type', '').partition(';')[0].strip().lower()
                != 'application/json'):
            return None
        received = _local(utcnow())
        # HTTP 应答时间只用于排查代理旧缓存，不能当作模型预报的起报时间。
        server = _local(parsedate_to_datetime(response.headers.get('Date', '')))
        age = response.headers.get('Age', '0')
        if (not received or not server or received.date() != today or server.date() != today
                or not isinstance(age, str) or not age.isascii() or not age.isdecimal()
                or int(age) >= 300 or not 0 <= (received - server).total_seconds() < 300):
            return None
        return _as_history(response.json(), received)
    except (requests.RequestException, TypeError, ValueError, OverflowError, OSError, RecursionError):
        return None


def _unavailable(reason):
    return dict(status='unavailable', source=None, reason=reason, fetched_at=None, days=[])


def public_heat_history(location, target_start):
    """显式启用后只取今天的公共点历史，不追补过往已发布日或替换服务地点。"""
    if (not has_app_context() or current_app.config.get('HEAT_HISTORY_ENABLED') is not True
            or current_app.config.get('DEMO_MODE', False) is not False):
        return _unavailable('disabled')
    configured = (current_app.config.get('QWEATHER_CANONICAL_LOCATION')
                  or current_app.config.get('DEFAULT_LOCATION'))
    if (DEFAULT_LOCATION != _POINT or configured != _POINT or type(location) is not str
            or location not in ('都昌县', '都昌', _POINT)):
        return _unavailable('unsupported_point')
    now = _local(utcnow())
    if (not now or not (type(target_start) is date and target_start == now.date()
                        or type(target_start) is str and target_start == now.date().isoformat())):
        return _unavailable('not_today')

    # 缓存只在当前应用进程中有效。点位与自然日共同作为键，不复用过期结果。
    lock, cache = current_app.extensions.setdefault('heat_history_v1', (Lock(), {}))
    key = (_POINT_HASH, now.date())
    with lock:
        at = _local(utcnow())
        if not at or at.date() != now.date():
            return _unavailable('not_today')
        if cache.get('key') == key:
            value = cache.get('value')
            if _history_means(value, at) is not None:
                return deepcopy(value)
            if cache.get('retry', 0) > monotonic():
                return _unavailable('history_unavailable')
        cache.clear()
        cache['key'] = key
        value = _fetch(now.date())
        checked = _local(utcnow())
        if not checked or checked < at or _history_means(value, checked) is None:
            cache['retry'] = monotonic() + 60
            return _unavailable('history_unavailable')
        cache['value'] = value
        return deepcopy(value)


def _forecast(row, index, history, at, stamp):
    day = at.date() + index * _DAY
    if _daily_proxy(row, day) is None:
        return 'invalid_day'
    if (row.get('data_source') != _SOURCE or row.get('source', _SOURCE) != _SOURCE
            or row.get('model', 'best_match') != 'best_match'
            or row.get('is_test', False) is not False
            or row.keys() - _FORECAST_FIELDS
            or row.get('is_mock') is not False or row.get('is_demo', False) is not False
            or row.get('is_stale', False) is not False or row.get('is_forecast', True) is not True
            or row.get('temperature_estimated', False) is not False
            or row.get('data_tier') in ('demo', 'mock', 'unavailable')
            or row.get('error') or row.get('negative_cache')):
        return 'invalid_source'
    if (row.get('forecast_point_hash') != _POINT_HASH or row.get('location_code', _POINT) != _POINT
            or row.get('weather_point_hash', _POINT_HASH) != _POINT_HASH
            or row.get('location', _POINT) not in (_POINT, '都昌县', '都昌')
            or row.get('grid_latitude') != history['grid_latitude']
            or row.get('grid_longitude') != history['grid_longitude']
            or row.get('elevation', history['elevation']) != history['elevation']):
        return 'grid_mismatch'
    if (row.get('temperature_unit') != '°C' or row.get('update_time_kind') != 'retrieved'
            or row.get('timezone', _ZONE) != _ZONE or row.get('utc_offset_seconds', 28800) != 28800
            or type(row.get('utc_offset_seconds', 28800)) is not int
            or row.get('forecast_date', day.isoformat()) != day.isoformat()
            or row.get('temp_min', row['temperature_min']) != row['temperature_min']
            or row.get('temp_max', row['temperature_max']) != row['temperature_max']):
        return 'daily_metadata_mismatch'
    # 若上游标明均温为高低温中点，另验二者一致。其它气象字段不补入日温。
    avg, kind = row.get('temperature_mean'), row.get('temperature_mean_kind')
    lo, hi = row['temperature_min'], row['temperature_max']
    if (kind not in (None, 'midpoint')
            or (avg is not None and not _number(avg, lo, hi))
            or (kind == 'midpoint' and (avg is None or abs(avg - (hi + lo) / 2) > 1e-8))):
        return 'daily_mean_mismatch'
    when = _local(row.get('update_time'))
    if (not _fresh(when, at) or (index and when != stamp)
            or ('fetched_at' in row and _local(row['fetched_at']) != when)):
        return 'stale_or_mixed_batch'
    if 'expires_at' in row:
        expiry = _local(row['expires_at'])
        if not expiry or expiry <= at:
            return 'expired'
    if not index and any(row[k] != history['today_anchor'][k] for k in ('temperature_min', 'temperature_max')):
        return 'overlap_mismatch'
    return None


# 仅供研究对照。固定 +08 自然日，ERA5-Land 全年 1991–2020 共 10,958 日含八个闰日。
# 公开请求点同为都昌县，重新分析的响应格点与预报格点不同；不能移作预报产品阈值。
_REFERENCE = {
    'source': 'Open-Meteo ERA5-Land', 'baseline': '1991-2020', 'baseline_days': 10958,
    'grid_latitude': 29.300003, 'grid_longitude': 116.20001, 'elevation': 22.0,
    'available_at': '2026-12-13T11:38:15+08:00',
    'sha256': 'db55abcc36ee5177baee154e197885bab14b349caadde6ff98f594a23fba99d4',
    't95': 30.85, 't97': 31.50,
}


def _research(t3, delta, at):
    if at < _local(_REFERENCE['available_at']):
        return None
    significance = t3 - Fraction(str(_REFERENCE['t95']))
    factor = max(Fraction(1), delta)
    signed = significance * factor
    # P97 只做替代阈值的敏感性比较，不改原始 P95 定义。
    sensitivity = (t3 - Fraction(str(_REFERENCE['t97']))) * factor
    return dict(
        **_REFERENCE, status='research_only', cross_product=True, used=False,
        ehi_sig=float(significance), ehi_accl=float(delta),
        ehf_raw=float(signed), ehf_positive=float(max(0, signed)), ehf_unit='K²',
        ehf_raw_p97=float(sensitivity), ehf_severity=None,
    )


def rolling_heat(day_rows, history, at, point):
    """按 H0 至 H6 逐条返回。只接受同一公共点、同一预报供应产品和同批日值。

    最近三日与此前三十日不重叠。H3 起此前三十日也含预报日，返回计数供展示。
    逐日前推，故未来资料缺失不会改变先前已经完整的窗口。
    """
    local = _local(at)
    days = [local.date() + i * _DAY if local else None for i in range(7)]
    count = len(day_rows) if isinstance(day_rows, list) else 0
    reason = None
    if not local:
        reason = 'invalid_clock'
    elif type(point) is not str or point != _POINT or DEFAULT_LOCATION != _POINT:
        reason = 'unsupported_point'
    elif count > 7 or not count:
        reason = 'invalid_forecast'
    else:
        means = _history_means(history, local)
        if means is None:
            reason = 'history_unavailable'
    results = []
    stamp = None
    for i, day in enumerate(days):
        output = dict(
            date=day.isoformat() if day else None, status='unavailable', used=False,
            t3_mean=None, t30_mean=None, ehi_accl=None, ehi_sig=None, ehf=None,
            ehf_raw=None, ehf_positive=None, ehf_severity=None, research_ehf=None,
            history_days=None, forecast_days=None,
        )
        if not reason:
            if i >= count:
                reason = 'invalid_day'
            else:
                reason = _forecast(day_rows[i], i, history, local, stamp)
        if reason:
            output['reason'] = reason
            results.append(output)
            continue
        row = day_rows[i]
        stamp = _local(row['update_time'])
        means.append(_daily_proxy(row, day))
        t3 = sum(means[-3:]) / 3
        t30 = sum(means[-33:-3]) / 30
        delta = t3 - t30
        # 日期只标三日窗口的末日，不回填另外两天，也不把升幅等同于热浪。
        output.update(
            status='accl_only', reason='matched_climatology_unavailable',
            history_days=_DAYS - i, forecast_days=i + 1,
            t30_forecast_days=max(0, i - 2), t3_forecast_days=min(3, i + 1),
            t30_start=(day - 32 * _DAY).isoformat(), t30_end=(day - 3 * _DAY).isoformat(),
            t3_start=(day - 2 * _DAY).isoformat(), t3_end=day.isoformat(),
            source=_SOURCE, history_product=_PRODUCT, fetched_at=history['fetched_at'],
            forecast_fetched_at=stamp.isoformat(), grid_latitude=history['grid_latitude'],
            grid_longitude=history['grid_longitude'], utc_offset_seconds=28800,
            daily_proxy='(Tmin+Tmax)/2', temperature_unit='°C',
            t3_mean=float(t3), t30_mean=float(t30), ehi_accl=float(delta),
            research_ehf=_research(t3, delta, local),
        )
        results.append(output)
    return results
