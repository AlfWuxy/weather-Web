"""七日天气只使用明确来源的公共点日序列。外部请求不能写入预报档案。"""
from __future__ import annotations

from datetime import date
import hashlib
import json
import logging
import re

from flask import current_app, has_app_context, has_request_context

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


class ReviewClock:
    """只在本次请求内部传递。任意相邻读数跨线或回拨，整次复核持续失效。"""

    def __init__(self):
        self.last = None
        self.changed = False

    def read(self):
        stamp = parse_stamp(utcnow())
        if stamp is None or (self.last is not None and review_clock_changed(self.last, stamp)):
            self.changed = True
        self.last = stamp
        return stamp


def _read_at(review_clock):
    return review_clock.read() if review_clock is not None else parse_stamp(utcnow())


def verified_week_time(rows, meta, first, reference_code, *, review_clock=None):
    """按核验当刻的本地日期及原有效期检查整批，返回同一个服务端时刻。"""
    at = _read_at(review_clock)
    if (at is None or at.astimezone(LOCAL).date() != first
            or not checked_batch(rows, meta, at=at, reference_code=reference_code)):
        raise ValueError('unverified or expired weather batch')
    return at


def review_clock_changed(start, finish):
    """跨日、跨复核时刻或时钟回拨时，旧排班结果不能继续使用。"""
    from core.clinic_counts import DECISION_HOUR

    start, finish = parse_stamp(start), parse_stamp(finish)
    if not start or not finish or finish < start:
        return True
    before, after = start.astimezone(LOCAL), finish.astimezone(LOCAL)
    return before.date() != after.date() or before.hour < DECISION_HOUR <= after.hour


def obtain_week(location, primary, fallback, *, review_clock=None):
    """保持一个完整批次。不能从两个来源各取几天拼出一周。"""
    for source, fetch in (('QWeather', primary), ('Open-Meteo', fallback)):
        try:
            rows, cached, meta = fetch(location, days=7)
            at = _read_at(review_clock)
            if at is not None and checked_batch(rows, meta, at=at) and meta.get('source') == source:
                return rows, dict(meta, from_cache=bool(cached))
        except Exception:
            logger.warning("七日气象来源暂不可用，source=%s", source)
    return [], {}


def heat_comparison(rows, meta, start, *, review_clock=None):
    """和风为主时，历史与未来均另取同一 Open-Meteo 点，绝不拼接两个产品。"""
    if not has_app_context() or current_app.config.get('HEAT_HISTORY_ENABLED') is not True:
        return []
    from core.weather import get_openmeteo_forecast_with_cache
    try:
        at = _read_at(review_clock)
        if at is None or not checked_batch(rows, meta, at=at):
            return []
        history = public_heat_history(DEFAULT_CITY_LABEL, start)
        if history.get('status') != 'ok':
            return []
        if meta['source'] == 'QWeather':
            rows, _, meta = get_openmeteo_forecast_with_cache(DEFAULT_CITY_LABEL, days=7)
        at = _read_at(review_clock)
        if at is None or not checked_batch(rows, meta, at=at) or meta['source'] != 'Open-Meteo':
            return []
        return rolling_heat(rows, history, at, configured_point())
    except Exception:
        logger.warning("近期升温对照暂不可用，保留原预报")
        return []


_META = frozenset({
    'source', 'location', 'location_code', 'update_time', 'update_time_kind', 'forecast_point_hash',
    'fx_link', 'fetched_at', 'expires_at',
})
_DAILY = frozenset({
    'date', 'forecast_date', 'temperature_max', 'temperature_min', 'temperature_mean',
    'temperature_mean_kind', 'temperature_unit', 'humidity', 'condition', 'condition_night',
    'wind_dir', 'wind_speed', 'wind_speed_unit', 'uv_index', 'sunrise', 'sunset',
    'precipitation_mm', 'precipitation_unit', 'precip_probability', 'precip_probability_kind',
    'precip_probability_unit', 'data_source', 'is_mock', 'forecast_point_hash', 'update_time',
    'update_time_kind',
})


def _cache_contract(rows, meta):
    """服务端格式之外的字段、自由文本附注及个人位置不进入归档。"""
    from services.weather_alerts import safe_public_text
    if (not checked_batch(rows, meta) or meta['source'] != 'QWeather'
            or meta.keys() - _META or meta.get('location') != DEFAULT_CITY_LABEL):
        return False
    if 'fx_link' in meta:
        link = meta['fx_link']
        if (not isinstance(link, str) or len(link) > 220 or not safe_public_text(link)
                or not re.fullmatch(r'https://www\.qweather\.com/(?:[a-z]{2}/)?weather/[\w.-]+\.html', link)):
            return False
    for row in rows:
        if row.keys() - _DAILY:
            return False
        for key in ('temperature_max', 'temperature_min', 'temperature_mean'):
            if type(row.get(key)) not in (int, float):
                return False
        for key, limit in (('humidity', 100), ('wind_speed', 150), ('uv_index', 30), ('precipitation_mm', 2000)):
            value = row.get(key)
            if value is not None and (type(value) not in (int, float) or not 0 <= value <= limit):
                return False
        for key in ('condition', 'condition_night', 'wind_dir'):
            value = row.get(key, '')
            if value != '' and (not isinstance(value, str) or len(value) > 32 or not safe_public_text(value)):
                return False
        for key in ('sunrise', 'sunset'):
            value = row.get(key)
            if value not in (None, '') and (not isinstance(value, str) or not re.fullmatch(
                r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', value,
            )):
                return False
        if (row.get('temperature_mean_kind') != 'midpoint'
                or row.get('wind_speed_unit', 'km/h') != 'km/h'
                or row.get('precipitation_unit', 'mm') != 'mm'
                or any(row.get(k) is not None for k in (
                    'precip_probability', 'precip_probability_kind', 'precip_probability_unit'))):
            return False
    return True


def _records(rows, meta):
    if not _cache_contract(rows, meta):
        return []
    issued = parse_stamp(meta['update_time']).astimezone(LOCAL)
    result = []
    for row in rows:
        target = date.fromisoformat(row['date'])
        lead = (target - issued.date()).days
        if not 0 <= lead <= 7:
            return []
        payload = {
            'version': 3, 'source': 'QWeather', 'origin_kind': 'provider_update',
            'updated_at': issued.isoformat(), 'forecast_point_hash': meta['forecast_point_hash'],
            'target_date': row['date'], 'lead_day': lead, 'temperature_unit': '°C',
            'temperature_max': float(row['temperature_max']),
            'temperature_min': float(row['temperature_min']),
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), allow_nan=False)
        result.append(dict(location=DEFAULT_CITY_LABEL, issue_date=issued.date(), target_date=target,
                           source='QWeather', vintage_sha256=hashlib.sha256(encoded.encode()).hexdigest(),
                           lead_day=lead, payload_json=encoded))
    return result


def _insert_count(connection, table, records):
    """PostgreSQL 多行插入的 rowcount 可能为 -1，只数实际新增的返回行。"""
    if connection.dialect.name == 'postgresql':
        from sqlalchemy.dialects.postgresql import insert
    elif connection.dialect.name == 'sqlite':
        from sqlalchemy.dialects.sqlite import insert
    else:
        raise ValueError('archive_engine')
    stmt = insert(table).values(records).on_conflict_do_nothing(
        index_elements=['location', 'issue_date', 'target_date', 'source', 'vintage_sha256'],
    )
    if connection.dialect.name == 'postgresql':
        return len(connection.execute(stmt.returning(table.c.id)).scalars().all())
    return connection.execute(stmt).rowcount


def _save(records):
    """在同一事务中核对七天。静默漏写、旧版本内容冲突也必须整批撤回。"""
    from sqlalchemy import select
    from core.db_models import ForecastVintage
    from core.extensions import db

    if len(records) != 7 or len({r['target_date'] for r in records}) != 7:
        raise ValueError('archive_incomplete')
    table = ForecastVintage.__table__
    columns = ('location', 'issue_date', 'target_date', 'source', 'vintage_sha256', 'lead_day', 'payload_json')
    expected = {tuple(r[key] for key in columns) for r in records}
    query = select(*(table.c[key] for key in columns)).where(
        table.c.location == records[0]['location'], table.c.issue_date == records[0]['issue_date'],
        table.c.source == records[0]['source'], table.c.vintage_sha256.in_([r['vintage_sha256'] for r in records]),
    )
    db.session.flush()
    conn = db.session.connection()
    if conn.dialect.name == 'sqlite' and not conn.connection.driver_connection.in_transaction:
        # 旧版 SQLite 驱动在首个写操作前不发 BEGIN，不能让释放保存点替调用方提交。
        conn.exec_driver_sql('BEGIN IMMEDIATE')
    with conn.begin_nested():
        count = _insert_count(conn, table, records)
        if not 0 <= count <= len(records):
            raise ValueError('archive_rowcount')
        saved = [tuple(row) for row in conn.execute(query)]
        if len(saved) != 7 or set(saved) != expected:
            raise ValueError('archive_mismatch')
    return count


def persist_forecast_vintages(rows, *, meta=None):
    """仅供后台调用。只存气温版本，不存就诊预测、会话、家庭地点或文字。由调用方提交事务。"""
    if has_request_context():
        return 0
    records = _records(rows, meta)
    return _save(records) if records else 0


def _object(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError('duplicate_cache_key')
    return values


def archive_cached_week(*, save=False):
    """只查公共县点的最新数据库缓存，不读历史次选，不联网，不根据网页访问写入。"""
    from core.db_models import ForecastCache
    from core.time_utils import ensure_utc_aware
    from core.weather import is_demo_mode

    if type(save) is not bool or has_request_context() or is_demo_mode():
        raise ValueError('archive_context')
    cache = ForecastCache.query.filter_by(location=f'qweather-only:{DEFAULT_CITY_LABEL}', days=7).order_by(
        ForecastCache.fetched_at.desc(), ForecastCache.id.desc(),
    ).first()
    if (not cache or cache.is_mock is not False or not cache.fetched_at or not isinstance(cache.payload, str)
            or not 0 < len(cache.payload) <= 100000):
        raise ValueError('archive_cache')
    obj = json.loads(cache.payload, object_pairs_hook=_object)
    if not isinstance(obj, dict) or obj.keys() != {'daily', 'meta'} or not isinstance(obj['meta'], dict):
        raise ValueError('archive_object')
    meta = obj['meta']
    fetched = parse_stamp(meta.get('fetched_at'))
    if fetched is None or ensure_utc_aware(cache.fetched_at) != fetched:
        raise ValueError('cache_clock')
    records = _records(obj['daily'], meta)
    if len(records) != 7:
        raise ValueError('archive_unverified')
    return _save(records) if save else len(records)
