# -*- coding: utf-8 -*-
"""Weather-related helpers."""
from datetime import datetime, timedelta, timezone
import json
import logging
import math
from threading import Lock
import time

from flask import current_app, session, has_app_context, has_request_context, request
from flask_login import current_user

from core.constants import DEFAULT_CITY_LABEL, WEATHER_CACHE_TTL_MINUTES
from core.guest import is_guest_user
from core.provider_flags import SOURCE_FIELDS, valid_source_flags
from core.heat_inputs import (
    daily_extremes, heat_ready, measurement, parse_stamp, recent, trusted, wind_speed_ms,
)
from core.weather_evidence import forecast_provenance, normalize_hours, point_hash, point_identity
from core.extensions import db
from core.db_models import Community, ForecastCache, WeatherCache, WeatherData
from core.time_utils import (
    ensure_utc_aware,
    local_datetime_to_utc,
    today_local,
    utcnow,
)
from utils.parsers import parse_bool, safe_json_loads

logger = logging.getLogger(__name__)
_weather_fetcher = None
_REDIS_CLIENT_KEY = 'redis_client'
_REDIS_UNAVAILABLE_KEY = 'redis_unavailable'
_REDIS_COOLDOWN_SECONDS = 60
_QWEATHER_FORECAST_NEGATIVE_CACHE = {}
_QWEATHER_FORECAST_NEGATIVE_CACHE_LOCK = Lock()
_WEATHER_VALUE_RANGES = {
    'temperature': (-90.0, 60.0),
    'temperature_max': (-90.0, 60.0),
    'temperature_min': (-90.0, 60.0),
    'humidity': (0.0, 100.0),
    'pressure': (800.0, 1100.0),
    'wind_speed': (0.0, 150.0),
    'pm25': (0.0, 1000.0),
    'aqi': (0.0, 500.0),
}


def register_weather_fetcher(fetcher):
    """Register a weather fetcher for dependency injection."""
    global _weather_fetcher
    _weather_fetcher = fetcher
    if has_app_context():
        current_app.extensions['weather_fetcher'] = fetcher
    return fetcher


def get_weather_fetcher():
    if has_app_context():
        return current_app.extensions.get('weather_fetcher') or _weather_fetcher
    return _weather_fetcher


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


def _get_redis_client():
    if not has_app_context():
        return None
    if _redis_in_cooldown():
        return None
    if _REDIS_CLIENT_KEY in current_app.extensions:
        return current_app.extensions.get(_REDIS_CLIENT_KEY)
    redis_url = (
        current_app.config.get('WEATHER_CACHE_REDIS_URL')
        or current_app.config.get('REDIS_URL')
        or ''
    )
    redis_url = redis_url.strip() if isinstance(redis_url, str) else redis_url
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
        logger.warning("Redis 初始化失败: %s", exc)
        _mark_redis_unavailable()
        return None
    current_app.extensions[_REDIS_CLIENT_KEY] = client
    _mark_redis_available()
    return client


def _redis_cache_key(prefix, *parts):
    safe_parts = [str(part).strip() for part in parts if part is not None]
    return ':'.join([prefix] + safe_parts)


def _redis_get_json(client, key, default):
    if client is None:
        return None
    try:
        payload = client.get(key)
        _mark_redis_available()
    except Exception as exc:
        logger.warning("Redis 读取失败，已跳过: %s", exc)
        _mark_redis_unavailable()
        return None
    if not payload:
        return None
    return safe_json_loads(payload, default)


def _redis_set_json(client, key, ttl_seconds, payload):
    if client is None:
        return
    try:
        client.setex(key, ttl_seconds, json.dumps(payload, ensure_ascii=False))
        _mark_redis_available()
    except Exception as exc:
        logger.warning("Redis 写入失败，已忽略: %s", exc)
        _mark_redis_unavailable()


def _weather_field(weather_data, field, default=None):
    """同时读取 dict 与 SimpleNamespace/ORM 风格天气对象。"""
    if isinstance(weather_data, dict):
        return weather_data.get(field, default)
    return getattr(weather_data, field, default)


def normalize_weather_observed_at(value):
    """把上游观测时间标准化为 UTC ISO 8601；无效值返回 None。"""
    if value is None:
        return None
    datetime_input = isinstance(value, datetime)
    if datetime_input:
        parsed = value
    else:
        raw = str(value).strip()
        # 只有日期不构成观测时刻，避免午夜附近被误判为 fresh。
        if not raw or ('T' not in raw and ' ' not in raw):
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        except (TypeError, ValueError):
            return None
    try:
        if parsed.tzinfo is None:
            # ORM/SQLite 可能丢失 timezone 标记，datetime 输入按已标准化 UTC 处理。
            parsed = (
                parsed.replace(tzinfo=timezone.utc)
                if datetime_input
                else local_datetime_to_utc(parsed)
            )
        else:
            parsed = parsed.astimezone(timezone.utc)
    except Exception:
        return None
    return parsed.isoformat(timespec='seconds')


def _weather_freshness_minutes(config_key, default):
    value = default
    if has_app_context():
        value = current_app.config.get(config_key, default)
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(parsed) or parsed < 0:
        return float(default)
    return parsed


def is_weather_observation_fresh(
    weather_data,
    now=None,
    max_age_minutes=None,
    future_tolerance_minutes=None,
):
    """校验观测时间存在、可解析，且没有过旧或明显来自未来。"""
    observed_at = normalize_weather_observed_at(_weather_field(weather_data, 'observed_at'))
    if observed_at is None:
        return False
    observed_dt = datetime.fromisoformat(observed_at)
    current_time = ensure_utc_aware(now) if now is not None else utcnow()
    if max_age_minutes is None:
        max_age_minutes = _weather_freshness_minutes(
            'WEATHER_OBSERVATION_MAX_AGE_MINUTES',
            120,
        )
    if future_tolerance_minutes is None:
        future_tolerance_minutes = _weather_freshness_minutes(
            'WEATHER_OBSERVATION_FUTURE_TOLERANCE_MINUTES',
            15,
        )
    age = current_time - observed_dt
    return (
        age <= timedelta(minutes=float(max_age_minutes))
        and age >= -timedelta(minutes=float(future_tolerance_minutes))
    )


def is_air_quality_observation_fresh(
    weather_data,
    now=None,
    max_age_minutes=None,
    future_tolerance_minutes=None,
):
    """独立校验空气质量观测时刻，避免借用天气实况时间。"""
    if max_age_minutes is None:
        max_age_minutes = _weather_freshness_minutes(
            'AIR_QUALITY_OBSERVATION_MAX_AGE_MINUTES',
            120,
        )
    if future_tolerance_minutes is None:
        future_tolerance_minutes = _weather_freshness_minutes(
            'WEATHER_OBSERVATION_FUTURE_TOLERANCE_MINUTES',
            15,
        )
    return is_weather_observation_fresh(
        {'observed_at': _weather_field(weather_data, 'air_observed_at')},
        now=now,
        max_age_minutes=max_age_minutes,
        future_tolerance_minutes=future_tolerance_minutes,
    )


def is_demo_mode():
    """Check if demo mode is enabled via config, session, or query param."""
    if not has_app_context():
        return False
    if current_app.config.get('DEMO_MODE'):
        return True
    if not has_request_context():
        return False
    demo_arg = request.args.get('demo')
    if demo_arg is not None:
        enabled = parse_bool(demo_arg, default=False)
        # 仅允许管理员通过 URL 参数切换 demo 模式
        if hasattr(current_user, 'role') and current_user.is_authenticated and current_user.role == 'admin':
            if enabled:
                session['demo_mode'] = True
            else:
                session.pop('demo_mode', None)
            return enabled
        # 非管理员忽略 demo 参数
    return bool(session.get('demo_mode'))


def get_demo_weather_data():
    """旧演示开关仅保留状态，防止产生看似真实的气温。"""
    return dict(get_fallback_weather_data(), is_demo=True, data_source='Demo')


def weather_source_label(weather_data):
    """返回显式天气来源标签，缺少 provenance 时保持未知。"""
    if weather_data is None:
        return ''
    source = str(
        _weather_field(weather_data, 'data_source')
        or _weather_field(weather_data, 'source')
        or ''
    ).strip()
    if source:
        return source
    if _weather_field(weather_data, 'is_demo'):
        return 'Demo'
    if _weather_field(weather_data, 'is_mock'):
        return 'Mock'
    return ''


def _finite_weather_value(weather_data, field):
    value = _weather_field(weather_data, field)
    low, high = _WEATHER_VALUE_RANGES[field]
    if field == 'wind_speed' and _weather_field(weather_data, 'wind_speed_unit') == 'km/h':
        # 单位一致再做物理范围筛查。实际体感统一用 wind_speed_ms 解析并检查双字段。
        high *= 3.6
    return measurement(value, low, high)


def is_live_observational_weather(weather_data):
    """判断数据能否作为真实实况展示，允许 QWeather 与 Open-Meteo。"""
    if weather_data is None:
        return False
    if isinstance(weather_data, dict):
        if parse_stamp(weather_data.get('observed_at')) is None:
            return False
        flags = weather_data
    else:
        # 旧对象与字典同样核验来源，但保留数据库时刻的独立解析规则。
        flags = {k: getattr(weather_data, k) for k in (*SOURCE_FIELDS, 'temperature_unit', 'is_forecast')
                 if hasattr(weather_data, k)}
    if not trusted(flags) or flags.get('is_forecast'):
        return False
    if not is_weather_observation_fresh(weather_data, future_tolerance_minutes=0):
        return False
    if _finite_weather_value(weather_data, 'temperature') is None:
        return False
    for field in ('temperature_max', 'temperature_min', 'humidity', 'pressure', 'wind_speed'):
        if _weather_field(weather_data, field) is not None and _finite_weather_value(weather_data, field) is None:
            return False
    tmax = _finite_weather_value(weather_data, 'temperature_max')
    tmin = _finite_weather_value(weather_data, 'temperature_min')
    if tmax is not None and tmin is not None and tmax < tmin:
        return False
    return True


def is_heat_action_weather_ready(weather_data):
    """只有同日实况和日极值都通过各自时效检查，才可合成温湿热行动分。"""
    return is_live_observational_weather(weather_data) and heat_ready(weather_data)


def is_air_quality_available(weather_data):
    """与气温分开检查空气观测时间。禁用未标标准、超时或推算的空气值。"""
    return (
        is_live_observational_weather(weather_data)
        and weather_source_label(weather_data) == 'QWeather'
        and _weather_field(weather_data, 'air_quality_available') is True
        and _weather_field(weather_data, 'aqi_standard') == 'cn-mee'
        and _weather_field(weather_data, 'pm25_unit', 'μg/m³') == 'μg/m³'
        and recent(_weather_field(weather_data, 'air_observed_at'), utcnow())
        and is_air_quality_observation_fresh(weather_data, future_tolerance_minutes=0)
        and _weather_field(weather_data, 'aqi_estimated', False) is False
        and _weather_field(weather_data, 'air_quality_estimated', False) is False
        and _finite_weather_value(weather_data, 'aqi') is not None
        and _finite_weather_value(weather_data, 'pm25') is not None
    )


def is_qweather_online_weather(weather_data):
    """校验新鲜和风实况的来源与基础观测；生产风险仍需更严格门禁。"""
    return (
        is_live_observational_weather(weather_data)
        and weather_source_label(weather_data) == 'QWeather'
    )


def is_qweather_production_ready(weather_data):
    """判断和风实况是否完整到可进入持久化与健康风险链。"""
    if not (
        is_qweather_online_weather(weather_data)
        and is_heat_action_weather_ready(weather_data)
    ):
        return False
    if _finite_weather_value(weather_data, 'pressure') is None or wind_speed_ms(weather_data) is None:
        return False
    condition = str(_weather_field(weather_data, 'weather_condition') or '').strip()
    return condition.lower() not in {'', '未知', 'unknown', 'none', 'n/a', '--'}


def get_demo_forecast_data(days=7):
    """演示请求不产生看似真实的日期序列。"""
    return []


def get_location_options():
    """获取可选地点列表"""
    options = set()
    canonical_location = current_app.config.get('QWEATHER_CANONICAL_LOCATION')
    if canonical_location:
        # 网站只服务都昌县：保留县内社区名称，移除北京、上海等旧测试城市。
        options.update(current_app.config.get('COMMUNITY_COORDS_GCJ', {}).keys())
    else:
        options.update(current_app.config.get('CITY_LOCATION_MAP', {}).keys())
    try:
        communities = Community.query.with_entities(Community.name).all()
        options.update([c[0] for c in communities if c and c[0]])
    except Exception as exc:
        logger.warning("Failed to load community locations: %s", exc)
    options = {opt.strip() for opt in options if opt and isinstance(opt, str)}
    default_city = current_app.config.get('DEFAULT_CITY', DEFAULT_CITY_LABEL) or DEFAULT_CITY_LABEL
    options.update({default_city, DEFAULT_CITY_LABEL})
    ordered = []
    preferred = (default_city, DEFAULT_CITY_LABEL)
    if not canonical_location:
        preferred += ('北京', '上海', '广州', '深圳')
    for item in preferred:
        if item in options and item not in ordered:
            ordered.append(item)
            options.discard(item)
    ordered.extend(sorted(options))
    return ordered


def get_user_location_value():
    """获取用户当前定位（不写入）"""
    default_city = current_app.config.get('DEFAULT_CITY', DEFAULT_CITY_LABEL) or DEFAULT_CITY_LABEL
    if current_user.is_authenticated:
        if is_guest_user(current_user):
            from core.guest import build_guest_profile
            profile = build_guest_profile()
            return profile.get('community') or default_city
        return current_user.community or default_city
    return default_city


def normalize_location_name(location):
    """校验地点名称，无法识别时回退默认城市"""
    default_city = current_app.config.get('DEFAULT_CITY', DEFAULT_CITY_LABEL) or DEFAULT_CITY_LABEL
    if not location or not isinstance(location, str):
        return default_city
    location = location.strip()
    if not location:
        return default_city
    # Allow passing raw QWeather location id (digits) or lon,lat.
    if location.isdigit():
        return location
    if ',' in location:
        parts = [p.strip() for p in location.split(',')]
        if len(parts) == 2:
            try:
                lon = float(parts[0])
                lat = float(parts[1])
                if -180 <= lon <= 180 and -90 <= lat <= 90:
                    return f'{lon},{lat}'
            except (TypeError, ValueError):
                pass
    city_map = current_app.config.get('CITY_LOCATION_MAP', {})
    if location in city_map:
        return location
    try:
        if Community.query.filter_by(name=location).first():
            return location
    except Exception as exc:
        logger.warning("Failed to validate community location: %s", exc)
    return default_city


def ensure_user_location_valid():
    """确保用户定位有效，必要时修正到默认城市

    注意：
    - 对于数据库用户，仅修改 current_user.community 属性
    - 仅在 GET 请求且 session 没有其它脏对象时提交，避免误提交其它修改
    - 其他情况下仅 flush，不自动提交
    """
    location = get_user_location_value()
    normalized = normalize_location_name(location)
    if normalized != location and current_user.is_authenticated:
        if is_guest_user(current_user):
            from core.guest import build_guest_profile
            profile = build_guest_profile()
            profile['community'] = normalized
            session['guest_profile'] = profile
        else:
            # P10：只纠偏定位字段 community；ACL 使用 authorized_community，不再因纠偏漂移
            try:
                current_user.community = normalized
                should_commit = False
                if has_request_context() and request.method == 'GET':
                    other_dirty = any(obj is not current_user for obj in db.session.dirty)
                    if not other_dirty and not db.session.new and not db.session.deleted:
                        should_commit = True
                db.session.flush()
                if should_commit:
                    db.session.commit()
            except Exception as exc:
                logger.warning("更新用户定位失败: %s", exc)
                db.session.rollback()
                # 不抛出异常，允许继续使用 normalized 值
    return normalized


def resolve_weather_city_label(location):
    """显示天气来源城市"""
    if current_app.config.get('QWEATHER_CANONICAL_LOCATION'):
        return DEFAULT_CITY_LABEL
    default_city = current_app.config.get('DEFAULT_CITY', DEFAULT_CITY_LABEL) or DEFAULT_CITY_LABEL
    default_location = current_app.config.get('DEFAULT_LOCATION', '116.20,29.27')
    city_map = current_app.config.get('CITY_LOCATION_MAP', {})
    if not location:
        return DEFAULT_CITY_LABEL if default_city in ('都昌', '都昌县') else default_city
    if location in ('都昌', '都昌县'):
        return DEFAULT_CITY_LABEL
    mapped = city_map.get(location)
    if mapped and mapped == default_location:
        return DEFAULT_CITY_LABEL
    if location not in city_map:
        return DEFAULT_CITY_LABEL if default_city in ('都昌', '都昌县') else default_city
    return location


def canonical_weather_location(location=None):
    """返回天气数据身份；启用 canonical 时始终是都昌县。"""
    if has_app_context() and current_app.config.get('QWEATHER_CANONICAL_LOCATION'):
        return DEFAULT_CITY_LABEL
    return normalize_location_name(location)


def _canonicalize_weather_payload(weather_data):
    """复制天气 payload，并把天气地点身份收敛到 canonical。"""
    if not isinstance(weather_data, dict):
        return weather_data
    if not trusted(weather_data):
        return get_fallback_weather_data()
    result = dict(weather_data)
    if has_app_context() and current_app.config.get('QWEATHER_CANONICAL_LOCATION'):
        if not point_identity(result, current_app.config['QWEATHER_CANONICAL_LOCATION']):
            return get_fallback_weather_data()
        result.pop('audience_location', None)
        result['location'] = DEFAULT_CITY_LABEL
        result['weather_location'] = DEFAULT_CITY_LABEL
    return result


def _weather_payload_for_caller(weather_data, audience_location):
    """天气身份与受众备注分离，受众备注不写入共享 canonical 缓存。"""
    result = _canonicalize_weather_payload(weather_data)
    if not isinstance(result, dict):
        return result
    if not is_air_quality_available(result):
        result.update(aqi=None, pm25=None, air_quality_available=False, air_observed_at=None)
        result.pop('air_quality', None)
    now = utcnow()
    scope = result.get('temperature_range_source')
    rows = []
    if result.get('hourly_series'):
        rows = normalize_hourly_series(result['hourly_series'], at=now)
        if any(row['data_source'] != weather_source_label(result) for row in rows):
            rows = []
        result['hourly_series'] = rows
    # 只保留有原始时间戳可复核的小时序列。小时序列独立于旧日期的范围摘要。
    if 'hourly_temps' in result or 'hourly_series' in result:
        result['hourly_temps'] = [r['temperature'] for r in rows] if len(rows) == 24 else None
        if not rows:
            result['hourly_mode'] = 'unavailable_24h'
    if scope == 'hourly':
        samples = [[r['time'], r['temperature']] for r in rows if r['time'][:10] == today_local().isoformat()]
        valid = (len(samples) >= 4 and result.get('temperature_estimated') is True
                 and result.get('temperature_range_date') == today_local().isoformat()
                 and parse_stamp(result.get('temperature_range_updated_at')) == parse_stamp(rows[0]['update_time'])
                 and result.get('temperature_range_time_kind') == rows[0]['update_time_kind']
                 and result.get('temperature_range_hours') == samples
                 and measurement(result.get('temperature_min')) == min(v for _, v in samples)
                 and measurement(result.get('temperature_max')) == max(v for _, v in samples))
    else:
        result.pop('temperature_range_hours', None)
        valid = scope == 'daily' and daily_extremes(result, now)[0] is not None
    if not valid:
        result.update(temperature_max=None, temperature_min=None, temperature_range_source='unavailable',
                      temperature_estimated=True, temperature_range_confidence='none',
                      temperature_range_date=None, temperature_range_updated_at=None)
        for key in ('temperature_range_hours', 'temperature_range_time_kind', 'tmax', 'tmin'):
            result.pop(key, None)
    if has_app_context() and current_app.config.get('QWEATHER_CANONICAL_LOCATION'):
        audience = str(audience_location or '').strip()
        if audience and audience != DEFAULT_CITY_LABEL:
            result['audience_location'] = audience
    return result


def _expected_point():
    return point_hash(current_app.config.get('QWEATHER_CANONICAL_LOCATION')
                      or current_app.config.get('DEFAULT_LOCATION')) if has_app_context() else None


def _cached_weather_payload_usable(weather_data):
    """切换公共参考点后即使旧缓存尚未过期也应重取。"""
    point = ((current_app.config.get('QWEATHER_CANONICAL_LOCATION') or current_app.config.get('DEFAULT_LOCATION'))
             if has_app_context() else None)
    return (
        isinstance(weather_data, dict) and is_live_observational_weather(weather_data)
        and bool(point) and weather_data.get('weather_point_hash') == point_hash(point)
        and point_identity(weather_data, point)
        and ('expires_at' not in weather_data or (
            parse_stamp(weather_data['expires_at']) and utcnow() < parse_stamp(weather_data['expires_at'])))
        and ('fetched_at' not in weather_data or (
            parse_stamp(weather_data['fetched_at']) and parse_stamp(weather_data['fetched_at']) <= utcnow()))
    )


def _is_mock_or_demo_weather(weather_data):
    """判断天气载荷是否属于 mock/demo 或兜底假数据。"""
    return (not weather_data or not valid_source_flags(weather_data)
            or weather_source_label(weather_data) in ('Mock', 'Demo'))


def _weather_cache_location(location):
    """把所有县内页面请求归并到唯一的都昌县天气缓存。"""
    return canonical_weather_location(location)


def get_weather_with_cache(location, ttl_minutes=None):
    """获取带缓存的天气数据（严禁将 is_mock/demo 数据写入缓存）。"""
    if is_demo_mode():
        return get_demo_weather_data(), False
    audience_location = location
    location = _weather_cache_location(location)
    if ttl_minutes is None:
        ttl_minutes = current_app.config.get('WEATHER_CACHE_TTL_MINUTES', WEATHER_CACHE_TTL_MINUTES)
    ttl_seconds = max(int(ttl_minutes * 60), 60)
    redis_client = _get_redis_client()
    redis_key = _redis_cache_key('weather:current:v2', location, _expected_point())
    redis_payload = _redis_get_json(redis_client, redis_key, {})
    if _cached_weather_payload_usable(redis_payload):
        return _weather_payload_for_caller(redis_payload, audience_location), True
    now = utcnow()
    cache = None
    try:
        cache = WeatherCache.query.filter_by(location=location).order_by(
            WeatherCache.fetched_at.desc(),
            WeatherCache.id.desc()
        ).first()
        if cache and cache.is_mock is False and cache.fetched_at:
            # 确保从数据库读取的 datetime 是 UTC aware 的
            if timedelta(0) <= now - ensure_utc_aware(cache.fetched_at) <= timedelta(minutes=ttl_minutes):
                cached_payload = safe_json_loads(cache.payload, {})
                if _cached_weather_payload_usable(cached_payload):
                    return _weather_payload_for_caller(cached_payload, audience_location), True
    except Exception as exc:
        logger.warning("天气缓存不可用，已跳过缓存: %s", exc)
        db.session.rollback()
    weather_service = get_weather_fetcher()
    try:
        if weather_service is None:
            raise RuntimeError("Weather fetcher not configured")
        weather_data = weather_service.get_current_weather(location)
    except Exception as exc:
        logger.warning("获取天气失败，实况不可用 (%s)", type(exc).__name__)
        weather_data = None
    if not weather_data:
        weather_data = get_fallback_weather_data()
    if not _cached_weather_payload_usable(weather_data):
        return get_fallback_weather_data(), False
    # 单项失效时只缓存其余已核验部分，避免保留异常小时或旧的温度摘要。
    weather_data = _weather_payload_for_caller(weather_data, None)
    try:
        _redis_set_json(redis_client, redis_key, ttl_seconds, weather_data)
        if cache:
            cache.payload = json.dumps(weather_data, ensure_ascii=False)
            cache.fetched_at = now
            cache.is_mock = False
        else:
            cache = WeatherCache(
                location=location,
                fetched_at=now,
                payload=json.dumps(weather_data, ensure_ascii=False),
                is_mock=False
            )
            db.session.add(cache)
        db.session.commit()
    except Exception as exc:
        logger.warning("天气缓存写入失败，已忽略: %s", exc)
        db.session.rollback()
    return _weather_payload_for_caller(weather_data, audience_location), False


def get_fallback_weather_data():
    """保留旧客户端的字段与不可用标记，不向任何页面填入虚构气温。"""
    return {
        'temperature': None, 'temperature_max': None, 'temperature_min': None,
        'humidity': None, 'wind_speed': None, 'pressure': None, 'weather_condition': None,
        'pm25': None, 'aqi': None, 'air_quality_available': False, 'air_observed_at': None,
        'location': DEFAULT_CITY_LABEL, 'is_mock': True, 'data_tier': 'unavailable',
        'data_source': 'Unavailable', 'hourly_series': [], 'hourly_mode': 'unavailable_24h',
    }


def get_forecast_with_cache(location, days=7, ttl_minutes=None):
    """旧入口也使用同样的来源核验和缓存，不再读取没有出处的旧集合。"""
    rows, cached, _ = get_qweather_forecast_with_cache(location, days, ttl_minutes)
    if not rows:
        rows, cached, _ = get_openmeteo_forecast_with_cache(location, days, ttl_minutes)
    return rows, cached


def _matches_forecast_batch(rows, meta, source):
    point = current_app.config.get('QWEATHER_CANONICAL_LOCATION') or current_app.config.get('DEFAULT_LOCATION')
    return forecast_provenance(rows, meta, source, point, utcnow())


def _qweather_forecast_date(value):
    try:
        return datetime.strptime(str(value), '%Y-%m-%d').date()
    except Exception:
        return None


def _valid_qweather_only_forecast(forecast_data, days=None, expected_start_date=None):
    """校验缓存是否确实来自和风天气，避免复用 mock 或融合缓存。"""
    if not isinstance(forecast_data, list) or not forecast_data:
        return False
    if days is not None and len(forecast_data) < int(days):
        return False
    if expected_start_date is not None:
        expected_start_date = _qweather_forecast_date(expected_start_date)
    previous_date = None
    for index, item in enumerate(forecast_data[:days or len(forecast_data)]):
        if not valid_source_flags(item, 'QWeather') or item.get('data_source') != 'QWeather':
            return False
        tmax = _finite_weather_value(item, 'temperature_max')
        tmin = _finite_weather_value(item, 'temperature_min')
        humidity = _finite_weather_value(item, 'humidity')
        tmean = measurement(item.get('temperature_mean'))
        # 可选项缺失时不推算。错误的已给值不得从缓存复用。
        if (tmax is None or tmin is None or tmean is None or not tmin <= tmean <= tmax
                or (item.get('humidity') is not None and humidity is None)
                or (item.get('wind_speed') is not None and wind_speed_ms(item) is None)):
            return False
        item_date = _qweather_forecast_date(item.get('date') or item.get('forecast_date'))
        if item_date is None:
            return False
        if expected_start_date is not None:
            if item_date != expected_start_date + timedelta(days=index):
                return False
        elif previous_date is not None and item_date != previous_date + timedelta(days=1):
            return False
        previous_date = item_date
    return True


def _parse_qweather_only_cache_payload(payload, days, expected_start_date=None):
    if not valid_source_flags(payload, 'QWeather'):
        return None, None
    forecast_data = payload.get('daily') or payload.get('forecast')
    meta = payload.get('meta')
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        return None, None
    if not _valid_qweather_only_forecast(
        forecast_data,
        days=days,
        expected_start_date=expected_start_date,
    ) or not _matches_forecast_batch(forecast_data, meta, 'QWeather'):
        return None, None
    return forecast_data[:days], meta


def _qweather_forecast_negative_ttl_seconds():
    value = 180
    if has_app_context():
        value = current_app.config.get('QWEATHER_FORECAST_NEGATIVE_CACHE_SECONDS', 180)
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = 180
    return max(120, min(value, 300))


def _qweather_forecast_failure_meta(meta, default_error='qweather_unavailable'):
    """负缓存只保存结构化失败信息，失败态不宣称有效数据来源。"""
    result = dict(meta) if isinstance(meta, dict) else {}
    result['source'] = None
    result['error'] = str(result.get('error') or default_error)
    result['negative_cache'] = True
    return result


def _get_qweather_forecast_negative_cache(redis_client, redis_key, memory_key):
    now_mono = time.monotonic()
    with _QWEATHER_FORECAST_NEGATIVE_CACHE_LOCK:
        cached = _QWEATHER_FORECAST_NEGATIVE_CACHE.get(memory_key)
        if cached and cached[0] > now_mono:
            return dict(cached[1])
        if cached:
            _QWEATHER_FORECAST_NEGATIVE_CACHE.pop(memory_key, None)

    redis_payload = _redis_get_json(redis_client, redis_key, {})
    if not isinstance(redis_payload, dict):
        return None
    meta = redis_payload.get('meta')
    if not isinstance(meta, dict):
        return None
    return _qweather_forecast_failure_meta(meta)


def _set_qweather_forecast_negative_cache(redis_client, redis_key, memory_key, meta):
    ttl_seconds = _qweather_forecast_negative_ttl_seconds()
    failure_meta = _qweather_forecast_failure_meta(meta)
    failure_meta['retry_after_seconds'] = ttl_seconds
    with _QWEATHER_FORECAST_NEGATIVE_CACHE_LOCK:
        _QWEATHER_FORECAST_NEGATIVE_CACHE[memory_key] = (
            time.monotonic() + ttl_seconds,
            failure_meta,
        )
    _redis_set_json(redis_client, redis_key, ttl_seconds, {'meta': failure_meta})
    return failure_meta


def get_qweather_forecast_with_cache(location, days=7, ttl_minutes=None):
    """获取和风-only天气预报，失败时返回空数据而不是模拟预报。"""
    try:
        days = max(1, min(int(days or 7), 7))
    except Exception:
        days = 7
    if is_demo_mode():
        return [], False, {'source': None, 'error': 'demo_mode'}

    location = _weather_cache_location(location)
    if ttl_minutes is None:
        ttl_minutes = current_app.config.get('FORECAST_CACHE_TTL_MINUTES', 20)
    ttl_seconds = max(int(ttl_minutes * 60), 60)
    cache_location = f'qweather-only:{location}'
    expected_start_date = today_local()
    redis_client = _get_redis_client()
    redis_key = _redis_cache_key('weather:qweather_forecast', location, days)
    negative_redis_key = _redis_cache_key('weather:qweather_forecast:negative', location, days, _expected_point())
    app_identity = id(current_app._get_current_object()) if has_app_context() else 0
    negative_memory_key = f'{app_identity}:{location}:{days}:{_expected_point()}'
    redis_payload = _redis_get_json(redis_client, redis_key, {})
    forecast_data, meta = _parse_qweather_only_cache_payload(
        redis_payload,
        days,
        expected_start_date=expected_start_date,
    )
    if forecast_data is not None:
        return forecast_data, True, meta

    now = utcnow()
    cache = None
    try:
        cache = ForecastCache.query.filter_by(location=cache_location, days=days).order_by(
            ForecastCache.fetched_at.desc(),
            ForecastCache.id.desc()
        ).first()
        if cache and cache.is_mock is False and cache.fetched_at:
            if timedelta(0) <= now - ensure_utc_aware(cache.fetched_at) <= timedelta(minutes=ttl_minutes):
                forecast_data, meta = _parse_qweather_only_cache_payload(
                    safe_json_loads(cache.payload, {}),
                    days,
                    expected_start_date=expected_start_date,
                )
                if forecast_data is not None:
                    return forecast_data, True, meta
    except Exception as exc:
        logger.warning("和风-only预报缓存不可用，已跳过缓存: %s", exc)
        db.session.rollback()

    negative_meta = _get_qweather_forecast_negative_cache(
        redis_client,
        negative_redis_key,
        negative_memory_key,
    )
    if negative_meta is not None:
        return [], True, negative_meta

    weather_service = get_weather_fetcher()
    meta = {'source': None}
    forecast_data = []
    try:
        if weather_service is None or not hasattr(weather_service, 'get_qweather_daily_forecast'):
            raise RuntimeError("QWeather forecast fetcher not configured")
        result = weather_service.get_qweather_daily_forecast(location, days=days)
        if isinstance(result, dict):
            forecast_data = result.get('daily') or []
            raw_meta = result.get('meta')
            if not isinstance(raw_meta, dict):
                failure_meta = _set_qweather_forecast_negative_cache(
                    redis_client,
                    negative_redis_key,
                    negative_memory_key,
                    {'error': 'invalid_meta'},
                )
                return [], False, failure_meta
            meta = dict(raw_meta)
            if not valid_source_flags(result, 'QWeather') or result.get('success') is not True:
                failure_meta = _set_qweather_forecast_negative_cache(
                    redis_client,
                    negative_redis_key,
                    negative_memory_key,
                    meta,
                )
                return [], False, failure_meta
        else:
            forecast_data = result or []
    except Exception as exc:
        logger.warning("获取和风-only预报失败: %s", exc)
        failure_meta = _set_qweather_forecast_negative_cache(
            redis_client,
            negative_redis_key,
            negative_memory_key,
            {'error': 'fetch_failed'},
        )
        return [], False, failure_meta

    if not _valid_qweather_only_forecast(
        forecast_data,
        days=days,
        expected_start_date=expected_start_date,
    ) or not _matches_forecast_batch(forecast_data, meta, 'QWeather'):
        meta.setdefault('error', 'qweather_data_incomplete')
        failure_meta = _set_qweather_forecast_negative_cache(
            redis_client,
            negative_redis_key,
            negative_memory_key,
            meta,
        )
        return [], False, failure_meta

    meta = dict(meta)
    meta['source'] = 'QWeather'
    meta.pop('negative_cache', None)
    meta.pop('retry_after_seconds', None)

    now = utcnow()
    meta.update(fetched_at=now.isoformat(), expires_at=(now + timedelta(seconds=ttl_seconds)).isoformat())
    cache_payload = {
        'daily': forecast_data[:days],
        'meta': meta,
    }
    try:
        _redis_set_json(redis_client, redis_key, ttl_seconds, cache_payload)
        if cache:
            cache.payload = json.dumps(cache_payload, ensure_ascii=False)
            cache.fetched_at = now
            cache.is_mock = False
        else:
            cache = ForecastCache(
                location=cache_location,
                days=days,
                fetched_at=now,
                payload=json.dumps(cache_payload, ensure_ascii=False),
                is_mock=False
            )
            db.session.add(cache)
        db.session.commit()
    except Exception as exc:
        logger.warning("和风-only预报缓存写入失败，已忽略: %s", exc)
        db.session.rollback()
    return forecast_data[:days], False, meta


def _valid_openmeteo_only_forecast(forecast_data, days=None, expected_start_date=None):
    """校验 Open-Meteo weather-only 日预报，禁止默认值与混合来源进入缓存。"""
    if not isinstance(forecast_data, list) or not forecast_data:
        return False
    if days is not None and len(forecast_data) < int(days):
        return False
    if expected_start_date is not None:
        expected_start_date = _qweather_forecast_date(expected_start_date)
    previous_date = None
    for index, item in enumerate(forecast_data[:days or len(forecast_data)]):
        if not valid_source_flags(item, 'Open-Meteo') or weather_source_label(item) != 'Open-Meteo':
            return False
        tmax = _finite_weather_value(item, 'temperature_max')
        tmin = _finite_weather_value(item, 'temperature_min')
        precipitation = measurement(item.get('precip_probability'), 0, 100)
        if (tmax is None or tmin is None or tmax < tmin
                or (item.get('precip_probability') is not None and precipitation is None)):
            return False
        item_date = _qweather_forecast_date(item.get('date') or item.get('forecast_date'))
        if item_date is None:
            return False
        if expected_start_date is not None:
            if item_date != expected_start_date + timedelta(days=index):
                return False
        elif previous_date is not None and item_date != previous_date + timedelta(days=1):
            return False
        previous_date = item_date
    return True


def _parse_openmeteo_only_cache_payload(payload, days, expected_start_date=None):
    if not valid_source_flags(payload, 'Open-Meteo'):
        return None, None
    forecast_data = payload.get('daily') or payload.get('forecast')
    meta = payload.get('meta')
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        return None, None
    if not _valid_openmeteo_only_forecast(
        forecast_data,
        days=days,
        expected_start_date=expected_start_date,
    ) or not _matches_forecast_batch(forecast_data, meta, 'Open-Meteo'):
        return None, None
    return forecast_data[:days], meta


def get_openmeteo_forecast_with_cache(location, days=7, ttl_minutes=None):
    """获取都昌县 Open-Meteo-only 预报，供 QWeather 失败时仅展示天气。"""
    try:
        days = max(1, min(int(days or 7), 7))
    except Exception:
        days = 7
    if is_demo_mode():
        return [], False, {'source': None, 'error': 'demo_mode'}

    # 这里只保存县级批次。显式的乡镇查询由独立的按点缓存处理。
    location = DEFAULT_CITY_LABEL
    if ttl_minutes is None:
        ttl_minutes = current_app.config.get('FORECAST_CACHE_TTL_MINUTES', 20)
    ttl_seconds = max(int(ttl_minutes * 60), 60)
    cache_location = f'openmeteo-only:{location}'
    expected_start_date = today_local()
    redis_client = _get_redis_client()
    redis_key = _redis_cache_key('weather:openmeteo_forecast', location, days)
    redis_payload = _redis_get_json(redis_client, redis_key, {})
    forecast_data, meta = _parse_openmeteo_only_cache_payload(
        redis_payload,
        days,
        expected_start_date=expected_start_date,
    )
    if forecast_data is not None:
        return forecast_data, True, meta

    now = utcnow()
    cache = None
    try:
        cache = ForecastCache.query.filter_by(location=cache_location, days=days).order_by(
            ForecastCache.fetched_at.desc(),
            ForecastCache.id.desc()
        ).first()
        if cache and cache.is_mock is False and cache.fetched_at:
            if timedelta(0) <= now - ensure_utc_aware(cache.fetched_at) <= timedelta(minutes=ttl_minutes):
                forecast_data, meta = _parse_openmeteo_only_cache_payload(
                    safe_json_loads(cache.payload, {}),
                    days,
                    expected_start_date=expected_start_date,
                )
                if forecast_data is not None:
                    return forecast_data, True, meta
    except Exception as exc:
        logger.warning("Open-Meteo-only预报缓存不可用，已跳过缓存: %s", exc)
        db.session.rollback()

    weather_service = get_weather_fetcher()
    meta = {'source': None}
    forecast_data = []
    try:
        if weather_service is None or not hasattr(weather_service, 'get_openmeteo_daily_forecast'):
            raise RuntimeError("Open-Meteo forecast fetcher not configured")
        result = weather_service.get_openmeteo_daily_forecast(location, days=days)
        if isinstance(result, dict):
            forecast_data = result.get('daily') or []
            raw_meta = result.get('meta')
            if not isinstance(raw_meta, dict):
                return [], False, {'source': None, 'error': 'invalid_meta'}
            meta = dict(raw_meta)
            if not valid_source_flags(result, 'Open-Meteo') or result.get('success') is not True:
                meta['source'] = None
                return [], False, meta
        else:
            forecast_data = result or []
    except Exception as exc:
        logger.warning("获取Open-Meteo-only预报失败: %s", exc)
        return [], False, {'source': None, 'error': 'fetch_failed'}

    if not _valid_openmeteo_only_forecast(
        forecast_data,
        days=days,
        expected_start_date=expected_start_date,
    ) or not _matches_forecast_batch(forecast_data, meta, 'Open-Meteo'):
        meta.setdefault('error', 'openmeteo_data_incomplete')
        meta['source'] = None
        return [], False, meta

    meta = dict(meta)
    meta['source'] = 'Open-Meteo'

    now = utcnow()
    meta.update(fetched_at=now.isoformat(), expires_at=(now + timedelta(seconds=ttl_seconds)).isoformat())
    cache_payload = {
        'daily': forecast_data[:days],
        'meta': meta,
    }
    try:
        _redis_set_json(redis_client, redis_key, ttl_seconds, cache_payload)
        if cache:
            cache.payload = json.dumps(cache_payload, ensure_ascii=False)
            cache.fetched_at = now
            cache.is_mock = False
        else:
            cache = ForecastCache(
                location=cache_location,
                days=days,
                fetched_at=now,
                payload=json.dumps(cache_payload, ensure_ascii=False),
                is_mock=False
            )
            db.session.add(cache)
        db.session.commit()
    except Exception as exc:
        logger.warning("Open-Meteo-only预报缓存写入失败，已忽略: %s", exc)
        db.session.rollback()
    return forecast_data[:days], False, meta


def normalize_hourly_series(hourly_payload, *, min_points=4, max_hours=24, at=None):
    """按实际时刻对齐。需要判断当下可用性时传入 at，防止旧数据被当成下一小时。"""
    return normalize_hours(hourly_payload, min_points=min_points, max_hours=max_hours, at=at)


def is_hourly_forecast_usable(
    hourly_payload, *, min_points=4, max_hours=24, require_humidity=False, require_wind=False, at=None,
):
    series = normalize_hourly_series(
        hourly_payload, min_points=min_points, max_hours=max_hours, at=utcnow() if at is None else at,
    )
    return bool(series) and all(
        (not require_humidity or row['humidity'] is not None)
        and (not require_wind or row['wind_speed_ms'] is not None)
        for row in series
    )


def with_care_hours(weather_data):
    """仅在本人评估按需补取同一公共点的天气。小时数据缺测不影响已有实况。"""
    if not has_app_context() or not isinstance(weather_data, dict) or weather_data.get('hourly_series'):
        return weather_data
    point = current_app.config.get('QWEATHER_CANONICAL_LOCATION') or current_app.config.get('DEFAULT_LOCATION')
    if (not point or weather_data.get('weather_point_hash') != point_hash(point)
            or not is_qweather_online_weather(weather_data)):
        return weather_data
    fetcher = get_weather_fetcher()
    if not hasattr(fetcher, 'get_qweather_hourly_24h'):
        return weather_data
    try:
        snapshot = fetcher.get_qweather_hourly_24h(DEFAULT_CITY_LABEL)
        if (not valid_source_flags(snapshot, 'QWeather') or snapshot.get('source') != 'QWeather'
                or snapshot.get('weather_point_hash') != point_hash(point)):
            return weather_data
        rows = normalize_hourly_series(snapshot.get('hourly_series'), at=utcnow())
        if not rows or rows[0]['data_source'] != 'QWeather':
            return weather_data
        return dict(weather_data, hourly_series=rows, hourly_mode=snapshot['hourly_mode'])
    except Exception:
        logger.warning("逐时资料未能补齐，本次仅使用已核实的部分")
        return weather_data


def get_consecutive_hot_days(
    location,
    target_date=None,
    today_max=None,
    threshold=None,
    max_days=7,
    weather_data=None,
):
    """返回截至今日有证据的连续达线天数下界，无可核验当日记录时返回 None。

    今日使用同一天的实况或日预报。旧表缺少最高温的来源和起报时刻，
    因此只接受同一地点、同一自然日实际测到的高温，不把较低时点当成日最高。
    """
    from core.heat_inputs import LOCAL, daily_extremes, heat_ready, measurement, observed_temperature

    if is_demo_mode() or not isinstance(weather_data, dict):
        return None
    if type(max_days) is not int or not 1 <= max_days <= 366:
        return None
    now = utcnow()
    target = now.astimezone(LOCAL).date()
    if (target_date is not None and target_date != target) or not heat_ready(weather_data, target, now):
        return None
    if threshold is None:
        threshold = current_app.config.get('HEAT_HOT_DAY_THRESHOLD', 35) if has_app_context() else 35
    threshold = measurement(threshold, 0, 60)
    if threshold is None or threshold <= 0:
        return None
    _, high = daily_extremes(weather_data, now)
    if today_max is not None and measurement(today_max) != high:
        return None
    current = observed_temperature(weather_data, now)
    if current is None or high is None:
        return None

    # 受众社区可与天气点不同。只按已核验的天气点查历史，不用受众名称拼接记录。
    if not isinstance(location, str) or not location.strip():
        return None
    site = canonical_weather_location(location)
    origin = weather_data.get('weather_location') or weather_data.get('location')
    if origin in ('都昌', '都昌县'):
        origin = DEFAULT_CITY_LABEL
    if origin is not None and origin != site:
        return None
    if max(current, high) < threshold:
        return 0
    if max_days == 1 or not origin or weather_source_label(weather_data) != 'QWeather':
        return 1

    count = 1
    records = WeatherData.query.filter(
        WeatherData.location == site,
        WeatherData.date < target,
        WeatherData.date >= target - timedelta(days=max_days - 1),
        WeatherData.data_source == 'QWeather',
        WeatherData.quality_version >= 1,
    ).order_by(WeatherData.date.desc()).all()
    for record in records:
        expected = target - timedelta(days=count)
        if record.date != expected or record.observed_at is None:
            break
        try:
            observed_day = ensure_utc_aware(record.observed_at).astimezone(LOCAL).date()
        except (TypeError, ValueError, OverflowError):
            break
        temp = measurement(record.temperature)
        if observed_day != expected or temp is None or temp < threshold:
            break
        count += 1
    return count
