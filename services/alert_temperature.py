"""都昌县参考点的气温证据，供家庭提醒与小程序共同核验。"""

from datetime import datetime, timedelta
import hashlib
import math
import re
from zoneinfo import ZoneInfo

from config import DEFAULT_LOCATION
from core.constants import DEFAULT_CITY_LABEL
from services.weather_alerts import parse_alert_time


_LOCAL = ZoneInfo("Asia/Shanghai")


def validated_point(raw):
    if not isinstance(raw, str):
        return None
    parts = raw.strip().split(",")
    if len(parts) != 2 or not all(re.fullmatch(r"-?[0-9]{1,3}(?:\.[0-9]{1,12})?", p.strip()) for p in parts):
        return None
    if abs(float(parts[0])) > 180 or abs(float(parts[1])) > 90:
        return None
    return raw.strip()


def _temperature(value):
    return type(value) in (int, float) and -90 <= value <= 65 and math.isfinite(value)


def _verified_source(data, point):
    return (
        isinstance(data, dict) and point and data.get("location") in (DEFAULT_CITY_LABEL, point)
        and data.get("data_source") == "QWeather" and data.get("source", "QWeather") == "QWeather"
        and data.get("is_mock") is False and data.get("is_stale", False) is False
        and data.get("is_demo", False) is False
    )


def verified_daily(data, point, now):
    """只接受绑定同一请求点、预报日为当地今天、距更新不足十二小时的日极值。"""
    point = validated_point(point)
    if not _verified_source(data, point) or not isinstance(now, datetime) or now.utcoffset() is None:
        return None
    stamp = parse_alert_time(data.get("temperature_range_updated_at"))
    low, high = data.get("temperature_min"), data.get("temperature_max")
    if (data.get("weather_point_hash") != hashlib.sha256(point.encode()).hexdigest()
            or data.get("temperature_estimated") is not False
            or data.get("temperature_range_source") != "daily"
            or data.get("temperature_range_date") != now.astimezone(_LOCAL).date().isoformat()
            or not stamp or not timedelta(0) <= now - stamp < timedelta(hours=12)
            or not _temperature(low) or not _temperature(high) or low > high):
        return None
    return low, high, stamp


def verified_observation(data, point, now):
    """实况独立验时。旧版仅认原县点的带时区 obsTime，不认其无时区的服务器兜底时间。"""
    point = validated_point(point)
    if not _verified_source(data, point) or not isinstance(now, datetime) or now.utcoffset() is None:
        return None
    if "observed_at" not in data and "weather_point_hash" not in data:
        if point != DEFAULT_LOCATION:
            return None
        stamp = parse_alert_time(data.get("update_time"))
    else:
        if data.get("weather_point_hash") != hashlib.sha256(point.encode()).hexdigest():
            return None
        stamp = parse_alert_time(data.get("observed_at"))
    temp = data.get("temperature")
    if (not stamp or not _temperature(temp) or not timedelta(0) <= now - stamp <= timedelta(hours=2)
            or stamp.astimezone(_LOCAL).date() != now.astimezone(_LOCAL).date()):
        return None
    return temp, stamp
