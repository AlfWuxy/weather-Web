# -*- coding: utf-8 -*-
"""QWeather warning (official alerts) fetch + normalization.

Pilot strategy:
- Prefer official warnings (QWeather /warning/now)
- Caller may fall back to threshold rules if no warnings
"""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Dict, List

import requests
from flask import current_app, has_app_context

from core.config import app_setting

from services.external_api import record_external_api_timing as _record_external_api_timing
from services.qweather_auth import (
    QWeatherAuthError,
    get_qweather_request_headers,
    invalidate_qweather_token,
    is_qweather_configured,
    qweather_error_log_label,
)
from services.qweather_budget import get_qweather_redis_client, reserve_qweather_request
from utils.parsers import parse_int

logger = logging.getLogger(__name__)

_CACHE_MISS = object()
_LOCAL_WARNING_CACHE_KEY = "qweather_local_warning_cache"
_LOCAL_WARNING_CACHE_MAX_ITEMS = 128

_CAP_SEVERITY_ALLOWED = {"Extreme", "Severe", "Moderate", "Minor", "Unknown"}
_CAP_CERTAINTY_ALLOWED = {"Observed", "Likely", "Possible", "Unlikely", "Unknown"}
_CAP_URGENCY_ALLOWED = {"Immediate", "Expected", "Future", "Past", "Unknown"}
_LEVEL_TO_CAP_SEVERITY = {
    "红": "Severe",
    "橙": "Moderate",
    "黄": "Minor",
    "蓝": "Minor",
}


class _LocalWarningCache:
    """每个应用保存独立的序列化快照，锁只保护本地读写及淘汰。"""

    def __init__(self):
        self._entries = {}
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return _CACHE_MISS
            expires_at, payload = item
            if expires_at <= time.monotonic():
                del self._entries[key]
                return _CACHE_MISS
        # 调用方修改嵌套预警字段也不会污染下一次读取。
        return json.loads(payload)

    def put(self, key, payload, ttl_seconds):
        with self._lock:
            self._entries[key] = (time.monotonic() + ttl_seconds, payload)
            if len(self._entries) > _LOCAL_WARNING_CACHE_MAX_ITEMS:
                oldest = min(self._entries, key=lambda key: self._entries[key][0])
                del self._entries[oldest]


def _local_warning_cache():
    if not has_app_context():
        return None
    extensions = current_app.extensions
    cache = extensions.get(_LOCAL_WARNING_CACHE_KEY)
    if cache is None:
        # 并发首次访问时只采用一个缓存及其配套锁。
        cache = extensions.setdefault(_LOCAL_WARNING_CACHE_KEY, _LocalWarningCache())
    return cache


def _valid_warning_list(value):
    return isinstance(value, list) and all(isinstance(item, dict) for item in value)


def _provider_warning_items(payload):
    fields = (payload.get("warning"), payload.get("warnings"))
    for value in fields:
        if value:
            return value if isinstance(value, list) else None
    # 只有空数组、缺省和 null 可作为无预警缓存。空字符串、0 等属于错型。
    if any(value is not None and not isinstance(value, list) for value in fields):
        return None
    return []


def _warning_cache_ttl_seconds():
    minutes = max(
        parse_int(app_setting("QWEATHER_WARNING_CACHE_TTL_MINUTES", 30), default=30),
        10,
    )
    return minutes * 60


def _canonical_location(location_code):
    """当前产品只提供都昌县天气，所有村庄共用县级预警。"""
    canonical = app_setting("QWEATHER_CANONICAL_LOCATION") or app_setting("DEFAULT_LOCATION")
    return str(canonical or location_code or "").strip()


def _warning_cache_key(location_code):
    return f"weather:qweather_warnings:{location_code}"


def _get_cached_warnings(location_code):
    cache_key = _warning_cache_key(location_code)
    client = get_qweather_redis_client()
    if client is not None:
        try:
            payload = client.get(cache_key)
            if payload is not None:
                parsed = json.loads(payload)
                if _valid_warning_list(parsed):
                    return parsed
        except Exception as exc:
            logger.warning("和风预警 Redis 缓存读取失败: %s", type(exc).__name__)

    cache = _local_warning_cache()
    return cache.get(cache_key) if cache is not None else _CACHE_MISS


def _set_cached_warnings(location_code, warnings):
    if not _valid_warning_list(warnings):
        return
    cache_key = _warning_cache_key(location_code)
    ttl_seconds = _warning_cache_ttl_seconds()
    try:
        payload = json.dumps(warnings, ensure_ascii=False)
    except (TypeError, ValueError, RecursionError):
        logger.warning("预警内容无法序列化，跳过缓存")
        return
    client = get_qweather_redis_client()
    if client is not None:
        try:
            client.setex(cache_key, ttl_seconds, payload)
        except Exception as exc:
            logger.warning("和风预警 Redis 缓存写入失败: %s", type(exc).__name__)

    cache = _local_warning_cache()
    if cache is not None:
        cache.put(cache_key, payload, ttl_seconds)


def _normalize_cap_enum(value, allowed, default):
    text = str(value or "").strip()
    if not text:
        return default
    # Direct CAP value
    cap = text[:1].upper() + text[1:].lower()
    if cap in allowed:
        return cap
    # 中文兜底
    lowered = text.lower()
    if lowered in ("极高", "特别严重"):
        return "Extreme"
    if lowered in ("高", "严重"):
        return "Severe"
    if lowered in ("中", "中等"):
        return "Moderate"
    if lowered in ("低", "一般"):
        return "Minor"
    return default


def _level_to_cap_severity(level):
    level_text = str(level or "")
    for key, cap_value in _LEVEL_TO_CAP_SEVERITY.items():
        if key in level_text:
            return cap_value
    return "Unknown"


def get_qweather_warnings(location_code: str) -> List[Dict[str, Any]]:
    """Fetch QWeather warnings and normalize fields.

    Returns a list of dicts (may be empty). Never raises for network/parse issues.
    """
    location_code = (str(location_code).strip() if location_code is not None else "")
    if not location_code:
        return []

    location_code = _canonical_location(location_code)

    api_base = (app_setting("QWEATHER_API_BASE") or "").strip()
    if not api_base or not is_qweather_configured():
        return []

    cached = _get_cached_warnings(location_code)
    if cached is not _CACHE_MISS:
        return cached

    url = f"{api_base.rstrip('/')}/warning/now"
    params = {"location": location_code}

    try:
        headers = get_qweather_request_headers(api_base=api_base)
    except QWeatherAuthError as exc:
        logger.warning("QWeather warning auth failed: %s", qweather_error_log_label(exc))
        return []

    if not reserve_qweather_request("warning_now"):
        logger.warning("和风天气月度额度保护：跳过官方预警请求")
        return []

    start_ts = time.perf_counter()
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=10)
        _record_external_api_timing("qweather_warning_now", (time.perf_counter() - start_ts) * 1000, resp.status_code)
        if resp.status_code != 200:
            if resp.status_code == 401:
                invalidate_qweather_token()
            logger.info("QWeather warning http=%s", resp.status_code)
            return []
        payload = resp.json()
    except Exception as exc:
        logger.info("QWeather warning fetch failed: %s", type(exc).__name__)
        return []

    try:
        if str(payload.get("code")) != "200":
            if str(payload.get("code")) == "401":
                invalidate_qweather_token()
            return []
        raw_list = _provider_warning_items(payload)
        if raw_list is None:
            return []
    except (AttributeError, TypeError, ValueError) as exc:
        logger.debug("预警数据解析异常: %s", type(exc).__name__)
        return []

    normalized: List[Dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        level_text = item.get("level") or item.get("severity") or item.get("severityColor") or ""
        cap_severity = _normalize_cap_enum(
            item.get("severity") or item.get("severityColor"),
            _CAP_SEVERITY_ALLOWED,
            _level_to_cap_severity(level_text),
        )
        cap_certainty = _normalize_cap_enum(
            item.get("certainty"),
            _CAP_CERTAINTY_ALLOWED,
            "Likely",
        )
        cap_urgency = _normalize_cap_enum(
            item.get("urgency"),
            _CAP_URGENCY_ALLOWED,
            "Expected",
        )
        instruction = item.get("instruction") or item.get("instructionText") or ""
        # Field names vary across providers/versions; be forgiving.
        normalized.append(
            {
                "title": item.get("title") or item.get("name") or "",
                "type": item.get("typeName") or item.get("type") or item.get("typeId") or "",
                "level": level_text,
                "text": item.get("text") or item.get("description") or "",
                "start_time": item.get("startTime") or item.get("start") or item.get("pubTime") or "",
                "end_time": item.get("endTime") or item.get("end") or "",
                # CAP-style normalized semantics for downstream decision engines.
                "severity": cap_severity,
                "certainty": cap_certainty,
                "urgency": cap_urgency,
                "response": item.get("responseType") or item.get("response") or "",
                "instruction": instruction,
                "raw": item,
            }
        )
    # 保留供应商空结果和可选字段的回退。非空列表全为无效元素时跳过缓存。
    if normalized or not raw_list:
        _set_cached_warnings(location_code, normalized)
    return normalized
