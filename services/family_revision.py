"""县点当日温度订正。只读已取得的七日批次，家庭私有地点不参与查询。"""
from __future__ import annotations

from datetime import timedelta
import json
from math import ceil, floor

from flask import current_app

from core.constants import DEFAULT_CITY_LABEL
from core.db_models import ForecastCache
from core.extensions import db
from core.heat_inputs import DAILY_LIMIT, LOCAL, parse_stamp, trusted
from core.time_utils import ensure_utc_aware
from core.weather import is_demo_mode
from core.weather_evidence import grid_at_point, point_hash, point_identity
from services.alert_temperature import validated_point
from services.forecast_batches import checked_batch, configured_point
from services.forecast_revision import DailyDecision, at_weather_read, resolve_daily


def cached_week(point, now):
    """和风县级数据库缓存只看最新一条。缓存读取失败不另发请求，也不向前翻旧版。"""
    if not point or point != validated_point(configured_point()) or is_demo_mode():
        return None
    try:
        with db.session.no_autoflush:
            cached = ForecastCache.query.filter_by(location=f'qweather-only:{DEFAULT_CITY_LABEL}', days=7).order_by(
                ForecastCache.fetched_at.desc(), ForecastCache.id.desc(),
            ).first()
        if (not cached or cached.is_mock is not False or not cached.fetched_at
                or not isinstance(cached.payload, str) or not 0 < len(cached.payload) <= 100000):
            return None
        fetched = ensure_utc_aware(cached.fetched_at)
        limit = fetched + timedelta(minutes=current_app.config.get('FORECAST_CACHE_TTL_MINUTES', 20))
        if not fetched <= now < limit:
            return None
        obj = json.loads(cached.payload)
        if not isinstance(obj, dict) or obj.keys() != {'daily', 'meta'}:
            return None
        rows, meta = obj['daily'], obj['meta']
        if (not checked_batch(rows, meta, at=now) or meta['source'] != 'QWeather'
                or parse_stamp(meta.get('fetched_at')) != fetched or parse_stamp(meta.get('expires_at')) > limit):
            return None
        return rows, meta
    except (ValueError, TypeError, OverflowError, RecursionError):
        return None
    except Exception:
        db.session.rollback()
        current_app.logger.warning('县级日预报缓存核对失败')
        return None


class DailyReview:
    """首读与向页面返回前各核对一次，排除过期、跨日及同刻矛盾的极值。"""

    def __init__(self, raw, forecast, point, now, *, allow_model=False):
        self.raw = at_weather_read(raw, now) or {}
        self.forecast = forecast
        self.point = point
        self.allow_model = allow_model
        self.source = forecast[1].get('source') if forecast else None
        self.read_at = now
        self.initial = resolve_daily(self.raw, self.forecast, point, now,
                                     source=self.source, allow_model=allow_model)

    def at(self, now):
        if now < self.read_at or now.astimezone(LOCAL).date() != self.read_at.astimezone(LOCAL).date():
            return DailyDecision(None, None, 0)
        return resolve_daily(self.raw, self.forecast, self.point, now, source=self.source,
                             allow_model=self.allow_model, previous=self.initial)

    def _winner(self, decision):
        if not decision.daily:
            return {}
        if decision.days and not decision.superseded_first:
            meta = self.forecast[1]
            if decision.daily[2] == parse_stamp(meta['update_time']):
                return meta
        return self.raw

    def expiry(self, decision):
        """不把较新的日预报延长到实况的缓存期限，反过来也一样。"""
        return parse_stamp(self._winner(decision).get('expires_at'))

    def weather(self, current, decision, now):
        """保留独立实况、空气及有时戳的逐小时资料。禁止异源合成当日分。"""
        data = dict(current)
        if not decision.daily or (data and data.get('data_source') != decision.source):
            if data.get('temperature_range_source') == 'daily':
                data.update(temperature_min=None, temperature_max=None, temperature_range_source='unavailable',
                            temperature_range_updated_at=None, temperature_range_date=None, temperature_estimated=True)
                for key in ('tmax', 'tmin', 'temperature_range_time_kind', 'temperature_range_confidence'):
                    data.pop(key, None)
            return data
        if not data:
            # 独立日预报只有当日极值，不能据此生成一条实况或补造空气资料。
            data = dict(data_source=decision.source, is_forecast=True, is_mock=False)
        low, high, stamp = decision.daily
        for key in ('tmax', 'tmin', 'temperature_range_hours', 'temperature_range_confidence'):
            data.pop(key, None)
        data.update(temperature_min=low, temperature_max=high, temperature_range_source='daily',
                    temperature_range_updated_at=stamp.isoformat(), temperature_estimated=False,
                    temperature_range_date=now.astimezone(LOCAL).date().isoformat(),
                    temperature_range_time_kind='provider' if decision.source == 'QWeather' else 'retrieved')
        # 原实况在收取时已经独立验时。合并结果保留原收取时刻，不能把订正写成早于发布就已收到。
        fetched = parse_stamp(self._winner(decision).get('fetched_at'))
        prior = parse_stamp(data.get('fetched_at'))
        if fetched and prior and fetched > prior:
            data.update(observation_fetched_at=data['fetched_at'], fetched_at=fetched.isoformat())
        deadline = self.expiry(decision)
        if deadline:
            data['expires_at'] = min(deadline, parse_stamp(data.get('expires_at')) or deadline).isoformat()
        return data


def family_weather(raw, now):
    """已选择都昌参考点的家庭共用一份当日依据。保留独立预报，不接受未绑定的实况。"""
    point = validated_point(configured_point())
    if not point:
        return {}
    data = at_weather_read(raw, now)
    if (not trusted(data) or data.get('is_mock') is not False or data.get('is_forecast')
            or data.get('weather_point_hash') != point_hash(point) or not point_identity(data, point)
            or ('expires_at' in data and (not parse_stamp(data['expires_at']) or parse_stamp(data['expires_at']) <= now))):
        data = {}
    if data.get('data_source') == 'Open-Meteo':
        # 该产品的获取时刻不能与和风的发布时间比较。旧县点记录仍需通过县点摘要。
        if any(k in data for k in ('grid_longitude', 'grid_latitude')) and not grid_at_point(
            {'longitude': data.get('grid_longitude'), 'latitude': data.get('grid_latitude')}, point,
        ):
            return {}
        return data
    if data:
        data.setdefault('location', DEFAULT_CITY_LABEL)
    review = DailyReview(data, cached_week(point, now), point, now)
    return review.weather(data, review.initial, now)


def weather_expiry(weather, now, forecast=None):
    """本地午夜、天气报文及各独立时钟中最早到期时，要求重查。"""
    local = now.astimezone(LOCAL)
    limits = [local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)]
    for field, hours in (('observed_at', 2), ('air_observed_at', 2), ('temperature_range_updated_at', 12)):
        stamp = parse_stamp(weather.get(field))
        if stamp and stamp <= now <= stamp + timedelta(hours=hours):
            limits.append(stamp + timedelta(hours=hours))
    series = weather.get('hourly_series')
    updated = (parse_stamp(series[0].get('update_time'))
               if isinstance(series, list) and series and isinstance(series[0], dict) else None)
    if weather.get('temperature_range_source') == 'hourly':
        updated = updated or parse_stamp(weather.get('temperature_range_updated_at'))
    if updated and updated <= now <= updated + timedelta(hours=2):
        limits.extend((updated + timedelta(hours=2),
                       local.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)))
    for entry in (weather, forecast or {}):
        expiry = parse_stamp(entry.get('expires_at'))
        if expiry:
            limits.append(expiry)
    if forecast:
        stamp = parse_stamp(forecast.get('update_time'))
        if stamp:
            limits.append(stamp + DAILY_LIMIT)
    return min(limits)


def weather_window(weather, now):
    deadline = weather_expiry(weather, now)
    return {
        'now': ceil(now.timestamp() * 1000),
        'until': floor(deadline.timestamp() * 1000),
        'day': now.astimezone(LOCAL).date().isoformat(),
        'label': (lambda t: f'{t.month}月{t.day}日 {t:%H:%M}')(deadline.astimezone(LOCAL)),
    }
