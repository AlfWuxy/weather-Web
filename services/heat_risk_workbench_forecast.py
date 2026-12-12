# -*- coding: utf-8 -*-
"""工作台专用七日预报。只把同一地点、来源、日期和有效期的整批资料交给分级。"""

import json
import logging
import re
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
from flask import current_app

from core.time_utils import ensure_utc_aware, today_local, utcnow
from utils.daily_weather_fields import consistent_source, decimal_number, has_cache_receipt, valid_qweather_numbers

logger = logging.getLogger(__name__)
FAILURE_COOLDOWN_SECONDS = 60
LOCAL = ZoneInfo("Asia/Shanghai")
# 工程筛查边界，不是供应商时效承诺、健康阈值或定位精度。
ISSUE_LIMIT = timedelta(hours=12)
MAX_GRID_SHIFT_KM = 15
MAX_CACHE_LIFETIME = timedelta(hours=2)
UNAVAILABLE = ("unavailable", "预报暂不可用", "风险暂不可判定；地图仅供静态参考")


_STAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?"
    r"(?:Z|[+-](?:(?:0[0-9]|1[0-3]):[0-5][0-9]|14:00))"
)


def _stamp(value):
    # fromisoformat 会把 +00:99 静默进位。先限定时区偏移和精度，再检查日历与时刻。
    if not isinstance(value, str) or not _STAMP.fullmatch(value) or value.endswith("-00:00"):
        raise ValueError("需要明确有效的带时区时间")
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return t.astimezone(timezone.utc)


def _ttl():
    minutes = decimal_number(current_app.config.get("FORECAST_CACHE_TTL_MINUTES", 20))
    if minutes is None or minutes <= 0:
        raise ValueError("缓存有效期无效")
    return timedelta(seconds=min(minutes * 60, MAX_CACHE_LIFETIME.total_seconds()))


def _location_code(code):
    if not isinstance(code, str) or code.count(",") != 1:
        return None
    lon, lat = map(decimal_number, code.split(","))
    if lon is None or lat is None or abs(lon) > 180 or abs(lat) > 90:
        return None
    return lon, lat


def _target(location):
    # 县级工作台不接受浏览器的位置或无法确认归属的地点代码。
    from services.heat_risk_workbench_service import county_contains

    config = current_app.config
    configured = str(config.get("HEAT_WORKBENCH_LOCATION") or "都昌").strip()
    if configured not in ("都昌", "都昌县") or location not in ("都昌", "都昌县"):
        return None
    if (config.get("APP_TIMEZONE") or "Asia/Shanghai") != "Asia/Shanghai":
        return None
    point = _location_code(config.get("QWEATHER_CANONICAL_LOCATION") or
                           (config.get("CITY_LOCATION_MAP") or {}).get(location) or config.get("DEFAULT_LOCATION"))
    return point if point and county_contains(*point) else None


def validated_forecast(entries, source, start_date=None, days=7, demo=False):
    """不补齐缺少的日期，不把布尔值、混合来源或无效温度带入等级。"""
    start_date = start_date or today_local()
    if not isinstance(entries, list) or len(entries) != days or days < 1:
        return []
    if source not in (("Demo",) if demo else ("QWeather", "Open-Meteo")):
        return []
    result = []
    for offset, entry in enumerate(entries):
        if not isinstance(entry, dict) or entry.get("data_source") != source or entry.get("source", source) != source:
            return []
        if demo and (entry.get("is_mock") is not True or entry.get("is_demo") is not True):
            return []
        if not demo and (entry.get("is_mock") is not False or not consistent_source(entry, source)):
            return []
        if source == "QWeather" and not valid_qweather_numbers(entry):
            return []
        expected_date = (start_date + timedelta(days=offset)).isoformat()
        dates = [entry[key] for key in ("forecast_date", "date") if key in entry]
        if not dates or any(str(value) != expected_date for value in dates):
            return []
        high, low = (decimal_number(entry.get(key)) for key in ("temperature_max", "temperature_min"))
        if high is None or low is None or not -65 <= low <= high <= 65:
            return []
        result.append({**entry, "forecast_date": expected_date, "temperature_max": high, "temperature_min": low})
    return result


def _stamp_group(entries, source, fetched, deadline, now, issued=None):
    """同一批到期时间取首次获取、上游失效、站内上限和都昌午夜中的最早值。"""
    if not entries or fetched > now or fetched.astimezone(LOCAL).date() != now.astimezone(LOCAL).date():
        return []
    tomorrow = now.astimezone(LOCAL).date() + timedelta(days=1)
    midnight = datetime.combine(tomorrow, time.min, tzinfo=LOCAL).astimezone(timezone.utc)
    expires = min(deadline, fetched + _ttl(), midnight)
    if issued is not None:
        if issued > fetched:
            return []
        expires = min(expires, issued + ISSUE_LIMIT)
    if now >= expires:
        return []
    receipt = {"provider": source, "fetched_at_utc": fetched.isoformat(),
               "issued_at_utc": issued.isoformat() if issued else None,
               "valid_until_utc": expires.isoformat()}
    return [{**item, "receipt": receipt} for item in entries]


def _primary(data, meta, location, target, now):
    if (not consistent_source(meta, "QWeather") or meta.get("source") != "QWeather"
            or meta.get("location") != location or _location_code(meta.get("location_code")) != target
            or has_cache_receipt(meta, allow_batch=True)):
        return []
    rows = validated_forecast(data, "QWeather", now.astimezone(LOCAL).date())
    if not rows or any(has_cache_receipt(item) for item in rows):
        return []
    issued = _stamp(meta.get("update_time"))
    fetched = _stamp(meta.get("cache_fetched_at_utc"))
    deadline = _stamp(meta.get("cache_valid_until_utc"))
    for item in [meta, *rows]:
        if ("receipt" in item or item.get("location", location) != location or _stamp(item.get("update_time")) != issued
                or item.get("data_source", "QWeather") != "QWeather"
                or ("location_code" in item and _location_code(item["location_code"]) != target)):
            return []
        if "expires_at" in item:
            deadline = min(deadline, _stamp(item["expires_at"]))
    return _stamp_group(rows, "QWeather", fetched, deadline, now, issued)


def _fetch_openmeteo(location):
    """验证备用源的响应位置、时区、量纲和数组形状。格点并非县域各村的实况。"""
    from services.heat_risk_workbench_service import haversine_km

    point = _target(location)
    if not point:
        return []
    lon, lat = point
    response = requests.get(
        "https://api.open-meteo.com/v1/forecast",
        params={
            "latitude": lat,
            "longitude": lon,
            "daily": "temperature_2m_max,temperature_2m_min",
            "temperature_unit": "celsius",
            "timezone": "Asia/Shanghai",
            "forecast_days": 7,
        },
        timeout=10,
    )
    response.raise_for_status()
    payload = response.json()
    if (not consistent_source(payload, "Open-Meteo") or payload.get("timezone") != "Asia/Shanghai"
            or payload.get("utc_offset_seconds") != 28800 or has_cache_receipt(payload) or "expires_at" in payload):
        return []
    coords = tuple(decimal_number(payload.get(k)) for k in ("longitude", "latitude"))
    if (None in coords or abs(coords[0]) > 180 or abs(coords[1]) > 90
            or haversine_km(lon, lat, *coords) > MAX_GRID_SHIFT_KM):
        return []
    daily, units = payload.get("daily"), payload.get("daily_units")
    keys = ("time", "temperature_2m_max", "temperature_2m_min")
    if units != {"time": "iso8601", "temperature_2m_max": "°C", "temperature_2m_min": "°C"}:
        return []
    if (not isinstance(daily, dict) or set(daily) != set(keys)
            or any(not isinstance(daily[k], list) or len(daily[k]) != 7 for k in keys)):
        return []
    return [
        {"forecast_date": d, "temperature_max": high, "temperature_min": low,
         "data_source": "Open-Meteo", "is_mock": False}
        for d, high, low in zip(*(daily[k] for k in keys), strict=True)
    ]


def _failure_cooldown_active(payload, now):
    """失败只在同一日短暂停留，跨午夜立即允许重试。"""
    if not isinstance(payload, dict) or payload.get("unavailable_on") != today_local().isoformat():
        return False
    try:
        retry_after = _stamp(payload["retry_after"])
        return now < retry_after <= now + timedelta(seconds=FAILURE_COOLDOWN_SECONDS)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _backup_cache(payload, target, now, recorded_at=None):
    if (not isinstance(payload, dict) or set(payload) != {"request_point", "source", "daily", "fetched_at_utc", "valid_until_utc"}
            or payload.get("request_point") != list(target) or payload.get("source") != "Open-Meteo"):
        return []
    try:
        fields = {"forecast_date", "data_source", "temperature_min", "temperature_max", "is_mock"}
        if not isinstance(payload["daily"], list) or any(not isinstance(r, dict) or set(r) != fields for r in payload["daily"]):
            return []
        fetched = _stamp(payload["fetched_at_utc"])
        if recorded_at is not None and fetched != ensure_utc_aware(recorded_at):
            return []
        deadline = _stamp(payload["valid_until_utc"])
        rows = validated_forecast(payload.get("daily"), "Open-Meteo", now.astimezone(LOCAL).date())
        return _stamp_group(rows, "Open-Meteo", fetched, deadline, now)
    except (KeyError, TypeError, ValueError, OverflowError):
        return []


def get_openmeteo_forecast_with_cache(location):
    """备用源读取时复核首次抓取时间和地点，旧版裸列表不自动延长。"""
    from core.db_models import ForecastCache
    from core.extensions import db
    from core.weather import _get_redis_client, _redis_get_json, _redis_set_json

    target = _target(location)
    if target is None:
        return []
    ttl = _ttl()
    cache_location = f"heat-workbench-openmeteo:{location}"
    redis_key = f"weather:{cache_location}:7"
    redis_client = _get_redis_client()
    now = utcnow()
    cached = _redis_get_json(redis_client, redis_key, {})
    if _failure_cooldown_active(cached, now):
        return []
    forecast = _backup_cache(cached, target, now)
    if forecast:
        return forecast
    cache = None
    try:
        cache = ForecastCache.query.filter_by(location=cache_location, days=7).order_by(
            ForecastCache.fetched_at.desc(), ForecastCache.id.desc()
        ).first()
        if cache and cache.fetched_at and not cache.is_mock:
            cached = json.loads(cache.payload)
            if _failure_cooldown_active(cached, now):
                return []
            forecast = _backup_cache(cached, target, now, cache.fetched_at)
            if forecast:
                return forecast
    except Exception as exc:
        logger.warning("工作台备用预报缓存读取失败 %s", type(exc).__name__)
        db.session.rollback()
    try:
        fresh = validated_forecast(_fetch_openmeteo(location), "Open-Meteo")
    except Exception as exc:
        logger.warning("工作台备用预报不可用 %s", type(exc).__name__)
        fresh = []
    now = utcnow()
    forecast = _stamp_group(fresh, "Open-Meteo", now, now + ttl, now)
    if forecast:
        cache_payload = {"daily": fresh, "request_point": list(target), "source": "Open-Meteo",
                         "fetched_at_utc": now.isoformat(),
                         "valid_until_utc": forecast[0]["receipt"]["valid_until_utc"]}
    else:
        cache_payload = {"unavailable_on": today_local().isoformat(),
                         "retry_after": (now + timedelta(seconds=FAILURE_COOLDOWN_SECONDS)).isoformat()}
    ttl_seconds = max(int(ttl.total_seconds()), 1) if forecast else FAILURE_COOLDOWN_SECONDS
    try:
        _redis_set_json(redis_client, redis_key, ttl_seconds, cache_payload)
        if cache is None:
            cache = ForecastCache(location=cache_location, days=7)
            db.session.add(cache)
        cache.payload = json.dumps(cache_payload, ensure_ascii=False)
        cache.fetched_at = now
        cache.is_mock = False
        db.session.commit()
    except Exception as exc:
        logger.warning("工作台备用预报缓存写入失败 %s", type(exc).__name__)
        db.session.rollback()
    return forecast


def get_workbench_forecast(location):
    """两个真实来源均不合格时返回空预报。沿用独立开启的演示模式。"""
    from core.weather import get_demo_forecast_data, get_qweather_forecast_with_cache, is_demo_mode

    if is_demo_mode():
        forecast = validated_forecast(get_demo_forecast_data(7), "Demo", demo=True)
        if forecast:
            now = utcnow()
            return _stamp_group(forecast, "Demo", now, now + _ttl(), now), "demo", "演示数据", "演示预报，仅供功能展示"
        return [], *UNAVAILABLE
    try:
        target = _target(location)
        if target is None:
            return [], *UNAVAILABLE

        def current_cache(rows, meta, recorded_at):
            try:
                if recorded_at is not None and _stamp(meta.get("cache_fetched_at_utc")) != ensure_utc_aware(recorded_at):
                    return False
                return bool(_primary(rows, meta, location, target, utcnow()))
            except (AttributeError, TypeError, ValueError, OverflowError):
                return False

        primary, _, meta = get_qweather_forecast_with_cache(location, days=7, cache_validator=current_cache)
        forecast = _primary(primary, meta, location, target, utcnow())
    except Exception as exc:
        logger.warning("工作台主预报不可用 %s", type(exc).__name__)
        forecast = []
    if forecast:
        return forecast, "ok", "和风天气 7 天预报", ""
    try:
        forecast = get_openmeteo_forecast_with_cache(location)
    except Exception as exc:
        logger.warning("无法核实工作台备用预报 %s", type(exc).__name__)
        forecast = []
    if forecast:
        return forecast, "fallback", "Open-Meteo（备用预报）", "主预报暂不可用，使用 Open-Meteo 备用预报供巡访参考"
    return [], *UNAVAILABLE


def receipt_for_response(entries, status, source, now):
    """发布前按同一时间再查一次，防止跨午夜、混批、重放过期缓存。"""
    expected = {
        "ok": ("QWeather", "和风天气 7 天预报"),
        "fallback": ("Open-Meteo", "Open-Meteo（备用预报）"),
        "demo": ("Demo", "演示数据"),
    }.get(status)
    if expected is None or source != expected[1]:
        return None
    provider = expected[0]
    rows = validated_forecast(entries, provider, now.astimezone(LOCAL).date(), demo=status == "demo")
    if not rows:
        return None
    receipt = rows[0].get("receipt")
    if not isinstance(receipt, dict) or any(item.get("receipt") != receipt for item in rows):
        return None
    try:
        issued = _stamp(receipt["issued_at_utc"]) if provider == "QWeather" else None
        stamped = _stamp_group(rows, provider, _stamp(receipt["fetched_at_utc"]),
                               _stamp(receipt["valid_until_utc"]), now, issued)
        if stamped and stamped[0]["receipt"] == receipt:
            return stamped[0]["receipt"]
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    return None
