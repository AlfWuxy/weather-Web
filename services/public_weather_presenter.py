# -*- coding: utf-8 -*-
"""公开县级信息的呈现边界，不读取家庭健康档案。"""
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import current_app
from sqlalchemy.exc import SQLAlchemyError

from core.db_models import WeatherAlert
from core.extensions import db
from core.time_utils import ensure_utc_aware, utcnow
from core.weather import resolve_weather_city_label


def beijing_weather_time(value):
    """天气快照用带时区 ISO 时间，数据库无时区的预警时间沿用 UTC 约定。"""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return ''
        if value.tzinfo is None:
            return ''
    if not isinstance(value, datetime):
        return ''
    try:
        local = ensure_utc_aware(value).astimezone(timezone(timedelta(hours=8)))
    except (ValueError, OverflowError):
        return ''
    return f'{local.year}年{local.month}月{local.day}日 {local:%H:%M}'


def alert_validity_label(starts_at, ends_at):
    """预警起止时间与天气刷新时间分别展示。"""
    start, end = beijing_weather_time(starts_at), beijing_weather_time(ends_at)
    if not start or not end:
        return '预警有效期暂时无法确认'
    return f'预警有效期 {start} 至 {end}（北京时间）'


def public_official_alerts(location):
    """只展示来源及有效期明确的官方预警；查询失败不能解释为无预警。"""
    now = utcnow()
    locations = {location, resolve_weather_city_label(location)}
    if locations & {'都昌', '都昌县'}:
        locations.update({'都昌', '都昌县'})
        canonical = current_app.config.get('QWEATHER_CANONICAL_LOCATION')
        if canonical:
            locations.add(canonical)
    try:
        alerts = WeatherAlert.query.filter(
            WeatherAlert.location.in_(locations),
            WeatherAlert.is_official.is_(True),
            WeatherAlert.source == 'QWeather',
            WeatherAlert.starts_at <= now,
            WeatherAlert.ends_at >= now,
        ).order_by(WeatherAlert.alert_date.desc()).all()
        return [{
            'alert_type': row.alert_type,
            'alert_level': row.alert_level,
            'description': row.description,
            'validity_label': alert_validity_label(row.starts_at, row.ends_at),
            'expires_ms': int(ensure_utc_aware(row.ends_at).timestamp() * 1000),
        } for row in alerts]
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.warning('公开预警读取失败，显示待确认状态')
        return None


def configured_miniprogram_qr():
    """仅接受管理员提供的本地静态图片，不生成或推断小程序码。"""
    filename = current_app.config.get('MINIPROGRAM_QR_STATIC_PATH')
    if not filename:
        legacy = current_app.config.get('WX_MINIPROGRAM_ACTION_CODE_IMAGE', '')
        filename = legacy[7:] if isinstance(legacy, str) and legacy.startswith('static/') else None
    if not isinstance(filename, str) or not filename.strip():
        return None
    static_root = Path(current_app.static_folder).resolve()
    candidate = (static_root / filename).resolve()
    if not candidate.is_relative_to(static_root):
        return None
    if candidate.suffix.lower() not in {'.png', '.jpg', '.jpeg', '.webp'} or not candidate.is_file():
        return None
    return candidate.relative_to(static_root).as_posix()
