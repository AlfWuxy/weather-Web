"""都昌县参考点的气温证据，供家庭提醒与小程序共同核验。"""

from datetime import datetime, timedelta
import math
import re
from zoneinfo import ZoneInfo

from core.constants import DEFAULT_CITY_LABEL
from core.heat_inputs import daily_extremes, parse_stamp
from core.weather import is_weather_observation_fresh
from core.weather_evidence import forecast_provenance, grid_at_point, point_hash, point_identity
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
    return type(value) in (int, float) and -90 <= value <= 60 and math.isfinite(value)


def _verified_source(data, point, now, *, allow_model=False):
    if (not point or not isinstance(now, datetime) or now.utcoffset() is None
            or not point_identity(data, point) or data.get("is_mock") is not False
            or data.get("weather_point_hash") != point_hash(point)
            or data.get("location") not in (DEFAULT_CITY_LABEL, point)
            or data.get("is_forecast", False) is not False):
        return False
    fetched, expiry = parse_stamp(data.get("fetched_at")), parse_stamp(data.get("expires_at"))
    if (("fetched_at" in data and (not fetched or fetched > now))
            or ("expires_at" in data and (not expiry or expiry <= now))):
        return False
    source = data.get("data_source")
    if data.get("source", source) != source:
        return False
    if allow_model and source == "Open-Meteo":
        return grid_at_point({"longitude": data.get("grid_longitude"),
                              "latitude": data.get("grid_latitude")}, point)
    return source == "QWeather"


def verified_daily(data, point, now, *, allow_model=False):
    """只接受绑定同一请求点、预报日为当地今天、距更新不足十二小时的日极值。"""
    point = validated_point(point)
    if not _verified_source(data, point, now, allow_model=allow_model):
        return None
    stamp = parse_alert_time(data.get("temperature_range_updated_at"))
    received = parse_stamp(data.get("fetched_at", now))
    low, high = data.get("temperature_min"), data.get("temperature_max")
    kind = "retrieved" if data.get("data_source") == "Open-Meteo" else "provider"
    if (data.get("temperature_estimated") is not False or data.get("temperature_range_time_kind", kind) != kind
            or not stamp or not received or stamp > received or not timedelta(0) <= now - stamp < timedelta(hours=12)
            or not _temperature(low) or not _temperature(high) or daily_extremes(data, now) != (low, high)):
        return None
    return low, high, stamp


def verified_observation(data, point, now):
    """只认同一参考点带时区的观测时刻，不使用缓存入库时间。"""
    point = validated_point(point)
    if not _verified_source(data, point, now):
        return None
    stamp = parse_alert_time(data.get("observed_at"))
    received = parse_stamp(data.get("fetched_at", now))
    temp = data.get("temperature")
    if (not stamp or not received or stamp > received or not _temperature(temp)
            or not timedelta(0) <= now - stamp <= timedelta(hours=2)
            or stamp.astimezone(_LOCAL).date() != now.astimezone(_LOCAL).date()
            or not is_weather_observation_fresh(data, now=now, future_tolerance_minutes=0)):
        return None
    return temp, stamp


def verified_forecast(days, meta, point, now, *, limit=3, source="QWeather"):
    """预报元数据和逐日记录复用全站的地点、时间、单位与来源核验。"""
    point = validated_point(point)
    if not forecast_provenance(days, meta, source, point, now):
        return []
    stamp = parse_alert_time(meta.get("update_time"))
    if not stamp or not timedelta(0) <= now - stamp < timedelta(hours=12):
        return []
    pairs = []
    for day in days[:limit]:
        low, high = day.get("temperature_min"), day.get("temperature_max")
        if not _temperature(low) or not _temperature(high):
            return []
        pairs.append((low, high))
    return pairs


def forecast_preparation(days, meta, point, now, *, source="QWeather", include_today=True):
    """明、后天各自按日历核验。日最高和日最低均不作具体小时或寒潮判定。"""
    checked = verified_forecast(days, meta, point, now, source=source)
    if len(checked) != 3:
        return None
    _, (a_low, a_high), (b_low, b_high) = checked
    # 降幅与降温后的最低温必须对应同一天。首日已订正时只比较明天到后天。
    cold = min(a_low, b_low) <= 5
    change = max(a_high - a_low, b_high - b_low) >= 14
    for i in range(1 if include_today else 2, 3):
        prev_low, prev_high = checked[i - 1]
        low, high = checked[i]
        cold |= prev_high - high >= 8 and low <= 10
        change |= abs(prev_high - high) >= 8 or prev_low - low >= 6
    heat = max(a_high, b_high) >= 35 or max(a_low, b_low) >= 26 or min(a_high, b_high) >= 33
    # 记录首个触发类别，但展示同批所有条件，防止温差提醒盖过高温。
    reasons = []
    if cold:
        reasons.append("留意低温，提前核对保暖和接送安排")
    if heat:
        reasons.append("留意炎热时段，提前查看室内降温条件")
    if change:
        reasons.append("气温变化较大，出门和回来时分别核对穿着")
    if not reasons:
        return None
    label = "cold_prep_48h" if cold else "heat_prep_48h" if heat else "sudden_change_prep"
    updated = parse_alert_time(meta["update_time"]).astimezone(_LOCAL)
    clock_label = "预报获取于" if source == "Open-Meteo" else "预报更新于"
    text = (f"明天（{days[1]['date']}）{a_low:g} 至 {a_high:g}°C，"
            f"后天（{days[2]['date']}）{b_low:g} 至 {b_high:g}°C。"
            f"{'。'.join(reasons)}。{clock_label} {updated:%m月%d日 %H:%M}")
    return label, "备勤提醒", text
