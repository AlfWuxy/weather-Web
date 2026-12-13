"""核对都昌乡镇逐时预报，按北京时间顺排未来 48 个小时段。"""
from datetime import datetime, timedelta, timezone
from math import asin, cos, radians, sin, sqrt

from core.hourly_reference_points import POINTS

TRIP_HOURS = 48
_LOCAL = timezone(timedelta(hours=8))
_HOUR = timedelta(hours=1)
_MAX_DISTANCE_KM = 15
# 各列依次为对外字段、原始字段、单位、时标偏移及工程检查范围。范围只用于拒绝无效数值。
_FIELDS = (
    ('temperature', 'temperature_2m', '°C', 0, -90, 65),
    ('relative_humidity', 'relative_humidity_2m', '%', 0, 0, 100),
    ('apparent_temperature', 'apparent_temperature', '°C', 0, -120, 100),
    ('wind_speed_ms', 'wind_speed_10m', 'm/s', 0, 0, 150),
    ('precipitation_mm', 'precipitation', 'mm', 1, 0, 1000),
    ('precipitation_probability', 'precipitation_probability', '%', 1, 0, 100),
)
HOURLY_FIELDS = ','.join(f[1] for f in _FIELDS)
_COLUMNS = {'time', *(f[1] for f in _FIELDS)}
_ROW_KEYS = {'time', 'end', *(f[0] for f in _FIELDS)}
_SOURCE_KEYS = {
    'latitude', 'longitude', 'timezone', 'utc_offset_seconds', 'timezone_abbreviation',
    'elevation', 'generationtime_ms', 'hourly_units', 'hourly',
}


def _identity(code):
    return {
        'schema': 'duchang-trip-v2', 'reference': code, 'source': 'Open-Meteo',
        'issued_at': None, 'units': {f[0]: f[2] for f in _FIELDS},
    }


def _number(value, low, high):
    # 布尔值、文本、无穷大、NaN 均不能当作实测值。
    return type(value) in (int, float) and low <= value <= high


def _offset(point, lon, lat):
    if not _number(lon, 115.85, 116.8) or not _number(lat, 28.9, 29.8):
        return None
    x, y, a, b = map(radians, [lon, lat, point.lon, point.lat])
    d = sin((b - y) / 2) ** 2 + cos(b) * cos(y) * sin((a - x) / 2) ** 2
    km = 2 * 6371.0088 * asin(sqrt(d))
    if km > _MAX_DISTANCE_KM:
        return None
    return round(km, 4)


def _local(dt):
    if not isinstance(dt, datetime) or dt.utcoffset() is None:
        raise ValueError('参考时刻缺少时区')
    return dt.astimezone(_LOCAL)


def _hour(dt):
    return dt.replace(minute=0, second=0, microsecond=0)


def _expires(fetched):
    # 取回时刻只限制本地展示时效，不能推断上游模式的起报时刻。
    return min(fetched + timedelta(minutes=30), _hour(fetched) + _HOUR)


def _source_columns(payload):
    if (not isinstance(payload, dict) or payload.keys() - _SOURCE_KEYS
            or payload.get('timezone') != 'Asia/Shanghai'
            or type(payload.get('utc_offset_seconds')) is not int
            or payload['utc_offset_seconds'] != 28800
            or payload.get('timezone_abbreviation', 'GMT+8') not in ('GMT+8', 'CST', '+08')
            or not _number(payload.get('elevation', 0), -500, 9000)
            or not _number(payload.get('generationtime_ms', 0), 0, 600000)):
        return False
    batch, units = payload.get('hourly'), payload.get('hourly_units')
    if (not isinstance(batch, dict) or not isinstance(units, dict)
            or batch.keys() - _COLUMNS or units.keys() - _COLUMNS
            or units.get('time') != 'iso8601'):
        return False
    # 对齐失败的列整列留空。含额外对象或自由文本的报文直接拒收。
    allowed_units = {'°C', '°F', '%', 'm/s', 'km/h', 'mph', 'kn', 'mm', 'inch', None}
    if any(unit not in allowed_units for name, unit in units.items() if name != 'time'):
        return False
    for name, values in batch.items():
        if name != 'time' and values is not None:
            if not isinstance(values, list) or any(
                v is not None and type(v) not in (int, float, bool) for v in values
            ):
                return False
    return True


def normalize_reference(payload, *, code, started, received):
    """仅接受闭码对应的公开点及完整时钟，单项未通过核对时不推断其他值。"""
    try:
        start, end = _local(started), _local(received)
        anchor = _hour(start)
        if (type(code) is not str or code not in POINTS or end < start
                or _hour(end) != anchor or not _source_columns(payload)):
            return None
        lon, lat = payload.get('longitude'), payload.get('latitude')
        offset = _offset(POINTS[code], lon, lat)
        if offset is None:
            return None
        units, batch = payload['hourly_units'], payload['hourly']
        clock = [anchor + i * _HOUR for i in range(TRIP_HOURS + 1)]
        if batch.get('time') != [t.strftime('%Y-%m-%dT%H:%M') for t in clock]:
            return None
        rows = [{'time': t.isoformat(), 'end': (t + _HOUR).isoformat()} for t in clock[:-1]]
        # 08 至 09 时的气温、湿度、体感、风速读 08 时，降水量和概率读 09 时。
        any_value = False
        for key, name, unit, shift, low, high in _FIELDS:
            values = batch.get(name)
            valid = units.get(name) == unit and isinstance(values, list) and len(values) == len(clock)
            for i, row in enumerate(rows):
                value = values[i + shift] if valid else None
                row[key] = float(value) if _number(value, low, high) else None
                any_value |= row[key] is not None
        if not any_value:
            return None
        fetched = end.replace(microsecond=0)
        return dict(
            **_identity(code), fetched_at=fetched.isoformat(), expires_at=_expires(fetched).isoformat(),
            grid_lon=lon, grid_lat=lat, offset_km=offset, timeline=rows,
        )
    except (TypeError, ValueError, OverflowError):
        return None


def validate_reference(value, *, code, now):
    """读取共享缓存或对外返回时，逐一复核参考点、有效期、时钟、单位和可见字段。"""
    if type(code) is not str or code not in POINTS or not isinstance(value, dict):
        return False
    try:
        expected = _identity(code)
        if (value.keys() - expected.keys() != {
                'fetched_at', 'expires_at', 'grid_lon', 'grid_lat', 'offset_km', 'timeline'}
                or any(value[k] != v for k, v in expected.items())
                or not _number(value['offset_km'], 0, _MAX_DISTANCE_KM)
                or _offset(POINTS[code], value['grid_lon'], value['grid_lat']) != value['offset_km']):
            return False
        fetched = _local(datetime.fromisoformat(value['fetched_at']))
        if (fetched.microsecond or fetched.isoformat() != value['fetched_at']
                or value['expires_at'] != _expires(fetched).isoformat()
                or not fetched <= _local(now) < _expires(fetched)):
            return False
        rows = value['timeline']
        if not isinstance(rows, list) or len(rows) != TRIP_HOURS:
            return False
        any_value = False
        for i, row in enumerate(rows):
            t = _hour(fetched) + i * _HOUR
            if (not isinstance(row, dict) or row.keys() != _ROW_KEYS
                    or row['time'] != t.isoformat() or row['end'] != (t + _HOUR).isoformat()):
                return False
            for key, _, _, _, low, high in _FIELDS:
                if row[key] is not None:
                    if not _number(row[key], low, high):
                        return False
                    any_value = True
        return any_value
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
