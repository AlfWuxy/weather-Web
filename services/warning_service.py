"""读取都昌县参考点的 QWeather Weather Alert v1 消息。"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import timedelta
import hashlib
import json
import logging
import re
import threading
from time import perf_counter
from urllib.parse import urlsplit

import requests
from flask import current_app, has_app_context

from config import COMMUNITY_COORDS_GCJ
from core.hourly_reference_points import POINTS
from core.constants import DEFAULT_CITY_LABEL
from core.provider_flags import valid_source_flags
from core.time_utils import utcnow
from services.external_api import record_external_api_timing as _record_external_api_timing
from services.qweather_auth import (
    get_qweather_request_headers,
    invalidate_qweather_token,
    is_qweather_configured,
    validate_qweather_api_base,
)
from services.qweather_budget import get_qweather_redis_client, reserve_qweather_request
from services.weather_alerts import current_snapshot, parse_alert_time, project_alerts, recheck_snapshot
from utils.parsers import parse_int

logger = logging.getLogger(__name__)

REFERENCE_LABEL = "都昌县参考点"
_COUNTY_LABELS = {
    "都昌", DEFAULT_CITY_LABEL, "九江市都昌县", "江西省九江市都昌县", *COMMUNITY_COORDS_GCJ,
}

# 选择的是县点的参考范围，不改变七日页按乡镇查询的语义。两字段须为同一个封闭值。
_FAMILY_TOWNS = frozenset(point.name for point in POINTS.values())
_FAMILY_TAG = "（县级参考）"
FAMILY_NO_REFERENCE = "暂不使用都昌县参考"
FAMILY_REFERENCES = tuple(
    f"{DEFAULT_CITY_LABEL}{town}{_FAMILY_TAG}" for town in ("", *(point.name for point in POINTS.values()))
)
_FAMILY_UNKNOWN = _FAMILY_TOWNS | {FAMILY_NO_REFERENCE, "其他村庄"}

_LOCAL_WARNING_CACHE = {}
_LOCAL_WARNING_CACHE_LOCK = threading.Lock()
_LOCAL_WARNING_CACHE_MAX_ITEMS = 128
_CACHE_VERSION = "weatheralert-v1.3"
_COORDINATE = re.compile(r"-?[0-9]{1,3}(?:\.[0-9]{1,12})?")


def _cfg(key, default=None):
    return current_app.config.get(key, default) if has_app_context() else default


def _warning_cache_ttl_seconds():
    # 兼顾站内十分钟预算下限和供应商建议的二十分钟上限。
    minutes = parse_int(_cfg("QWEATHER_WARNING_CACHE_TTL_MINUTES"), default=20)
    return min(max(minutes, 10), 20) * 60


def _endpoint(api_base):
    """鉴权沿用已配置的基址。路径只取服务器配置点，不能把家庭查询或定位发给上游。"""
    parsed = urlsplit(validate_qweather_api_base(api_base))
    if (parsed.path not in ("", "/v7") or not re.fullmatch(r"[a-zA-Z0-9.-]+(?::443)?", parsed.netloc)):
        raise ValueError("预警接口基址无效")
    point = _cfg("QWEATHER_CANONICAL_LOCATION") or _cfg("DEFAULT_LOCATION")
    if not isinstance(point, str):
        raise ValueError("缺少参考点")
    lon, lat = (value.strip() for value in point.split(","))
    if (not _COORDINATE.fullmatch(lon) or not _COORDINATE.fullmatch(lat)
            or abs(float(lon)) > 180 or abs(float(lat)) > 90):
        raise ValueError("参考点格式无效")
    return f"https://{parsed.netloc}/weatheralert/v1/current/{lat}/{lon}"


def _read_cache(client, key, ttl):
    """重新检验来源、时效和消息内容。共享缓存失效时不能回退到更早的进程副本。"""
    try:
        entry = client.get(key) if client is not None else _LOCAL_WARNING_CACHE.get(key)
        if entry is None:
            return None
        record = json.loads(entry)
        if not valid_source_flags(record, "QWeather") or record.get("key") != key:
            return None
        now = utcnow()
        checked = parse_alert_time(record.get("checked_at"))
        expires = parse_alert_time(record.get("expires_at"))
        if not checked or not expires or expires - checked != timedelta(seconds=ttl) or now >= expires:
            return None
        return current_snapshot(record["body"], checked, now, expires)
    except Exception:
        logger.warning("预警缓存无效，尝试重新核对")
        return None


def _store_cache(client, key, ttl, body, snapshot):
    try:
        # 缓存保留整批替换链，客户端显示期限可能因尚未生效的变更而更短。
        checked = parse_alert_time(snapshot["checked_at"])
        entry = json.dumps({
            "key": key, "body": body, "checked_at": snapshot["checked_at"],
            "expires_at": (checked + timedelta(seconds=ttl)).isoformat(),
        }, ensure_ascii=False)
        if client is not None:
            client.setex(key, ttl, entry)
            return
        _LOCAL_WARNING_CACHE[key] = entry
        if len(_LOCAL_WARNING_CACHE) > _LOCAL_WARNING_CACHE_MAX_ITEMS:
            _LOCAL_WARNING_CACHE.pop(next(iter(_LOCAL_WARNING_CACHE)))
    except Exception:
        logger.warning("无法保存预警缓存")


def unavailable_snapshot():
    return {
        "status": "unavailable", "warnings": [], "changes": [],
        "attributions": [], "checked_at": None, "expires_at": None,
    }


_unavailable = unavailable_snapshot


def _fetch(api_base, url):
    headers = get_qweather_request_headers(api_base=api_base)
    if not reserve_qweather_request("warning_now"):
        return None
    start = perf_counter()
    response = requests.get(url, headers=headers, timeout=10, allow_redirects=False)
    _record_external_api_timing("qweather_warning_now", (perf_counter() - start) * 1000, response.status_code)
    if response.status_code != 200:
        if response.status_code == 401:
            invalidate_qweather_token()
        return None

    return project_alerts(response.json())


def get_warning_snapshot(location_code):
    """区分查询不可用、明确空结果、有效消息和已结束消息。仅缓存验证通过的响应。"""
    if not reference_location(location_code):
        return unavailable_snapshot()
    try:
        if not is_qweather_configured():
            return unavailable_snapshot()
        api_base = _cfg("QWEATHER_API_BASE")
        url = _endpoint(api_base)
        key = f"weather:{_CACHE_VERSION}:{hashlib.sha256(url.encode()).hexdigest()}"
        ttl = _warning_cache_ttl_seconds()
        client = get_qweather_redis_client()
        # 县内共用请求，避免同一进程并发耗尽预算或让迟到的旧请求覆盖撤销消息。
        with _LOCAL_WARNING_CACHE_LOCK:
            if client is not None:
                _LOCAL_WARNING_CACHE.pop(key, None)
            cached = _read_cache(client, key, ttl)
            if cached is not None:
                return cached

            # 多进程共享 Redis 时，等待刷新后先重读，避免用旧响应覆盖其他进程核实的撤销。
            lock = getattr(client, "lock", None)
            guard = lock(f"{key}:refresh", timeout=30, blocking_timeout=3) if lock else nullcontext()
            with guard as lease:
                if lease is not None:
                    cached = _read_cache(client, key, ttl)
                    if cached is not None:
                        return cached
                body = _fetch(api_base, url)
                if body is None:
                    return unavailable_snapshot()
                checked = utcnow()
                snapshot = current_snapshot(body, checked, checked, checked + timedelta(seconds=ttl))
                if lease is not None and not lease.owned():
                    return unavailable_snapshot()
                _store_cache(client, key, ttl, body, snapshot)
                return snapshot
    except Exception:
        # 网络库异常可能带有认证头、请求或上游内容，均不写入日志。
        logger.warning("暂时无法核实参考点预警")
        return unavailable_snapshot()


def get_qweather_warnings(location_code: str) -> list[dict]:
    """兼容旧调用方。决策和展示应使用含状态和署名的 get_warning_snapshot。"""
    return get_warning_snapshot(location_code)["warnings"]


def reference_location(location):
    """只接受项目内明示的县域、村庄或同一个经纬度。不得把未知城市回退成默认县名。"""
    if not isinstance(location, str):
        return False
    label = location.strip()
    if label in _COUNTY_LABELS:
        return True
    point = _cfg("QWEATHER_CANONICAL_LOCATION") or _cfg("DEFAULT_LOCATION")
    if not isinstance(point, str):
        return False
    parts = [v.strip() for v in label.split(",")]
    coords = [v.strip() for v in point.split(",")]
    return (len(parts) == len(coords) == 2 and all(_COORDINATE.fullmatch(v) for v in parts + coords)
            and tuple(map(float, coords)) == tuple(map(float, parts)))


def reference_pair(pair):
    """家庭所属区域须可核验。详细地点不外发，已知异地、位置编号或坐标冲突均停止套用。"""
    raw_region = getattr(pair, "community_code", None)
    raw_query = getattr(pair, "location_query", None)
    if any(value is not None and not isinstance(value, str) for value in (raw_region, raw_query)):
        return False
    region, query = (raw_region or "").strip(), (raw_query or "").strip()
    if len(region) > 100 or len(query) > 200 or region in _FAMILY_UNKNOWN or query in _FAMILY_UNKNOWN:
        return False
    if _FAMILY_TAG in region or _FAMILY_TAG in query:
        return region == query and region in FAMILY_REFERENCES
    # 历史档案中，县域标识可能与私人备注分开保存。只用已有的明确县域标识，
    # 不从备注中猜测所处乡镇，更不把包含县名的任意新字符串视为授权。
    if not reference_location(region or query):
        return False
    if query in (_cfg("CITY_LOCATION_MAP") or {}) or query.isdigit() or "," in query or "，" in query:
        return reference_location(query)
    return True


def family_weather_location(pair):
    """网站只将核对通过的有效照护关系映射到县点，不传递家庭原地点。"""
    if pair is None or getattr(pair, "status", None) != "active" or not reference_pair(pair):
        return None
    return DEFAULT_CITY_LABEL


def reference_snapshot(location, *, clock=None):
    """网站和 API 共用。地点核验先于缓存查询，返回时再检查消息、查询时刻和缓存边界。"""
    point = _cfg("QWEATHER_CANONICAL_LOCATION") or _cfg("DEFAULT_LOCATION")
    in_area = reference_location(location)
    try:
        snapshot = get_warning_snapshot(point) if in_area else None
        now = (clock or utcnow)()
        result = recheck_snapshot(snapshot, now) if snapshot and snapshot.get("status") != "unavailable" else unavailable_snapshot()
    except Exception:
        logger.warning("暂不能确认参考点的预警时效")
        now = (clock or utcnow)()
        result = unavailable_snapshot()
    return dict(result, scope="reference_point" if in_area else "out_of_scope",
                location=REFERENCE_LABEL if in_area else None, served_at=now.isoformat())
