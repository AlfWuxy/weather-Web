# -*- coding: utf-8 -*-
"""Weather data sync pipeline (CSV backfill + daily API update)."""
import argparse
import json
from datetime import date, datetime
from pathlib import Path
import sys

import pandas as pd
from sqlalchemy.orm import Load

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    # 兼容旧定时任务和手工命令从任意目录直接执行脚本。
    sys.path.insert(0, str(ROOT_DIR))

from core.app import create_app  # noqa: E402
from core.constants import DEFAULT_CITY_LABEL  # noqa: E402
from core.db_models import CommunityDaily, DailyStatus, FamilyMember, Pair, User, WeatherData  # noqa: E402
from core.heat_inputs import LOCAL, measurement, parse_stamp  # noqa: E402
from core.weather_evidence import point_hash, point_identity  # noqa: E402
from core.extensions import db  # noqa: E402
from core.weather import (  # noqa: E402
    canonical_weather_location,
    get_consecutive_hot_days,
    is_air_quality_available,
    is_qweather_production_ready,
    is_weather_observation_fresh,
)
from core.time_utils import ensure_utc_aware, today_local, utcnow  # noqa: E402
from services.action_events import fill_community_daily_action_columns, is_test_pair  # noqa: E402
from services.heat_action_service import HeatActionService  # noqa: E402
from services.warning_service import family_weather_location, reference_location  # noqa: E402
from services.weather_service import WeatherService, _short_weather_text  # noqa: E402

app = create_app(register_blueprints=False)

CSV_RENAME_MAP = {
    '日期': 'date',
    '2米平均气温 (多源融合)(°C)': 'temperature',
    '2米最高气温 (多源融合)(°C)': 'temperature_max',
    '2米最低气温 (多源融合)(°C)': 'temperature_min',
    '2米平均相对湿度 (多源融合)(%)': 'humidity',
    '10米平均风速 (多源融合)(m/s)': 'wind_speed'
}

DEFAULT_CSV_PATH = ROOT_DIR / 'data' / 'raw' / '逐日数据.csv'
REQUIRED_ACTION_WEATHER_FIELDS = {
    'temperature': (-90, 60),
    'temperature_max': (-90, 60),
    'temperature_min': (-90, 60),
    'humidity': (0, 100),
}
ESCALATED_RELAY_STAGES = {'backup', 'community', 'emergency'}


def _validate_action_weather(weather_data, target_date):
    """校验实况、日预报和本站参考点。只返回固定来源标签，不回显上游原文。"""
    source = 'unknown'

    def result(reason=None, missing=()):
        return {
            'valid': reason is None, 'reason': reason,
            'weather_source': source, 'missing_fields': list(missing),
        }

    if not isinstance(weather_data, dict) or not weather_data:
        return result('weather_unavailable', REQUIRED_ACTION_WEATHER_FIELDS)
    raw = weather_data.get('data_source') or weather_data.get('source')
    if raw in ('QWeather', 'Open-Meteo', 'Mock', 'Demo'):
        source = raw
    if weather_data.get('is_mock') or weather_data.get('is_demo'):
        return result('mock_weather')
    if source != 'QWeather':
        return result('untrusted_weather_source')
    if today_local() != target_date:
        return result('target_date_not_today')
    missing = [
        field for field, bounds in REQUIRED_ACTION_WEATHER_FIELDS.items()
        if measurement(weather_data.get(field), *bounds) is None
    ]
    if missing:
        return result('incomplete_weather', missing)

    point = app.config.get('QWEATHER_CANONICAL_LOCATION') or app.config.get('DEFAULT_LOCATION')
    digest = point_hash(point)
    if (not digest or weather_data.get('weather_point_hash') != digest
            or weather_data.get('forecast_point_hash', digest) != digest
            or not point_identity(weather_data, point)):
        return result('unverified_weather_point')
    now = utcnow()
    observed = parse_stamp(weather_data.get('observed_at'))
    if (not observed or not is_weather_observation_fresh(weather_data, now=now, future_tolerance_minutes=0)
            or observed.astimezone(LOCAL).date() != target_date):
        return result('stale_or_missing_observation', ['observed_at'])
    issued = parse_stamp(weather_data.get('temperature_range_updated_at'))
    if (not issued or weather_data.get('temperature_range_date') != target_date.isoformat()
            or weather_data.get('temperature_estimated') is not False
            or weather_data.get('temperature_range_time_kind', 'provider') != 'provider'):
        return result('unverified_daily_range')
    if 'fetched_at' in weather_data:
        fetched = parse_stamp(weather_data['fetched_at'])
        if not fetched or not max(observed, issued) <= fetched <= now:
            return result('invalid_weather_fetch_time')
    if 'expires_at' in weather_data:
        expiry = parse_stamp(weather_data['expires_at'])
        if not expiry or now >= expiry:
            return result('expired_weather')
    if (not is_qweather_production_ready(weather_data)
            or not _short_weather_text(weather_data.get('weather_condition'))):
        return result('incomplete_weather')
    return result()


def _normalize_location(location):
    default_city = app.config.get('DEFAULT_CITY', DEFAULT_CITY_LABEL) or DEFAULT_CITY_LABEL
    return canonical_weather_location(location or default_city)


def _apply_trusted_weather(record, weather_data):
    """把通过 production gate 的当前和风实况写成 quality v1。"""
    air_valid = is_air_quality_available(weather_data)
    record.temperature = weather_data.get('temperature')
    record.temperature_max = weather_data.get('temperature_max')
    record.temperature_min = weather_data.get('temperature_min')
    record.humidity = weather_data.get('humidity')
    record.pressure = weather_data.get('pressure')
    record.weather_condition = weather_data.get('weather_condition')
    record.wind_speed = weather_data.get('wind_speed')
    record.pm25 = weather_data.get('pm25') if air_valid else None
    record.aqi = weather_data.get('aqi') if air_valid else None
    record.data_source = 'QWeather'
    record.observed_at = parse_stamp(weather_data['observed_at'])
    record.air_observed_at = parse_stamp(weather_data.get('air_observed_at')) if air_valid else None
    record.quality_version = 1
    record.air_quality_available = air_valid


def _parse_date(value):
    if isinstance(value, datetime):
        try:
            return value.astimezone(LOCAL).date() if value.tzinfo else value.date()
        except (ValueError, OverflowError):
            return None
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            parsed = date.fromisoformat(value)
            return parsed if parsed.isoformat() == value else None
        except ValueError:
            return None
    return None


def _sync_day(value):
    """只有未传参数才使用今天，实况接口不支持历史回填或未来日期。"""
    today = today_local()
    day = today if value is None else _parse_date(value)
    if day is None:
        return None, 'invalid_target_date'
    return day, None if day == today else 'target_date_not_today'


def backfill_weather_from_csv(csv_path=None, location=None, overwrite=False, start_date=None, end_date=None):
    csv_path = Path(csv_path) if csv_path else DEFAULT_CSV_PATH
    if not csv_path.exists():
        raise FileNotFoundError(f"CSV not found: {csv_path}")

    df = pd.read_csv(csv_path)
    missing_cols = [col for col in CSV_RENAME_MAP if col not in df.columns]
    if missing_cols:
        raise ValueError(f"CSV missing columns: {missing_cols}")

    df = df.rename(columns=CSV_RENAME_MAP)
    df['date'] = pd.to_datetime(df['date'], errors='coerce').dt.date
    df = df[df['date'].notna()]

    if start_date:
        start_date = _parse_date(start_date)
        if start_date:
            df = df[df['date'] >= start_date]
    if end_date:
        end_date = _parse_date(end_date)
        if end_date:
            df = df[df['date'] <= end_date]

    df = df.drop_duplicates(subset=['date'])
    for col in ('temperature', 'temperature_max', 'temperature_min', 'humidity', 'wind_speed'):
        df[col] = pd.to_numeric(df[col], errors='coerce')

    with app.app_context():
        location = _normalize_location(location)
        # CSV 没有上游观测时刻与来源，禁止继续产生无 provenance 新行。
        # 保留结构化返回值，让旧 CLI 能明确记录 fail-closed 原因。
        return {
            'location': location,
            'rows': len(df),
            'created': 0,
            'updated': 0,
            'skipped': len(df),
            'reason': 'missing_observation_provenance',
        }


def _stage_weather(weather_service, day, weather_data, *, overwrite):
    """两种同步共用同一县点。旧响应不能覆盖已入库的较新观测。"""
    record = WeatherData.query.filter_by(date=day, location=DEFAULT_CITY_LABEL).with_for_update().first()
    if record is not None:
        if not overwrite:
            return 'existing_record'
        if (record.data_source == 'QWeather' and record.quality_version >= 1 and record.observed_at
                and ensure_utc_aware(record.observed_at) > parse_stamp(weather_data['observed_at'])):
            return 'newer_observation_exists'
    else:
        record = WeatherData(date=day, location=DEFAULT_CITY_LABEL)
        db.session.add(record)
    extreme = weather_service.identify_extreme_weather(weather_data)
    _apply_trusted_weather(record, weather_data)
    record.is_extreme = bool(extreme.get('is_extreme'))
    record.extreme_type = '、'.join(c['type'] for c in extreme['conditions']) if record.is_extreme else None
    return None


def sync_daily_weather(target_date=None, location=None, overwrite=True):
    with app.app_context():
        day, reason = _sync_day(target_date)
        result = {
            'location': DEFAULT_CITY_LABEL, 'date': day, 'updated': False,
            'skipped': True, 'reason': reason, 'weather_source': 'unknown', 'missing_fields': [],
        }
        if reason:
            return result
        if location is not None and not reference_location(location):
            return dict(result, location=None, reason='unsupported_weather_location')

        weather_service = WeatherService()
        weather_data = weather_service.get_current_weather(DEFAULT_CITY_LABEL)
        validation = _validate_action_weather(weather_data, day)
        if validation['valid']:
            reason = _stage_weather(weather_service, day, weather_data, overwrite=overwrite)
            if reason:
                return dict(result, reason=reason, weather_source=validation['weather_source'])
            db.session.flush()
            validation = _validate_action_weather(weather_data, day)
        if not validation['valid']:
            db.session.rollback()
            return dict(result, reason=validation['reason'], weather_source=validation['weather_source'],
                        missing_fields=validation['missing_fields'])

        db.session.commit()
        return dict(result, updated=True, skipped=False, weather_source=validation['weather_source'])


def _map_heat_level(level):
    return {
        'low': '低风险',
        'medium': '中风险',
        'high': '高风险',
        'extreme': '极高'
    }.get(level) if isinstance(level, str) else None


def _outreach_summary(total_people, confirmed_count, help_count, escalation_count):
    if total_people <= 0:
        return '暂无可用行动数据。'
    pending = total_people - confirmed_count
    if escalation_count > 0:
        return f'已有{escalation_count}个家庭进入升级链，优先安排社区跟进。'
    if help_count > 0:
        return f'已有{help_count}个家庭发出求助，请尽快联系。'
    if pending > 0:
        return f'仍有{pending}个家庭未确认，建议分批提醒。'
    return '全部家庭已完成确认，继续关注高温变化。'


def _eligible_families(day, community_code, *, lock=False):
    """只读同步需要的字段。可不绑定成员，已绑定成员须存在且属于同一照护者。"""
    query = (
        db.session.query(Pair, User)
        .join(User, User.id == Pair.caregiver_id)
        .outerjoin(FamilyMember, FamilyMember.id == Pair.member_id)
        .outerjoin(DailyStatus, (DailyStatus.pair_id == Pair.id) & (DailyStatus.status_date == day))
        .filter(
            Pair.status == 'active', Pair.is_test.is_(False),
            Pair.member_id.is_(None) | (FamilyMember.user_id == Pair.caregiver_id),
            # 已有另一社区的当日确认或求助不能随地点变更转移。
            DailyStatus.id.is_(None) | (DailyStatus.community_code == Pair.community_code),
        )
        .options(
            Load(Pair).load_only(Pair.status, Pair.is_test, Pair.elder_code, Pair.community_code,
                                 Pair.location_query, Pair.caregiver_id, Pair.member_id),
            Load(User).load_only(User.username),
        )
        .order_by(Pair.id).populate_existing()
    )
    if community_code is not None:
        query = query.filter(Pair.community_code == community_code)
    if lock:
        query = query.with_for_update(of=(Pair, User))
    # 复制字段，避免 ORM 对象刷新后同时改掉取数前的快照。地点备注仅在内存比对。
    return {
        pair.id: (pair.community_code, pair.caregiver_id, pair.member_id, pair.location_query)
        for pair, owner in query
        if pair.community_code.strip() and not is_test_pair(pair, owner)
        and family_weather_location(pair) == DEFAULT_CITY_LABEL
    }


def _stage_community(day, code, pair_ids, risk_level, overwrite):
    """按同一批授权家庭写风险与汇总，不重置确认、求助或升级状态。"""
    statuses = {
        status.pair_id: status for status in DailyStatus.query.filter(
            DailyStatus.status_date == day, DailyStatus.pair_id.in_(pair_ids),
        ).with_for_update().all()
    }
    if any(status.community_code != code for status in statuses.values()):
        return None
    updated = 0
    for pair_id in pair_ids:
        status = statuses.get(pair_id)
        if status is None:
            status = DailyStatus(pair_id=pair_id, status_date=day, community_code=code)
            db.session.add(status)
            statuses[pair_id] = status
        if overwrite or not status.risk_level:
            status.risk_level = risk_level
            updated += 1

    total_people = len(pair_ids)
    rows = list(statuses.values())
    confirmed = sum(1 for row in rows if row.confirmed_at)
    help_count = sum(1 for row in rows if row.help_flag)
    escalations = sum(1 for row in rows if row.relay_stage in ESCALATED_RELAY_STAGES)
    risk_dist = {'低风险': 0, '中风险': 0, '高风险': 0, '极高': 0}
    for row in rows:
        if row.risk_level in risk_dist:
            risk_dist[row.risk_level] += 1

    record = CommunityDaily.query.filter_by(community_code=code, date=day).with_for_update().first()
    if record is None:
        record = CommunityDaily(community_code=code, date=day)
        db.session.add(record)
    record.total_people = total_people
    record.escalation_rate = round(escalations / total_people, 4)
    record.risk_distribution = json.dumps(risk_dist, ensure_ascii=False)
    record.outreach_summary = _outreach_summary(total_people, confirmed, help_count, escalations)
    fill_community_daily_action_columns(record, pair_ids, day, rows)
    return updated


def sync_action_daily(target_date=None, community_code=None, overwrite=False):
    """仅为同日在同一家庭绑定中持续使用县级参考的家庭同步。"""
    with app.app_context():
        day, reason = _sync_day(target_date)
        result = {
            'date': day, 'updated': 0, 'communities': 0, 'processed_communities': 0,
            'skipped': True, 'reason': reason, 'skipped_communities': {},
        }
        if reason:
            return result
        initial = _eligible_families(day, community_code)
        if not initial:
            return dict(result, reason='no_active_pairs')
        # 不在等待上游时占用数据库事务。
        db.session.rollback()
        codes = {value[0] for value in initial.values()}
        result['communities'] = len(codes)

        def weather_skipped(validation):
            failure = {k: validation[k] for k in ('reason', 'weather_source', 'missing_fields')}
            return dict(result, reason='weather_unavailable_for_all_communities',
                        skipped_communities={code: failure for code in codes})

        weather_service = WeatherService()
        weather_data = weather_service.get_current_weather(DEFAULT_CITY_LABEL)
        validation = _validate_action_weather(weather_data, day)
        if not validation['valid']:
            return weather_skipped(validation)

        consecutive = get_consecutive_hot_days(
            DEFAULT_CITY_LABEL, target_date=day, today_max=weather_data['temperature_max'],
            weather_data=weather_data,
        )
        heat = HeatActionService().calculate_heat_risk(weather_data, consecutive_hot_days=consecutive)
        risk_level = _map_heat_level(heat.get('risk_level')) if isinstance(heat, dict) else None
        if not risk_level or heat.get('status') not in ('ok', 'degraded'):
            return dict(result, reason='heat_risk_unavailable')

        current = _eligible_families(day, community_code, lock=True)
        communities = {}
        for pair_id, scope in initial.items():
            if current.get(pair_id) == scope:
                communities.setdefault(scope[0], set()).add(pair_id)
        if not communities:
            return dict(result, reason='family_scope_changed')

        reason = _stage_weather(weather_service, day, weather_data, overwrite=True)
        if reason:
            return dict(result, reason=reason)
        updated = 0
        for code, pair_ids in communities.items():
            count = _stage_community(day, code, pair_ids, risk_level, overwrite)
            if count is None:
                db.session.rollback()
                return dict(result, reason='family_scope_changed')
            updated += count

        # 与汇总一次提交。等待锁、计算或写入期间跨日、过期、解绑时整批撤销。
        db.session.flush()
        final = _eligible_families(day, community_code, lock=True)
        if any(final.get(pid) != initial[pid] for ids in communities.values() for pid in ids):
            db.session.rollback()
            return dict(result, reason='family_scope_changed')
        validation = _validate_action_weather(weather_data, day)
        if not validation['valid']:
            db.session.rollback()
            return weather_skipped(validation)
        db.session.commit()
        skipped = {code: {'reason': 'family_scope_changed'} for code in codes - communities.keys()}
        reason = None
        if skipped:
            reason = 'some_communities_skipped'
        elif sum(map(len, communities.values())) < len(initial):
            reason = 'some_families_skipped'
        return dict(result, updated=updated, processed_communities=len(communities),
                    skipped=bool(reason), reason=reason, skipped_communities=skipped)


def main():
    parser = argparse.ArgumentParser(description='Sync weather data.')
    parser.add_argument('--csv', dest='csv_path', help='CSV path for backfill')
    parser.add_argument('--backfill', action='store_true', help='Import historical CSV data')
    parser.add_argument('--daily', action='store_true', help='Sync daily weather from API')
    parser.add_argument('--action-daily', action='store_true', help='Sync daily heat action status')
    parser.add_argument('--date', dest='date_value', help='仅接受都昌当地今天的日期（YYYY-MM-DD）')
    parser.add_argument('--location', dest='location', help='Location label override')
    parser.add_argument('--community', dest='community', help='Community code override')
    parser.add_argument('--overwrite', action='store_true', help='Overwrite existing rows')
    parser.add_argument('--start-date', dest='start_date', help='Start date (YYYY-MM-DD) for CSV import')
    parser.add_argument('--end-date', dest='end_date', help='End date (YYYY-MM-DD) for CSV import')
    args = parser.parse_args()

    if args.backfill:
        result = backfill_weather_from_csv(
            csv_path=args.csv_path,
            location=args.location,
            overwrite=args.overwrite,
            start_date=args.start_date,
            end_date=args.end_date
        )
        print(f"CSV backfill: {result}")

    if args.daily:
        result = sync_daily_weather(
            target_date=args.date_value,
            location=args.location,
            overwrite=args.overwrite
        )
        print(f"Daily sync: {result}")

    if args.action_daily:
        result = sync_action_daily(
            target_date=args.date_value,
            community_code=args.community,
            overwrite=args.overwrite
        )
        print(f"Action daily sync: {result}")

    if not args.backfill and not args.daily and not args.action_daily:
        parser.print_help()


if __name__ == '__main__':
    main()
