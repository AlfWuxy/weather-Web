"""应用内 Redis 缓存连接、故障冷却与 JSON 编解码。"""
import json
import logging
import time

from flask import current_app, has_app_context

from utils.parsers import safe_json_loads

# 沿用原有日志分类，方便连续查询迁移前后的缓存故障。
logger = logging.getLogger('core.weather')
_REDIS_CLIENT_KEY = 'redis_client'
_REDIS_UNAVAILABLE_KEY = 'redis_unavailable'
_REDIS_COOLDOWN_SECONDS = 60


def _redis_in_cooldown():
    if not has_app_context():
        return True
    unavailable_until = current_app.extensions.get(_REDIS_UNAVAILABLE_KEY)
    if not unavailable_until:
        return False
    if isinstance(unavailable_until, (int, float)):
        if time.time() < unavailable_until:
            return True
        current_app.extensions.pop(_REDIS_UNAVAILABLE_KEY, None)
        return False
    current_app.extensions[_REDIS_UNAVAILABLE_KEY] = time.time() + _REDIS_COOLDOWN_SECONDS
    return True


def _mark_redis_unavailable():
    if has_app_context():
        current_app.extensions[_REDIS_UNAVAILABLE_KEY] = time.time() + _REDIS_COOLDOWN_SECONDS


def _mark_redis_available():
    if has_app_context():
        current_app.extensions.pop(_REDIS_UNAVAILABLE_KEY, None)


def _configured_url():
    url = current_app.config.get('WEATHER_CACHE_REDIS_URL') or current_app.config.get('REDIS_URL') or ''
    return url.strip() if isinstance(url, str) else url


def is_configured():
    """已注入客户端或配置了地址时，共享缓存暂时不可读也不能视作纯本地模式。"""
    return has_app_context() and (
        current_app.extensions.get(_REDIS_CLIENT_KEY) is not None or bool(_configured_url())
    )


def get_client():
    """获取本应用可用的连接，未配置或冷却期间返回 None。"""
    if not has_app_context():
        return None
    if _redis_in_cooldown():
        return None
    if _REDIS_CLIENT_KEY in current_app.extensions:
        return current_app.extensions.get(_REDIS_CLIENT_KEY)
    redis_url = _configured_url()
    if not redis_url:
        _mark_redis_unavailable()
        return None
    try:
        import redis  # type: ignore
    except ImportError:
        logger.warning("redis 未安装，跳过 Redis 缓存。")
        _mark_redis_unavailable()
        return None
    try:
        client = redis.Redis.from_url(redis_url, decode_responses=True)
    except Exception as exc:
        logger.warning("Redis 初始化失败: %s", type(exc).__name__)
        _mark_redis_unavailable()
        return None
    current_app.extensions[_REDIS_CLIENT_KEY] = client
    _mark_redis_available()
    return client


def read_json_with_raw(client, key, *, unavailable=None):
    """返回解析值与同一次 GET 的原文。无连接或 GET 失败时，解析值为指定的失联标记。"""
    if client is None:
        return unavailable, None
    try:
        payload = client.get(key)
        _mark_redis_available()
    except Exception as exc:
        logger.warning("Redis 读取失败，已跳过: %s", type(exc).__name__)
        _mark_redis_unavailable()
        return unavailable, None
    if payload is None:
        return None, None
    return safe_json_loads(payload, None), payload


def read_json(client, key, *, unavailable=None):
    """未命中或损坏均返回 None。调用方可指定失联标记，合法空值仍原样返回。"""
    value, _ = read_json_with_raw(client, key, unavailable=unavailable)
    return value


_PUBLISH_IF_UNCHANGED = """
local current = redis.call('GET', KEYS[1])
if current and current ~= ARGV[3] and current ~= ARGV[4] then return 0 end
redis.call('SETEX', KEYS[1], ARGV[1], ARGV[2])
return 1
"""


def write_json_if_unchanged(client, key, ttl_seconds, payload, observed_raw, replaced_raw=None):
    """只填空位、替换初读原文或本次已在数据库替换的上一版。"""
    if client is None:
        return
    expected = tuple(dict.fromkeys(raw for raw in (observed_raw, replaced_raw) if raw is not None))
    try:
        client.eval(_PUBLISH_IF_UNCHANGED, 1, key, ttl_seconds, json.dumps(payload, ensure_ascii=False), *expected)
        _mark_redis_available()
    except Exception as exc:
        logger.warning("Redis 写入失败，已忽略: %s", type(exc).__name__)
        _mark_redis_unavailable()
