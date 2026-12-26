# -*- coding: utf-8 -*-
"""和风天气月度调用预算保护。"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import logging
import os
import threading

from flask import current_app, has_app_context

from core.time_utils import now_local
from utils.parsers import parse_bool, parse_int

logger = logging.getLogger(__name__)

DEFAULT_MONTHLY_LIMIT = 40000
_REDIS_BUDGET_PREFIX = "qweather:budget:app:v2"
_REDIS_CLIENT_EXTENSION_KEY = "qweather_budget_redis_client"
_LOCAL_LOCK = threading.Lock()
_LOCAL_TOTALS = defaultdict(int)
_LOCAL_ENDPOINTS = defaultdict(lambda: defaultdict(int))
_BLOCKED_LOGGED = set()

_RESERVE_MONTHLY_BUDGET = """
-- Redis 计数器是有符号 64 位整数；用十进制字符串比较，避免 Lua 浮点数舍入。
local MAX_COUNT = '9223372036854775807'
local function less(a, b)
    if #a == #b then return a < b end
    return #a < #b
end
local function valid_count(value)
    return (value == '0' or value:match('^[1-9]%d*$')) and not less(MAX_COUNT, value)
end

local total_raw = redis.call('GET', KEYS[1])
local total = total_raw or '0'
if not valid_count(total) then return redis.error_reply('ERR invalid budget total') end
if not less(total, ARGV[2]) then return 0 end

-- Lua 运行时错误不会回滚此前的写入，先读满本次涉及的键和字段。
local count = redis.call('HGET', KEYS[2], ARGV[1]) or '0'
local hash_ttl = redis.call('PTTL', KEYS[2])
if not valid_count(count) or less(total, count) or total == MAX_COUNT then
    return redis.error_reply('ERR invalid budget endpoint count or counter capacity')
end
if (not total_raw and hash_ttl ~= -2) or (total ~= '0' and hash_ttl == -2) then
    return redis.error_reply('ERR incomplete budget keys')
end

-- 沿用已有总量的到期日。缺失时优先使用端点的到期日，再取本月配置。
local ttl = redis.call('PTTL', KEYS[1])
if ttl < 0 then ttl = hash_ttl end
if ttl < 0 then ttl = tonumber(ARGV[3]) end
ttl = math.max(1, ttl)
if redis.acl_check_cmd and not (
    redis.acl_check_cmd('INCR', KEYS[1]) and redis.acl_check_cmd('HINCRBY', KEYS[2], ARGV[1], 1)
    and redis.acl_check_cmd('PEXPIRE', KEYS[1], ttl) and redis.acl_check_cmd('PEXPIRE', KEYS[2], ttl)
) then return redis.error_reply('NOPERM budget reservation commands are not permitted') end

redis.call('INCR', KEYS[1])
redis.call('HINCRBY', KEYS[2], ARGV[1], 1)
redis.call('PEXPIRE', KEYS[1], ttl)
redis.call('PEXPIRE', KEYS[2], ttl)
return 1
"""


def _config_value(key, default=None):
    if has_app_context():
        return current_app.config.get(key, default)
    return os.getenv(key, default)


def _monthly_limit():
    return max(
        parse_int(
            _config_value("QWEATHER_MONTHLY_REQUEST_LIMIT", DEFAULT_MONTHLY_LIMIT),
            default=DEFAULT_MONTHLY_LIMIT,
        ),
        0,
    )


def _redis_url():
    value = (
        _config_value("WEATHER_CACHE_REDIS_URL", "")
        or _config_value("REDIS_URL", "")
        or ""
    )
    return str(value).strip()


def _fail_closed():
    return parse_bool(
        _config_value("QWEATHER_BUDGET_FAIL_CLOSED", "1"),
        default=True,
    )


def _month_key(now=None):
    now = now or now_local()
    return now.strftime("%Y-%m")


def _seconds_until_expiry(now=None):
    """预算键保留到下月开始后两天，便于跨月审计。"""
    now = now or now_local()
    if now.month == 12:
        next_month = datetime(now.year + 1, 1, 1)
    else:
        next_month = datetime(now.year, now.month + 1, 1)
    return max(int((next_month - now).total_seconds()) + 2 * 86400, 86400)


def _redis_budget_keys(month):
    """使用应用专属键，供应商控制台历史总量不得写入这里。"""
    prefix = f"{_REDIS_BUDGET_PREFIX}:{month}"
    return f"{prefix}:total", f"{prefix}:endpoints"


def get_qweather_redis_client():
    """返回预算与短期天气缓存共用的 Redis 客户端。"""
    if not has_app_context():
        return None
    cached = current_app.extensions.get(_REDIS_CLIENT_EXTENSION_KEY)
    if cached is not None:
        return cached
    redis_url = _redis_url()
    if not redis_url:
        return None
    try:
        import redis  # type: ignore

        client = redis.Redis.from_url(redis_url, decode_responses=True)
    except Exception as exc:
        logger.warning("和风天气预算 Redis 初始化失败，异常类型=%s", type(exc).__name__)
        return None
    current_app.extensions[_REDIS_CLIENT_EXTENSION_KEY] = client
    return client


def _log_blocked_once(month, limit, backend):
    key = (month, backend)
    if key in _BLOCKED_LOGGED:
        return
    _BLOCKED_LOGGED.add(key)
    logger.error(
        "和风天气月度调用保护已生效: month=%s limit=%s backend=%s，后续请求将使用备用源。",
        month,
        limit,
        backend,
    )


def _reserve_local(month, endpoint, limit):
    with _LOCAL_LOCK:
        if _LOCAL_TOTALS[month] >= limit:
            _log_blocked_once(month, limit, "local")
            return False
        _LOCAL_TOTALS[month] += 1
        _LOCAL_ENDPOINTS[month][endpoint] += 1
        return True


def _reserve_redis_once(client, total_key, endpoint_key, endpoint, limit, ttl_seconds):
    """从共享池独占一条连接发一次非幂等命令，避免 redis-py 超时后重发。"""
    pool = client.connection_pool
    connection = pool.get_connection("EVAL")
    try:
        connection.send_command(
            "EVAL", _RESERVE_MONTHLY_BUDGET, 2, total_key, endpoint_key,
            endpoint, limit, ttl_seconds * 1000,
        )
        return client.parse_response(connection, "EVAL")
    except BaseException:
        # 若响应未读完，先断开再还池，下一位调用方才能读到自己的回复。
        connection.disconnect()
        raise
    finally:
        pool.release(connection)


def reserve_qweather_request(endpoint):
    """在发出一次和风请求前预占月度额度。"""
    endpoint = str(endpoint or "unknown").strip() or "unknown"
    limit = _monthly_limit()
    if limit <= 0:
        _log_blocked_once(_month_key(), limit, "disabled")
        return False

    now = now_local()
    month = _month_key(now)
    client = get_qweather_redis_client()
    redis_configured = bool(_redis_url())
    if client is not None:
        total_key, endpoint_key = _redis_budget_keys(month)
        try:
            reserved = _reserve_redis_once(
                client, total_key, endpoint_key, endpoint, limit, _seconds_until_expiry(now),
            )
            if reserved == 1:
                return True
            if reserved == 0:
                _log_blocked_once(month, limit, "redis")
                return False
            raise ValueError("无法识别的 Redis 预算预占结果")
        except Exception as exc:
            # 回复丢失时服务端可能已完成计数，此处不重试预占。
            logger.error("和风天气预算 Redis 预占未确认，异常类型=%s", type(exc).__name__)
            if redis_configured and _fail_closed():
                _log_blocked_once(month, limit, "redis-error")
                return False
    elif redis_configured and _fail_closed():
        _log_blocked_once(month, limit, "redis-unavailable")
        return False

    return _reserve_local(month, endpoint, limit)


def get_qweather_budget_snapshot():
    """返回当前月预算快照，供运维核验使用。"""
    now = now_local()
    month = _month_key(now)
    limit = _monthly_limit()
    client = get_qweather_redis_client()
    if client is not None:
        try:
            total_key, endpoint_key = _redis_budget_keys(month)
            with client.pipeline(transaction=True) as pipe:
                total_value, endpoints = pipe.get(total_key).hgetall(endpoint_key).execute()
            total = int(total_value or 0)
            return {
                "month": month,
                "limit": limit,
                "used": total,
                "remaining": max(limit - total, 0),
                "backend": "redis",
                "endpoints": {key: int(value) for key, value in endpoints.items()},
            }
        except Exception as exc:
            logger.warning("读取和风天气预算快照失败，异常类型=%s", type(exc).__name__)

    with _LOCAL_LOCK:
        total = int(_LOCAL_TOTALS.get(month, 0))
        endpoints = dict(_LOCAL_ENDPOINTS.get(month, {}))
    return {
        "month": month,
        "limit": limit,
        "used": total,
        "remaining": max(limit - total, 0),
        "backend": "local",
        "endpoints": endpoints,
    }
