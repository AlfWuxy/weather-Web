# -*- coding: utf-8 -*-
"""社区风险分析结果缓存。"""
import hashlib
import json
import logging
import secrets
import time
from threading import Lock
from weakref import WeakKeyDictionary

from flask import current_app

from core import redis_cache
from services.community_risk_inputs import DEFAULT_WINDOW_DAYS, clamp_window_days, normalize_disease_filter

logger = logging.getLogger(__name__)

# 应用释放后自动回收其缓存；互斥锁仅保护内存，不覆盖数据库或 Redis I/O。
_LOCAL_CACHES = WeakKeyDictionary()
_LOCAL_LOCK = Lock()
_LOCAL_CACHE_MAX_ITEMS = 128
_REDIS_UNAVAILABLE = object()
_WEATHER_SIGNATURE_KEYS = (
    'temperature',
    'temperature_max',
    'temperature_min',
    'humidity',
    'aqi',
    'weather_condition',
    'wind_speed',
)
_LAG_TEMPERATURE_KEYS = (
    'lag_temperatures',
    'temperature_lags',
    'temperature_history',
    'historical_temperatures',
)


def clear_local_community_risk_cache():
    """清空进程内缓存，便于测试隔离。"""
    with _LOCAL_LOCK:
        _LOCAL_CACHES.clear()


def _normalize_cache_value(value):
    if isinstance(value, float):
        return round(value, 3)
    if isinstance(value, int):
        return value
    if isinstance(value, (list, tuple)):
        normalized = []
        for item in value:
            if item is None:
                continue
            normalized.append(_normalize_cache_value(item))
        return normalized
    if isinstance(value, dict):
        return {
            str(key): _normalize_cache_value(item)
            for key, item in sorted(value.items())
            if item is not None
        }
    return value


def build_community_weather_signature(weather_data):
    """提取社区风险计算实际依赖的天气字段，供缓存键复用。"""
    if not isinstance(weather_data, dict):
        return {}

    signature = {}
    for key in _WEATHER_SIGNATURE_KEYS:
        value = weather_data.get(key)
        if value is not None:
            signature[key] = _normalize_cache_value(value)

    for key in _LAG_TEMPERATURE_KEYS:
        value = weather_data.get(key)
        if isinstance(value, (list, tuple)) and value:
            signature['lag_temperatures'] = _normalize_cache_value(value)
            break

    return signature


def _normalize_window_days(window_days):
    try:
        return clamp_window_days(window_days or DEFAULT_WINDOW_DAYS)
    except (TypeError, ValueError):
        return DEFAULT_WINDOW_DAYS


def build_community_risk_cache_params(
    analysis_date=None,
    window_days=DEFAULT_WINDOW_DAYS,
    disease_filter='',
    city='',
    weather_data=None,
    community_scope=None,
):
    """统一生成 API 与预计算任务共享的社区风险缓存参数。"""
    if hasattr(analysis_date, 'isoformat'):
        analysis_date = analysis_date.isoformat()
    elif analysis_date is None:
        analysis_date = ''
    else:
        analysis_date = str(analysis_date)

    return {
        'privacy_version': 2,
        'community_scope': None if community_scope is None else sorted(set(community_scope)),
        'analysis_date': analysis_date,
        'window_days': _normalize_window_days(window_days),
        'disease_filter': normalize_disease_filter(disease_filter),
        'city': str(city or '').strip(),
        'weather': build_community_weather_signature(weather_data),
    }


def _now_ts():
    return time.time()


def _cache_ttl_seconds():
    ttl = current_app.config.get('COMMUNITY_RISK_CACHE_TTL_SECONDS', 600)
    try:
        ttl = int(ttl)
    except (TypeError, ValueError):
        ttl = 600
    return max(ttl, 60)


def _cache_lock_seconds():
    seconds = current_app.config.get('COMMUNITY_RISK_CACHE_LOCK_SECONDS', 20)
    try:
        seconds = int(seconds)
    except (TypeError, ValueError):
        seconds = 20
    return max(seconds, 5)


def _cache_wait_seconds():
    seconds = current_app.config.get('COMMUNITY_RISK_CACHE_WAIT_SECONDS', 1.2)
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        seconds = 1.2
    return min(max(seconds, 0.0), 5.0)


def _build_cache_key(cache_params):
    normalized = json.dumps(
        cache_params,
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':')
    )
    digest = hashlib.sha256(normalized.encode('utf-8')).hexdigest()
    return f'community_risk:v2:{digest}'


def _get_from_local_cache(cache_key):
    with _LOCAL_LOCK:
        entries = _LOCAL_CACHES.get(current_app._get_current_object(), {})
        item = entries.get(cache_key)
        if item is None:
            return None
        expires_at, payload = item
        if expires_at <= _now_ts():
            del entries[cache_key]
            return None
        return payload


def _set_local_cache(cache_key, payload, ttl_seconds):
    now = _now_ts()
    with _LOCAL_LOCK:
        entries = _LOCAL_CACHES.setdefault(current_app._get_current_object(), {})
        entries.pop(cache_key, None)
        if len(entries) >= _LOCAL_CACHE_MAX_ITEMS:
            for key in [key for key, (expiry, _) in entries.items() if expiry <= now]:
                del entries[key]
            if len(entries) >= _LOCAL_CACHE_MAX_ITEMS:
                del entries[next(iter(entries))]
        entries[cache_key] = (now + ttl_seconds, payload)


def _wait_for_redis_cache(cache_key, ttl_seconds):
    """等待其他请求填充缓存，避免多人同时重复计算。"""
    deadline = _now_ts() + _cache_wait_seconds()
    while _now_ts() < deadline:
        time.sleep(0.12)
        client = redis_cache.get_client()
        payload = redis_cache.read_json(client, cache_key, unavailable=_REDIS_UNAVAILABLE)
        if payload is _REDIS_UNAVAILABLE:
            return None
        if payload is not None:
            _set_local_cache(cache_key, payload, ttl_seconds)
            return payload
    return None


# 发布数据和释放租约在 Redis 内一次完成。异常退出只能释放本次取得的租约。
_FINISH_LEASE = """
local owner = redis.call('GET', KEYS[1])
if owner and owner ~= ARGV[1] then return 0 end
if #KEYS == 1 then return redis.call('DEL', KEYS[1]) end
local mode = 'NX'
-- 只有原租约仍有效且损坏原文未变时，才允许替换已有值。
if owner == ARGV[1] and ARGV[4] and redis.pcall('GET', KEYS[2]) == ARGV[4] then
    mode = 'XX'
end
local published = redis.call('SET', KEYS[2], ARGV[3], 'EX', ARGV[2], mode)
if owner then redis.call('DEL', KEYS[1]) end
return published and 1 or 0
"""


def get_or_build_community_risk_result(cache_params, builder):
    """读取当前应用或 Redis 的结果，计算结束后原子保护其他任务的租约和结果。"""
    ttl_seconds = _cache_ttl_seconds()
    cache_key = _build_cache_key(cache_params)
    local_payload = _get_from_local_cache(cache_key)
    if local_payload is not None:
        return local_payload, True

    client = redis_cache.get_client()
    if client is None:
        # 纯本地模式可以缓存。共享缓存暂时失联时，应给恢复后的读取留出机会。
        local_only = not redis_cache.is_configured()
        payload = builder()
        if local_only and payload is not None:
            _set_local_cache(cache_key, payload, ttl_seconds)
        return payload, False

    redis_payload = redis_cache.read_json(client, cache_key, unavailable=_REDIS_UNAVAILABLE)
    if redis_payload is _REDIS_UNAVAILABLE:
        return builder(), False
    if redis_payload is not None:
        _set_local_cache(cache_key, redis_payload, ttl_seconds)
        return redis_payload, True

    lock_key = cache_key + ':lock'
    token = secrets.token_hex(16)
    try:
        acquired = client.set(lock_key, token, nx=True, ex=_cache_lock_seconds())
    except Exception as exc:
        logger.warning("社区风险缓存加锁失败，退回本地计算: %s", type(exc).__name__)
        acquired = _REDIS_UNAVAILABLE
    if acquired is _REDIS_UNAVAILABLE:
        # 离开连接异常处理后再计算，避免把连接详情串入计算异常。
        return builder(), False
    if not acquired:
        waited = _wait_for_redis_cache(cache_key, ttl_seconds)
        if waited is not None:
            return waited, True
        # 等待超时或失联时只返回本次计算，结果由持有租约的任务发布。
        return builder(), False

    completed = False
    try:
        # 先完成的任务可能在首次读取与取得租约之间已经发布。
        redis_payload, observed_raw = redis_cache.read_json_with_raw(client, cache_key)
        if redis_payload is not None:
            _set_local_cache(cache_key, redis_payload, ttl_seconds)
            return redis_payload, True
        payload = builder()
        if payload is None:
            return None, False
        expected_raw = (observed_raw,) if observed_raw is not None else ()
        try:
            published = client.eval(_FINISH_LEASE, 2, lock_key, cache_key, token, ttl_seconds,
                                    json.dumps(payload, ensure_ascii=False), *expected_raw)
            completed = True
        except Exception as exc:
            logger.warning("社区风险共享缓存写入未确认，本次直接返回: %s", type(exc).__name__)
            published = False
        if published:
            _set_local_cache(cache_key, payload, ttl_seconds)
        return payload, False
    finally:
        if not completed:
            try:
                client.eval(_FINISH_LEASE, 1, lock_key, token)
            except Exception as exc:
                logger.debug("社区风险缓存解锁失败: %s", type(exc).__name__)
