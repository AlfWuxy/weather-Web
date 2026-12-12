"""都昌县参考点小时预报。只转换和核对公开资料，不取当前位置或推算个人风险。"""
from datetime import datetime, timedelta, timezone
from math import asin, cos, radians, sin, sqrt
import re

_LOCAL = timezone(timedelta(hours=8))
_HOUR = timedelta(hours=1)
_SOURCE = 'Open-Meteo'
# 兼容原来的 1 至 24 小时请求。七日页另取整整两天，早晨即可查次日返程。
TRIP_HOURS = 48
ALLOWED_HOURS = frozenset((*range(1, 25), TRIP_HOURS))
_IDENTITY = dict(available=True, source=_SOURCE, schema='duchang-hourly-v1',
                 issued_at=None, reference='duchang_county')
# 输出名、供应商字段、单位、时间索引偏移、工程校验范围。范围不表示预警等级。
_FIELDS = (
    ('temperature', 'temperature_2m', '°C', 0, -90, 65),
    ('precipitation_probability', 'precipitation_probability', '%', 1, 0, 100),
    ('precipitation_mm', 'precipitation', 'mm', 1, 0, 1000),
)
_RAIN_THRESHOLD = 40.0


def unavailable(reason):
    return dict(available=False, source=_SOURCE, timeline=[], reason=reason)


def _number(value, low, high):
    # 严格拒绝布尔值、非有限数和携带文本的字符串。
    return type(value) in (int, float) and low <= value <= high


def _in_area(lon, lat):
    # 宽区域约束只拦截明显错点，不据此确认行政归属或居民位置。
    return _number(lon, 115.85, 116.8) and _number(lat, 28.9, 29.8)


def county_point(canonical, default):
    location = default if canonical is None or canonical == '' else canonical
    if not isinstance(location, str) or len(location) > 80:
        return None
    parts = location.split(',')
    if len(parts) != 2 or not all(re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', p.strip()) for p in parts):
        return None
    lon, lat = map(float, parts)
    return (lon, lat) if _in_area(lon, lat) else None


def _distance(point, payload):
    lon, lat = payload.get('longitude'), payload.get('latitude')
    if not _in_area(lon, lat) or not isinstance(point, tuple) or len(point) != 2 or not _in_area(*point):
        return None
    a, b = map(radians, point)
    x, y = radians(lon), radians(lat)
    d = sin((b-y)/2)**2 + cos(b)*cos(y)*sin((a-x)/2)**2
    return 2*6371.0088*asin(sqrt(d))


def _local(dt):
    if not isinstance(dt, datetime) or dt.utcoffset() is None:
        raise ValueError('参考时刻缺少时区')
    return dt.astimezone(_LOCAL)


def _hour(dt):
    return dt.replace(minute=0, second=0, microsecond=0)


def _expires(dt):
    # 最多保留半小时，跨整点必须重取。取回时间无法证明供应商的起报时刻。
    return min(dt + timedelta(minutes=30), _hour(dt) + _HOUR)


def _summary(rows):
    # 旧字段只有整段概率都可用时才计算。缺一小时不能假装雨停或宣称全段峰值。
    info = dict(rain_probability_threshold=_RAIN_THRESHOLD, peak=None, rain_window=None,
                rain_windows=None, replay=dict(frame_interval_minutes=60, total_frames=len(rows)))
    if any(r['precipitation_probability'] is None for r in rows):
        return info
    windows = []
    for row in rows:
        p = row['precipitation_probability']
        if p < _RAIN_THRESHOLD:
            continue
        if windows and windows[-1]['end_time'] == row['time']:
            w = windows[-1]
            w['end_time'] = row['end']
            w['max_probability'] = max(w['max_probability'], p)
        else:
            windows.append(dict(start_time=row['time'], end_time=row['end'], max_probability=p))
    info.update(peak=max(rows, key=lambda r: r['precipitation_probability']),
                rain_window=windows[0] if windows else None, rain_windows=windows)
    return info


def _source_consistent(data):
    # 气象供应商原始回包不能伪装为已经核过的本地缓存，或声明相反的来源和状态。
    return (isinstance(data, dict)
            and data.get('source', _SOURCE) == data.get('data_source', _SOURCE) == _SOURCE
            and data.get('success', True) is True and data.get('available', True) is True
            and data.get('temperature_unit', 'celsius') in ('°C', 'C', 'celsius')
            and data.get('precipitation_unit', 'mm') == 'mm'
            and not any(k in data for k in ('expires_at', 'receipt', 'cache_fetched_at_utc',
                                            'cache_valid_until_utc', 'valid_until_utc', 'fetched_at_utc'))
            and all(data.get(k, False) is False for k in (
                'error', 'is_mock', 'is_demo', 'stale', 'is_stale', 'temperature_estimated')))


def _normalize(payload, point, hours, started, received):
    start, end = _local(started), _local(received)
    anchor = _hour(start)
    if end < start or _hour(end) != anchor:
        return unavailable('clock_changed')
    if (type(hours) is not int or hours not in ALLOWED_HOURS or not _source_consistent(payload)
            or payload.get('timezone') != 'Asia/Shanghai'
            or type(payload.get('utc_offset_seconds')) is not int or payload['utc_offset_seconds'] != 28800):
        return unavailable('metadata_mismatch')
    distance = _distance(point, payload)
    if not _number(distance, 0, 15):
        return unavailable('point_mismatch')
    units, batch = payload.get('hourly_units'), payload.get('hourly')
    if not _source_consistent(batch) or not _source_consistent(units) or units.get('time') != 'iso8601':
        return unavailable('metadata_mismatch')
    clock = [anchor + i*_HOUR for i in range(hours+1)]
    if batch.get('time') != [t.strftime('%Y-%m-%dT%H:%M') for t in clock]:
        return unavailable('timeline_mismatch')

    # 气温取整点。降水量和概率取下一整点返回的前一小时资料。
    # 供应商天气代码混用瞬时和累积语义，此处不把它移到这一时段。
    rows = [dict(time=t.isoformat(), end=(t+_HOUR).isoformat(), condition=None, risk_level=None)
            for t in clock[:-1]]
    any_value = False
    for key, name, unit, shift, low, high in _FIELDS:
        values = batch.get(name)
        ok = units.get(name) == unit and isinstance(values, list) and len(values) == len(clock)
        for i, row in enumerate(rows):
            v = values[i+shift] if ok else None
            row[key] = float(v) if _number(v, low, high) else None
            any_value |= row[key] is not None
    if not any_value:
        return unavailable('no_readings')
    fetched = end.replace(microsecond=0)
    return dict(**_IDENTITY, generated_at=fetched.isoformat(), expires_at=_expires(fetched).isoformat(),
                offset_km=round(distance, 4), timeline=rows, **_summary(rows))


def normalize_reference(payload, *, point, hours, started, received):
    """只保留单位、时段和点位均通过核对的列。没有发行时刻的版本不推断起报时间。"""
    try:
        return _normalize(payload, point, hours, started, received)
    except (TypeError, ValueError, OverflowError):
        return unavailable('invalid_response')


def _same(value, expected):
    """兼容旧摘要时，避免布尔值与数字被判为相同。"""
    if type(value) is not type(expected):
        return False
    if isinstance(expected, dict):
        return value.keys() == expected.keys() and all(_same(value[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        return len(value) == len(expected) and all(_same(x, y) for x, y in zip(value, expected))
    return value == expected


def validate_reference(value, *, hours, now):
    """服务层复核准备交给页面的记录。允许省略旧摘要，禁止夹带未核实的其他字段。"""
    try:
        if (not isinstance(value, dict) or type(hours) is not int or hours not in ALLOWED_HOURS
                or not all(_same(value[k], v) for k, v in _IDENTITY.items())
                or not _number(value['offset_km'], 0, 15)):
            return False
        fetched = _local(datetime.fromisoformat(value['generated_at']))
        if (fetched.microsecond or fetched.isoformat() != value['generated_at']
                or _expires(fetched).isoformat() != value['expires_at']
                or not fetched <= _local(now) < _expires(fetched)):
            return False
        rows = value['timeline']
        if not isinstance(rows, list) or len(rows) != hours:
            return False
        any_value = False
        for i, row in enumerate(rows):
            t = _hour(fetched) + i*_HOUR
            if (not isinstance(row, dict) or row['time'] != t.isoformat() or row['end'] != (t+_HOUR).isoformat()
                    or row.get('condition') is not None or row.get('risk_level') is not None
                    or row.keys() - {'time', 'end', 'condition', 'risk_level'} != {f[0] for f in _FIELDS}):
                return False
            for key, _, _, _, low, high in _FIELDS:
                if row[key] is not None:
                    if not _number(row[key], low, high):
                        return False
                    any_value = True
        extras = value.keys() - _IDENTITY.keys() - {'generated_at', 'expires_at', 'offset_km', 'timeline'}
        expected = _summary(rows)
        return any_value and all(_same(value[k], expected[k]) for k in extras)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
