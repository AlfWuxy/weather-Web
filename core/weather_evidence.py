"""按各产品的时间、地点和单位读取天气证据。纯解析，不发起外部请求。"""

from datetime import timedelta
import hashlib
import math
import re

from core.constants import DEFAULT_CITY_LABEL
from core.hourly_reference_points import POINTS
from core.heat_inputs import LOCAL, DAILY_LIMIT, measurement, parse_stamp, recent


_OM_UNITS = {
    'time': 'iso8601', 'temperature_2m': '°C',
    'temperature_2m_max': '°C', 'temperature_2m_min': '°C',
    'relative_humidity_2m': '%', 'wind_speed_10m': 'km/h',
    'surface_pressure': 'hPa', 'weather_code': 'wmo code',
    'precipitation_probability': '%', 'temperature_2m_mean': '°C',
    'precipitation_probability_max': '%',
}
_HOUR = timedelta(hours=1)


def point_hash(location):
    """标记来源点。仅适用于配置里的公共天气点，不能用于匿名化个人位置。"""
    if not isinstance(location, str) or not location.strip():
        return None
    return hashlib.sha256(location.strip().encode()).hexdigest()


def point_identity(record, point, *, reference=None):
    """先核对报文自己的位置与状态，不能用新标签覆盖矛盾的旧地点。"""
    if (not isinstance(record, dict) or not point_hash(point)
            or record.get('error') or record.get('negative_cache')
            or record.get('success', True) is not True or record.get('available', True) is not True
            or record.get('data_tier') in ('unavailable', 'demo', 'mock', 'stale')
            or record.get('temperature_unit', '°C') != '°C'
            or record.get('reference_code', reference) != reference
            or record.get('weather_point_hash', point_hash(point)) != point_hash(point)
            or any(record.get(k, False) is not False for k in ('is_demo', 'is_mock', 'is_stale'))):
        return False
    if reference is not None:
        if type(reference) is not str or reference not in POINTS:
            return False
        town = POINTS[reference]
        if point != f'{town.lon},{town.lat}':
            return False
        names = (town.name,)
    else:
        names = (DEFAULT_CITY_LABEL, '都昌', '九江市都昌县', '江西省九江市都昌县', 'county')

    def matches(value):
        if not isinstance(value, str):
            return False
        if value == point:
            return True
        fields = value.split(',')
        expected = point.split(',')
        # 同一个公开坐标可以有不同的小数位数，地址和任意别名不能作为同点的证明。
        if len(fields) != 2 or len(expected) != 2:
            return False
        for a, b, limit in zip(fields, expected, (180, 90)):
            lhs = measurement(a.strip(), -limit, limit)
            if lhs is None or lhs != measurement(b.strip(), -limit, limit):
                return False
        return True

    if 'location_code' in record and not matches(record['location_code']):
        return False
    return all(record[k] in names or matches(record[k]) for k in ('location', 'weather_location') if k in record)


def om_has_units(payload, section, *fields):
    """只有响应确认所请求的本地时区和量纲才读取对应产品。"""
    if not isinstance(payload, dict):
        return False
    units = payload.get(section + '_units')
    return (
        payload.get('timezone') == 'Asia/Shanghai'
        and payload.get('utc_offset_seconds') == 28800
        and isinstance(units, dict)
        and units.get('time') == 'iso8601'
        and all(k in _OM_UNITS and units.get(k) == _OM_UNITS[k] for k in fields)
    )


def om_time(raw):
    """Open-Meteo 仅在已验证响应时区后，允许本地无偏移时刻。"""
    if isinstance(raw, str) and re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?', raw):
        return parse_stamp(raw + '+08:00')
    return None


def qweather_air(payload, at):
    """只接收本地日口径及明确观测时间。metadata.tag、响应日期、气温时间均不作观测时间。"""
    if not isinstance(payload, dict) or not isinstance(payload.get('indexes'), list):
        return {}
    if payload.get('code') not in (None, '200') or not isinstance(payload.get('pollutants'), list):
        return {}
    local = [x for x in payload['indexes'] if isinstance(x, dict) and x.get('code') == 'cn-mee']
    pm = [x for x in payload['pollutants'] if isinstance(x, dict) and x.get('code') == 'pm2p5']
    if len(local) != 1 or len(pm) != 1:
        return {}
    # 部分响应只提供缓存标识。这种响应不能支持“当前”空气判断。
    times = [parse_stamp(obj[k]) for obj in (payload, local[0], pm[0])
             for k in ('obsTime', 'validTime') if k in obj]
    if not times or len(set(times)) != 1 or not recent(times[0], at):
        return {}
    concentration = pm[0].get('concentration')
    if not isinstance(concentration, dict) or concentration.get('unit') not in (
        'μg/m3', 'μg/m³', 'µg/m3', 'µg/m³', 'ug/m3',
    ):
        return {}
    aqi = measurement(local[0].get('aqi'), 0, 500)
    value = measurement(concentration.get('value'), 0, 1000)
    if aqi is None or value is None:
        return {}
    result = dict(
        aqi=aqi, pm25=value, aqi_standard='cn-mee', air_quality_available=True,
        air_observed_at=times[0].isoformat(), pm25_unit='μg/m³',
    )
    if local[0].get('category') in ('优', '良', '轻度污染', '中度污染', '重度污染', '严重污染'):
        result['air_quality'] = local[0]['category']
    return result


def daily_range(date_text, low, high, stamp, at, *, kind='provider'):
    instant = parse_stamp(stamp)
    lo, hi = measurement(low), measurement(high)
    if (date_text != at.astimezone(LOCAL).date().isoformat()
            or not recent(instant, at, DAILY_LIMIT)
            or lo is None or hi is None or hi < lo):
        return {}
    return dict(
        temperature_range_source='daily', temperature_range_date=date_text,
        temperature_range_updated_at=instant.isoformat(), temperature_range_time_kind=kind,
        temperature_estimated=False, temperature_range_confidence='high',
        temperature_min=lo, temperature_max=hi,
    )


def qweather_daily(payload, at):
    if (not isinstance(payload, dict) or payload.get('code') != '200'
            or not isinstance(payload.get('daily'), list) or not payload['daily']):
        return {}
    date_text = at.astimezone(LOCAL).date().isoformat()
    rows = payload['daily']
    if not isinstance(rows[0], dict) or rows[0].get('fxDate') != date_text:
        return {}
    if any(isinstance(row, dict) and row.get('fxDate') == date_text for row in rows[1:]):
        return {}
    return daily_range(date_text, rows[0].get('tempMin'), rows[0].get('tempMax'),
                       payload.get('updateTime'), at)


def om_daily(payload, at):
    """日预报无起报戳。标为本次取回时间，不能当成预报版本或观测时间。"""
    fields = ('temperature_2m_min', 'temperature_2m_max')
    daily = payload.get('daily')
    if not om_has_units(payload, 'daily', *fields) or not isinstance(daily, dict):
        return {}
    dates = daily.get('time')
    if not isinstance(dates, list) or not dates or dates.count(dates[0]) != 1:
        return {}
    if any(not isinstance(daily.get(k), list) or len(daily[k]) != len(dates) for k in fields):
        return {}
    return daily_range(dates[0], daily[fields[0]][0], daily[fields[1]][0], at, at, kind='retrieved')


def _hour_records(payload, at):
    if isinstance(payload, list):
        return payload, None, None, None
    if not isinstance(payload, dict) or any(
        payload.get(key, False) is not False for key in ('is_mock', 'is_demo', 'is_stale')
    ):
        return None
    rows = payload.get('hourly')
    if isinstance(rows, list) and payload.get('code') == '200':
        if any(payload.get(k, 'QWeather') != 'QWeather' for k in ('data_source', 'source')):
            return None
        return rows, 'QWeather', parse_stamp(payload.get('updateTime')), 'provider'
    if not isinstance(rows, dict) or at is None or not om_has_units(payload, 'hourly', 'temperature_2m'):
        return None
    if any(payload.get(k, 'Open-Meteo') != 'Open-Meteo' for k in ('data_source', 'source')):
        return None
    times = rows.get('time')
    if not isinstance(times, list) or not 1 <= len(times) <= 768:
        return None
    fields = ['temperature_2m']
    for key in ('relative_humidity_2m', 'wind_speed_10m', 'precipitation_probability'):
        if key in rows and om_has_units(payload, 'hourly', key):
            fields.append(key)
    if any(not isinstance(rows.get(k), list) or len(rows[k]) != len(times) for k in fields):
        return None
    converted = []
    for i, raw in enumerate(times):
        when = om_time(raw)
        if when is None:
            return None
        if when < at or when > at + 24 * _HOUR:
            continue
        if converted and when - converted[-1]['time'] != _HOUR:
            return None
        converted.append({
            'time': when, 'temperature': rows['temperature_2m'][i],
            'humidity': rows['relative_humidity_2m'][i] if 'relative_humidity_2m' in fields else None,
            'wind_speed': rows['wind_speed_10m'][i] if 'wind_speed_10m' in fields else None,
            # T 标的是瞬时气温；从 T 出发这小时的降水对应 T+1 的前一小时累计。
            'precip_probability': (rows['precipitation_probability'][i + 1]
                                   if 'precipitation_probability' in fields and i + 1 < len(times)
                                   and om_time(times[i + 1]) == when + _HOUR else None),
            'wind_speed_unit': 'km/h',
        })
    return converted, 'Open-Meteo', at, 'retrieved'


def normalize_hours(payload, *, min_points=4, max_hours=24, at=None):
    """只用带时区的整小时。按同一绝对时刻查重、排序、查缺口，再映射到都昌本地小时。

    at 为空时只做结构验证，既不填充时钟，也不把结构验证当取数成功。
    """
    if (type(min_points) is not int or not 1 <= min_points <= 768
            or (max_hours is not None and (type(max_hours) is not int or not min_points <= max_hours <= 768))):
        return []
    if at is not None:
        at = parse_stamp(at)
        if at is None:
            return []
    bundle = _hour_records(payload, at)
    if not bundle:
        return []
    rows, source, stamp, kind = bundle
    if not isinstance(rows, list) or len(rows) > 768:
        return []
    if isinstance(payload, dict) and (at is not None or 'updateTime' in payload) and stamp is None:
        return []
    by_time = {}
    for row in rows:
        if (not isinstance(row, dict) or row.get('temperature_unit', '°C') != '°C'
                or row.get('success', True) is not True or row.get('error') or row.get('negative_cache')
                or row.get('data_tier') == 'unavailable'
                or any(row.get(k, False) is not False for k in ('is_mock', 'is_demo', 'is_stale'))):
            return []
        origin = row.get('data_source', source)
        if origin not in ('Open-Meteo', 'QWeather') or row.get('source', origin) != origin:
            return []
        if source and source != origin:
            return []
        source = origin
        expected_kind = 'retrieved' if source == 'Open-Meteo' else 'provider'
        if row.get('update_time_kind', expected_kind) != expected_kind:
            return []
        kind = expected_kind
        time_values = [parse_stamp(row[k]) for k in ('fxTime', 'time') if k in row]
        values = [measurement(row[k]) for k in ('temp', 'temperature') if k in row]
        if (len(set(time_values)) != 1 or not time_values[0] or len(set(values)) != 1 or values[0] is None):
            return []
        when = time_values[0]
        try:
            local = when.astimezone(LOCAL)
        except (ValueError, OverflowError):
            return []
        if local.minute or local.second or local.microsecond:
            return []
        updated = parse_stamp(row.get('update_time', stamp))
        if (('update_time' in row and updated is None) or (stamp and stamp != updated)
                or (at is not None and not recent(updated, at))):
            return []
        if updated is not None and when < updated.replace(minute=0, second=0, microsecond=0):
            return []
        if stamp is None:
            stamp = updated
        raw_wind = row.get('windSpeed', row.get('wind_speed'))
        unit = 'km/h' if 'windSpeed' in row else row.get('wind_speed_unit')
        speed = measurement(raw_wind, 0, 150) if unit in ('km/h', 'm/s') else None
        speed_ms = speed / (3.6 if unit == 'km/h' else 1) if speed is not None else None
        if 'windSpeed' in row and (origin != 'QWeather' or row.get('wind_speed_unit', 'km/h') != 'km/h'):
            return []
        item = dict(
            data_source=origin, time=local.isoformat(), hour=local.hour, temperature=values[0],
            humidity=measurement(row.get('humidity'), 0, 100),
            wind_speed=speed, wind_speed_unit=unit if speed is not None else None,
            wind_speed_ms=speed_ms, precip_probability=measurement(row.get('pop', row.get('precip_probability')), 0, 100),
            update_time=updated.isoformat() if updated else None, update_time_kind=kind,
        )
        if when in by_time and by_time[when] != item:
            return []
        by_time[when] = item
    stamps = sorted(by_time)
    if len(stamps) < min_points or any(b - a != _HOUR for a, b in zip(stamps, stamps[1:])):
        return []
    if at is not None:
        first = at.replace(minute=0, second=0, microsecond=0)
        if stamps[0] not in (first, first + _HOUR):
            return []
    return [by_time[t] for t in stamps[:max_hours]]


def grid_at_point(payload, point):
    """响应应位于请求点附近。格点坐标需实际保留，不能用请求点回填。"""
    if not isinstance(point, str) or not isinstance(payload, dict):
        return False
    parts = point.split(',')
    if len(parts) != 2:
        return False
    lon, lat = measurement(parts[0], -180, 180), measurement(parts[1], -90, 90)
    glon = measurement(payload.get('longitude'), -180, 180)
    glat = measurement(payload.get('latitude'), -90, 90)
    # 与出行参考点共用 15 公里工程上限；通过核对不代表具有居民点精度。
    if None in (lon, lat, glon, glat):
        return False
    phi, theta = math.radians(lat), math.radians(glat)
    a = math.sin((theta - phi) / 2)**2 + math.cos(phi) * math.cos(theta) * math.sin(math.radians(glon - lon) / 2)**2
    return 2 * 6371.0088 * math.asin(math.sqrt(min(1., a))) <= 15


def forecast_provenance(rows, meta, source, point, at):
    """同一公共点、同一批、连续本地日。请求返回的元数据必须与每一天吻合。"""
    at = parse_stamp(at)
    digest = point_hash(point)
    if (not at or not digest or source not in ('QWeather', 'Open-Meteo')
            or not isinstance(meta, dict) or meta.get('source') != source
            or meta.get('location_code') != point or meta.get('forecast_point_hash') != digest
            or meta.get('error') or meta.get('negative_cache')
            or any(meta.get(k, False) is not False for k in ('is_demo', 'is_stale', 'is_mock'))
            or not isinstance(rows, list) or not 1 <= len(rows) <= 7):
        return False
    reference = meta.get('reference_code')
    if (meta.get('data_source', source) != source
            or (reference is not None and source != 'Open-Meteo')
            or not point_identity(meta, point, reference=reference)):
        return False
    stamp = parse_stamp(meta.get('update_time'))
    kind = 'provider' if source == 'QWeather' else 'retrieved'
    if not recent(stamp, at, DAILY_LIMIT) or at - stamp >= DAILY_LIMIT or meta.get('update_time_kind') != kind:
        return False
    if 'fetched_at' in meta or 'expires_at' in meta:
        fetched, expiry = parse_stamp(meta.get('fetched_at')), parse_stamp(meta.get('expires_at'))
        if not fetched or not expiry or not stamp <= fetched <= at < expiry:
            return False
    for offset, row in enumerate(rows):
        day = (at.astimezone(LOCAL).date() + timedelta(days=offset)).isoformat()
        if (not isinstance(row, dict) or row.get('date') != day or row.get('forecast_date', day) != day
                or row.get('data_source') != source or row.get('source', source) != source
                or row.get('location_code', point) != point or row.get('forecast_point_hash') != digest
                or row.get('is_mock') is not False or row.get('is_demo', False) is not False
                or row.get('is_stale', False) is not False or row.get('data_tier') == 'unavailable'
                or row.get('temperature_unit') != '°C' or row.get('update_time_kind') != kind
                or parse_stamp(row.get('update_time')) != stamp):
            return False
        if not point_identity(row, point, reference=reference):
            return False
        if 'fetched_at' in row or 'expires_at' in row:
            if not ('fetched_at' in meta and 'expires_at' in meta
                    and parse_stamp(row.get('fetched_at')) == fetched
                    and parse_stamp(row.get('expires_at')) == expiry):
                return False
        low = measurement(row.get('temperature_min'))
        high = measurement(row.get('temperature_max'))
        if low is None or high is None or high < low:
            return False
        # 两个日预报产品都没有集合分位。防止旧缓存的合成分位改变今日暴露。
        if any(value is not None and isinstance(key, str) and key.startswith('temperature_ensemble_')
               for key, value in row.items()):
            return False
        for key in ('temperature', 'temperature_mean'):
            if row.get(key) is not None and measurement(row[key], low, high) is None:
                return False
        if row.get('temperature_mean_kind') is not None:
            mean = measurement(row.get('temperature_mean'), low, high)
            if (row.get('temperature_mean_kind') != 'midpoint' or mean is None
                    or not math.isclose(mean, (low + high) / 2, abs_tol=1e-8)):
                return False
        if source == 'Open-Meteo':
            if (not grid_at_point({'latitude': row.get('grid_latitude'),
                                   'longitude': row.get('grid_longitude')}, point)
                    or any(row.get(key) != rows[0].get(key) for key in ('grid_latitude', 'grid_longitude'))):
                return False
    return True
