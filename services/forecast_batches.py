"""七日天气只使用明确来源的公共点日序列。外部请求不能写入预报档案。"""
from __future__ import annotations

from datetime import date
import hashlib
import json
import logging

from flask import current_app, has_app_context
from sqlalchemy.exc import IntegrityError

from core.constants import DEFAULT_CITY_LABEL
from core.heat_inputs import LOCAL, parse_stamp
from core.time_utils import utcnow
from core.weather_evidence import forecast_provenance
from services.heat_history import public_heat_history, rolling_heat

logger = logging.getLogger(__name__)


def configured_point():
    if not has_app_context():
        return None
    return (current_app.config.get('QWEATHER_CANONICAL_LOCATION')
            or current_app.config.get('DEFAULT_LOCATION'))


def checked_batch(rows, meta, at=None, *, reference_code=None):
    """校验的是产品与批次，缺湿度不妨碍读取另一来源的完整日温度。"""
    if not isinstance(meta, dict) or not isinstance(rows, list) or len(rows) != 7:
        return False
    if reference_code is not None:
        from services.town_forecast import valid_town_week
        return valid_town_week(reference_code, rows, meta, utcnow() if at is None else at)
    if meta.get('reference_code') is not None:
        return False
    return forecast_provenance(rows, meta, meta.get('source'), configured_point(),
                               utcnow() if at is None else at)


def obtain_week(location, primary, fallback):
    """保持一个完整批次。不能从两个来源各取几天拼出一周。"""
    for source, fetch in (('QWeather', primary), ('Open-Meteo', fallback)):
        try:
            rows, cached, meta = fetch(location, days=7)
            if checked_batch(rows, meta) and meta.get('source') == source:
                return rows, dict(meta, from_cache=bool(cached))
        except Exception:
            logger.warning("七日气象来源暂不可用，source=%s", source)
    return [], {}


def heat_comparison(rows, meta, start):
    """和风为主时，历史与未来均另取同一 Open-Meteo 点，绝不拼接两个产品。"""
    if not has_app_context() or current_app.config.get('HEAT_HISTORY_ENABLED') is not True:
        return []
    from core.weather import get_openmeteo_forecast_with_cache
    try:
        if not checked_batch(rows, meta):
            return []
        history = public_heat_history(DEFAULT_CITY_LABEL, start)
        if history.get('status') != 'ok':
            return []
        if meta['source'] == 'QWeather':
            rows, _, meta = get_openmeteo_forecast_with_cache(DEFAULT_CITY_LABEL, days=7)
        if not checked_batch(rows, meta) or meta['source'] != 'Open-Meteo':
            return []
        return rolling_heat(rows, history, utcnow(), configured_point())
    except Exception:
        logger.warning("近期升温对照暂不可用，保留原预报")
        return []


def persist_forecast_vintages(rows, *, meta=None):
    """仅供显式后台归档调用。用上游实际更新时间和内容核对修订版，零提前期不会变成一天。

    Open-Meteo 常规预报只有抓取时间，不能在此冒充起报版本。只存白名单天气字段，
    不保存就诊预测、会话或用户地点。由调用方提交事务。
    """
    if not checked_batch(rows, meta) or meta.get('source') != 'QWeather':
        return 0
    from core.db_models import ForecastVintage
    from core.extensions import db
    issued = parse_stamp(meta['update_time']).astimezone(LOCAL)
    total = 0
    for row in rows:
        target = date.fromisoformat(row['date'])
        lead = (target - issued.date()).days
        if not 0 <= lead <= 7:
            continue
        payload = {
            'version': 3, 'source': 'QWeather', 'origin_kind': 'provider_update',
            'updated_at': issued.isoformat(), 'forecast_point_hash': meta['forecast_point_hash'],
            'target_date': row['date'], 'lead_day': lead, 'temperature_unit': '°C',
            'temperature_max': float(row['temperature_max']),
            'temperature_min': float(row['temperature_min']),
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), allow_nan=False)
        key = dict(location=DEFAULT_CITY_LABEL, issue_date=issued.date(), target_date=target,
                   source='QWeather', vintage_sha256=hashlib.sha256(encoded.encode()).hexdigest())
        if ForecastVintage.query.filter_by(**key).first() is not None:
            continue
        try:
            with db.session.begin_nested():
                db.session.add(ForecastVintage(**key, lead_day=lead, payload_json=encoded))
                db.session.flush()
            total += 1
        except IntegrityError:
            if ForecastVintage.query.filter_by(**key).first() is None:
                raise
    return total
