# -*- coding: utf-8 -*-
"""Weather-related helpers."""
from datetime import datetime, timedelta
import json
import logging
import math
import time

from flask import current_app, session, has_app_context, has_request_context, request
from flask_login import current_user
from sqlalchemy.exc import SQLAlchemyError

from core.constants import DEFAULT_CITY_LABEL, WEATHER_CACHE_TTL_MINUTES
from core.heat_inputs import (
    align_daily, daily_range, heat_ready, heat_window, measurement, observed_temperature,
    parse_stamp, record_heat_day, trusted,
)
from core.guest import is_guest_user
from core.extensions import db
from core.db_models import Community, ForecastCache, WeatherCache, WeatherData
from core.time_utils import today_local, utcnow, ensure_utc_aware
from utils.parsers import parse_bool, safe_json_loads

logger = logging.getLogger(__name__)
_weather_fetcher = None
_REDIS_CLIENT_KEY = 'redis_client'
_REDIS_UNAVAILABLE_KEY = 'redis_unavailable'
_REDIS_COOLDOWN_SECONDS = 60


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
    """固定的演示天气（热浪日）。"""
    return {
        'temperature': 37,
        'temperature_max': 39,
        'temperature_min': 29,
        'humidity': 70,
        'pressure': 1005,
        'weather_condition': '高温',
        'wind_speed': 1.5,
        'pm25': 55,
        'aqi': 90,
        'is_mock': True,
        'is_demo': True,
        'data_source': 'Demo'
    }


def weather_source_label(weather_data):
    """返回显式天气来源标签，缺少 provenance 时保持未知。"""
    if not isinstance(weather_data, dict):
        return ''
    source = str(weather_data.get('data_source') or weather_data.get('source') or '').strip()
    if source:
        return source
    if weather_data.get('is_demo'):
        return 'Demo'
    if weather_data.get('is_mock'):
        return 'Mock'
    return ''


def is_qweather_online_weather(weather_data):
    """判断当前天气是否可用于生产风险计算。"""
    if not isinstance(weather_data, dict):
        return False
    if weather_data.get('is_mock') or weather_data.get('is_demo'):
        return False
    if weather_data.get('temperature') is None:
        return False
    try:
        temperature = float(weather_data.get('temperature'))
    except (TypeError, ValueError):
        return False
    if not math.isfinite(temperature):
        return False
    source = str(weather_data.get('data_source') or weather_data.get('source') or '').strip()
    if source != 'QWeather':
        return False
    return True


def get_demo_forecast_data(days=7):
    """演示用天气预报数据。"""
    base = get_demo_weather_data()
    forecast = []
    for offset in range(days):
        entry = dict(base)
        entry['forecast_date'] = (today_local() + timedelta(days=offset)).isoformat()
        entry['temperature_max'] = base['temperature_max'] - (offset % 3)
        entry['temperature_min'] = base['temperature_min'] - (offset % 2)
        forecast.append(entry)
    return forecast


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
            # 游客定位仅在显式提交时写入临时存储。
            return normalized
        else:
            # 仅修改模型属性，仅在安全场景下显式提交，避免误提交其他修改
            try:
                current_user.community = normalized
                should_commit = False
                if has_request_context() and request.method == 'GET':
                    other_dirty = any(obj is not current_user for obj in db.session.dirty)
                    if not other_dirty and not db.session.new and not db.session.deleted:
                        should_commit = True
                # 标记为已修改（通常自动追踪，但显式刷新确保安全）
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


def _weather_cache_location(location):
    """把所有县内页面请求归并到唯一的都昌县天气缓存。"""
    normalized = normalize_location_name(location)
    if current_app.config.get('QWEATHER_CANONICAL_LOCATION'):
        return DEFAULT_CITY_LABEL
    return normalized


_HEAT_RECEIPTS = '_heat_days_v2'


def _strip_history(raw):
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if k not in {_HEAT_RECEIPTS, '_heat_days_v1'}}


def _current_cache(raw, at, location, site=None):
    """回读旧缓存时重验地点、时间和日界。收据只给内部计算使用。"""
    data = _strip_history(raw)
    if not data:
        return None
    if data.get('data_source') == 'QWeather' or data.get('source') == 'QWeather':
        if (not site or data.get('weather_point_hash') != site or data.get('location') != location
                or observed_temperature(data, at) is None):
            return None
        if data.get('temperature_range_source') == 'daily' and daily_range(data, at) is None:
            return None
        data = align_daily(data, raw.get(_HEAT_RECEIPTS), at)
    return data


def _weather_site(service, location):
    resolve = getattr(service, 'weather_point_hash', None)
    return resolve(location) if callable(resolve) else None


def _read_receipts(row):
    raw = safe_json_loads(row.payload, {}) if row and row.payload else {}
    return raw if isinstance(raw, dict) else {}


def merge_weather_cache(location, data, *, publish=False):
    """页面与定时任务共享同一份天气历史。调用方负责提交，单独存历史不延长实况有效期。"""
    if not isinstance(data, dict) or not data:
        return data
    location = _weather_cache_location(location)
    row = WeatherCache.query.filter_by(location=location).populate_existing().with_for_update().first()
    raw = _read_receipts(row)
    fresh = _strip_history(data)
    now = utcnow()
    history = record_heat_day(fresh, raw.get(_HEAT_RECEIPTS), now)
    if (trusted(fresh) and fresh.get('weather_point_hash')
            and raw.get('weather_point_hash') == fresh['weather_point_hash']
            and observed_temperature(raw, now) is not None
            and (observed_temperature(fresh, now) is None
                 or parse_stamp(raw['observed_at']) > parse_stamp(fresh['observed_at']))):
        # 并发抓取可能后到旧实况。日预报和历史达线证据仍按自己的时间单独更新。
        fresh = _strip_history(raw)
        publish = False
    fresh = align_daily(fresh, history, now)
    if not publish and not history:
        return fresh
    if not row:
        row = WeatherCache(location=location, fetched_at=now)
        db.session.add(row)
    if publish:
        raw = dict(fresh)
        row.fetched_at = now
        row.is_mock = bool(fresh.get('is_mock'))
    if history:
        # 只读外层的消费者也要同步撤下冲突预报，不延长实况的取回时刻。
        raw = align_daily(raw, history, now)
        raw[_HEAT_RECEIPTS] = history
    row.payload = json.dumps(raw, ensure_ascii=False)
    return fresh


def verified_heat_window(location, weather, day=None):
    """用同地点已核实快照计算范围。不从缺少来源的天气日表反推历史。"""
    at = utcnow()
    if not heat_ready(weather, day, at):
        raise ValueError('当天热环境资料不完整')
    high = max(measurement(weather.get('temperature')), measurement(weather.get('temperature_max')))
    location = _weather_cache_location(location)
    site = weather.get('weather_point_hash')
    previous = []
    if site:
        try:
            with db.session.begin_nested():
                row = WeatherCache.query.filter_by(location=location).first()
                previous = _read_receipts(row).get(_HEAT_RECEIPTS)
        except SQLAlchemyError:
            logger.warning('天气历史暂不可用，保留连续天数的不确定范围')
    return heat_window(high, previous, site, at)


def get_weather_with_cache(location, ttl_minutes=None):
    """只从与定时同步共用的数据库行回读实况，避免另一层旧缓存绕过新预报或冲突标记。"""
    if is_demo_mode():
        return get_demo_weather_data(), False
    location = _weather_cache_location(location)
    if ttl_minutes is None:
        ttl_minutes = current_app.config.get('WEATHER_CACHE_TTL_MINUTES', WEATHER_CACHE_TTL_MINUTES)
    weather_service = get_weather_fetcher()
    site = _weather_site(weather_service, location)
    now = utcnow()
    try:
        cache = WeatherCache.query.filter_by(location=location).first()
        if cache and cache.fetched_at:
            if timedelta(0) <= now - ensure_utc_aware(cache.fetched_at) <= timedelta(minutes=ttl_minutes):
                cached = _current_cache(_read_receipts(cache), now, location, site)
                if cached is not None:
                    return cached, True
    except SQLAlchemyError:
        logger.warning("天气缓存不可用，已跳过缓存")
        db.session.rollback()
    try:
        weather_data = weather_service.get_current_weather(location) if weather_service else None
    except Exception:
        logger.warning("获取天气失败，暂时停算")
        weather_data = None
    if not isinstance(weather_data, dict) or not weather_data:
        return get_fallback_weather_data(), False
    if trusted(weather_data) and (
        not site or weather_data.get('location') != location or weather_data.get('weather_point_hash') != site
    ):
        return get_fallback_weather_data(), False
    try:
        weather_data = merge_weather_cache(location, weather_data, publish=True)
        db.session.commit()
    except (SQLAlchemyError, TypeError, ValueError):
        logger.warning("天气缓存写入失败，已忽略")
        db.session.rollback()
    return _strip_history(weather_data), False


def get_fallback_weather_data():
    """暂时无数据时仅保留缺失标志，不向业务路径填入示例温度。"""
    return {'is_mock': True, 'data_source': 'Unavailable', 'weather_condition': '暂无数据'}


def set_weather_values(record, data, service):
    """日表只接收清洗过的字段。不同写入路径统一识别站内天气提示。"""
    for name in (
        'temperature', 'temperature_max', 'temperature_min', 'humidity', 'pressure',
        'weather_condition', 'wind_speed', 'pm25', 'aqi',
    ):
        setattr(record, name, data.get(name))
    extreme = service.identify_extreme_weather(data)
    record.is_extreme = bool(extreme.get('is_extreme'))
    record.extreme_type = (
        '、'.join(item['type'] for item in extreme.get('conditions', [])) if record.is_extreme else None
    )


def _usable_comparison(rows, days):
    """兼容接口只返回本版带出处、日期连续的对照结果，不能混用旧的模拟缓存。"""
    if not isinstance(rows, list) or not rows or len(rows) > days:
        return False
    first = today_local()
    for index, row in enumerate(rows):
        if (not isinstance(row, dict) or row.get('comparison_only') is not True
                or row.get('is_mock') is not False or row.get('is_demo', False) is not False
                or row.get('data_source') not in ('QWeather', 'Open-Meteo', 'QWeather+Open-Meteo')):
            return False
        d = (first + timedelta(days=index)).isoformat()
        hi, lo = measurement(row.get('temperature_max')), measurement(row.get('temperature_min'))
        if hi is None or lo is None or hi < lo or row.get('date') != d or row.get('forecast_date') != d:
            return False
    return True


def get_forecast_with_cache(location, days=7, ttl_minutes=None):
    """获取带缓存的天气预报"""
    if is_demo_mode():
        return get_demo_forecast_data(days=days), True
    location = _weather_cache_location(location)
    if ttl_minutes is None:
        ttl_minutes = current_app.config.get('FORECAST_CACHE_TTL_MINUTES', 20)
    ttl_seconds = max(int(ttl_minutes * 60), 60)
    redis_client = _get_redis_client()
    redis_key = _redis_cache_key('weather:forecast', location, days)
    redis_payload = _redis_get_json(redis_client, redis_key, [])
    if _usable_comparison(redis_payload, days):
        return redis_payload, True
    now = utcnow()
    cache = None
    try:
        cache = ForecastCache.query.filter_by(location=location, days=days).order_by(
            ForecastCache.fetched_at.desc(),
            ForecastCache.id.desc()
        ).first()
        if cache and cache.fetched_at:
            # 确保从数据库读取的 datetime 是 UTC aware 的
            candidate = safe_json_loads(cache.payload, [])
            if (timedelta(0) <= now - ensure_utc_aware(cache.fetched_at) <= timedelta(minutes=ttl_minutes)
                    and not cache.is_mock and _usable_comparison(candidate, days)):
                return candidate, True
    except Exception as exc:
        logger.warning("预报缓存不可用，已跳过缓存: %s", exc)
        db.session.rollback()
    weather_service = get_weather_fetcher()
    try:
        if weather_service is None:
            raise RuntimeError("Weather fetcher not configured")
        forecast_data = weather_service.get_weather_forecast(location, days=days)
    except Exception as exc:
        logger.warning("获取天气预报失败，使用兜底数据: %s", exc)
        forecast_data = []
    if not _usable_comparison(forecast_data, days):
        return [], False
    try:
        _redis_set_json(redis_client, redis_key, ttl_seconds, forecast_data)
        if cache:
            cache.payload = json.dumps(forecast_data, ensure_ascii=False)
            cache.fetched_at = now
            cache.is_mock = bool(forecast_data and forecast_data[0].get('is_mock'))
        else:
            cache = ForecastCache(
                location=location,
                days=days,
                fetched_at=now,
                payload=json.dumps(forecast_data, ensure_ascii=False),
                is_mock=bool(forecast_data and forecast_data[0].get('is_mock'))
            )
            db.session.add(cache)
        db.session.commit()
    except Exception as exc:
        logger.warning("预报缓存写入失败，已忽略: %s", exc)
        db.session.rollback()
    return forecast_data, False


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
    for index, item in enumerate(forecast_data[:days or len(forecast_data)]):
        if not isinstance(item, dict):
            return False
        if item.get('is_mock'):
            return False
        if item.get('data_source') != 'QWeather':
            return False
        for field in ('temperature_max', 'temperature_min', 'temperature_mean', 'humidity'):
            try:
                value = float(item.get(field))
            except (TypeError, ValueError):
                return False
            if not math.isfinite(value):
                return False
        if expected_start_date is not None:
            item_date = _qweather_forecast_date(item.get('date') or item.get('forecast_date'))
            if item_date != expected_start_date + timedelta(days=index):
                return False
    return True


def _parse_qweather_only_cache_payload(payload, days, expected_start_date=None):
    if not isinstance(payload, dict):
        return None, None
    forecast_data = payload.get('daily') or payload.get('forecast')
    meta = payload.get('meta') or {}
    if not _valid_qweather_only_forecast(
        forecast_data,
        days=days,
        expected_start_date=expected_start_date,
    ):
        return None, None
    return forecast_data[:days], meta


def get_qweather_forecast_with_cache(location, days=7, ttl_minutes=None):
    """获取和风-only天气预报，失败时返回空数据而不是模拟预报。"""
    try:
        days = max(1, min(int(days or 7), 7))
    except Exception:
        days = 7
    if is_demo_mode():
        return [], False, {'source': 'QWeather', 'error': 'demo_mode'}

    location = _weather_cache_location(location)
    if ttl_minutes is None:
        ttl_minutes = current_app.config.get('FORECAST_CACHE_TTL_MINUTES', 20)
    ttl_seconds = max(int(ttl_minutes * 60), 60)
    cache_location = f'qweather-only:{location}'
    expected_start_date = today_local()
    redis_client = _get_redis_client()
    redis_key = _redis_cache_key('weather:qweather_forecast', location, days)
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
        if cache and cache.fetched_at:
            if now - ensure_utc_aware(cache.fetched_at) <= timedelta(minutes=ttl_minutes):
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

    weather_service = get_weather_fetcher()
    meta = {'source': 'QWeather'}
    forecast_data = []
    try:
        if weather_service is None or not hasattr(weather_service, 'get_qweather_daily_forecast'):
            raise RuntimeError("QWeather forecast fetcher not configured")
        result = weather_service.get_qweather_daily_forecast(location, days=days)
        if isinstance(result, dict):
            forecast_data = result.get('daily') or []
            meta = result.get('meta') or meta
            if not result.get('success') and not forecast_data:
                return [], False, meta
        else:
            forecast_data = result or []
    except Exception as exc:
        logger.warning("获取和风-only预报失败: %s", exc)
        return [], False, {'source': 'QWeather', 'error': 'fetch_failed'}

    if not _valid_qweather_only_forecast(
        forecast_data,
        days=days,
        expected_start_date=expected_start_date,
    ):
        meta.setdefault('error', 'qweather_data_incomplete')
        return [], False, meta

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


def get_consecutive_hot_days(location, target_date=None, today_max=None, threshold=None, max_days=7):
    """Count consecutive hot days up to target_date."""
    if is_demo_mode():
        return 5
    if not location:
        return 0
    if threshold is None:
        if has_app_context():
            threshold = current_app.config.get('HEAT_HOT_DAY_THRESHOLD', 35)
        else:
            threshold = 35
    try:
        threshold = float(threshold)
    except (TypeError, ValueError):
        threshold = 35
    if target_date is None:
        target_date = today_local()

    if today_max is None:
        record = WeatherData.query.filter_by(
            date=target_date,
            location=location
        ).first()
        if record and record.temperature_max is not None:
            today_max = record.temperature_max
    if today_max is None:
        return 0
    try:
        today_max = float(today_max)
    except (TypeError, ValueError):
        return 0
    if today_max < threshold:
        return 0

    count = 1
    if max_days is None or max_days <= 1:
        return count
    lookback = max_days - 1
    records = WeatherData.query.filter(
        WeatherData.location == location,
        WeatherData.date < target_date
    ).order_by(WeatherData.date.desc()).limit(lookback).all()
    expected = target_date - timedelta(days=1)
    for record in records:
        if record.date != expected:
            break
        if record.temperature_max is None or record.temperature_max < threshold:
            break
        count += 1
        expected = expected - timedelta(days=1)
    return count
