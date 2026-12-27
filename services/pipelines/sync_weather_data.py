# -*- coding: utf-8 -*-
"""Weather data sync pipeline (CSV backfill + daily API update)."""
import argparse
from datetime import date, datetime
from pathlib import Path
import sys

import pandas as pd

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    # 兼容旧定时任务和手工命令从任意目录直接执行脚本。
    sys.path.insert(0, str(ROOT_DIR))

from core.constants import DEFAULT_CITY_LABEL  # noqa: E402
from core.db_models import Pair, WeatherData  # noqa: E402
from core.extensions import db  # noqa: E402
from core.time_utils import today_local  # noqa: E402
from services.care_activity import refresh_community_daily  # noqa: E402
from services.care_guidance import assess_heat_weather, validate_action_weather  # noqa: E402
from services.pipelines.daily_risks import DailyRiskPlan  # noqa: E402
from services.weather_observation import write_daily_observation  # noqa: E402
from services.weather_service import WeatherService  # noqa: E402
from utils.parsers import parse_date  # noqa: E402

CSV_RENAME_MAP = {
    '日期': 'date',
    '2米平均气温 (多源融合)(°C)': 'temperature',
    '2米最高气温 (多源融合)(°C)': 'temperature_max',
    '2米最低气温 (多源融合)(°C)': 'temperature_min',
    '2米平均相对湿度 (多源融合)(%)': 'humidity',
    '10米平均风速 (多源融合)(m/s)': 'wind_speed'
}

DEFAULT_CSV_PATH = ROOT_DIR / 'data' / 'raw' / '逐日数据.csv'


def _pipeline_app(app=None):
    if app is not None:
        return app
    from core.app import create_app

    return create_app(register_blueprints=False)


def _normalize_location(location, app):
    default_city = app.config.get('DEFAULT_CITY', DEFAULT_CITY_LABEL) or DEFAULT_CITY_LABEL
    return location or default_city


def _parse_date(value, option):
    """仅省略参数时返回空值；显式输入按日历日校验。"""
    if value is None:
        return None
    # pandas.NaT 也继承 datetime，但不表示有效的日历日期。
    if isinstance(value, date) and value is not pd.NaT:
        return value.date() if isinstance(value, datetime) else value
    parsed = parse_date(value) if isinstance(value, str) else None
    if parsed is None:
        raise ValueError(f'{option} 必须是有效日期（YYYY-MM-DD）')
    return parsed


def _cli_date(value):
    try:
        return _parse_date(value, '参数值')
    except ValueError as exc:
        # argparse 仅对专用异常使用此消息，普通 ValueError 会回显原始输入。
        raise argparse.ArgumentTypeError(str(exc)) from None


def _date_bounds(start_date, end_date):
    start = _parse_date(start_date, '--start-date')
    end = _parse_date(end_date, '--end-date')
    if start is not None and end is not None and start > end:
        raise ValueError('--start-date 起始日期不能晚于 --end-date 结束日期')
    return start, end


def backfill_weather_from_csv(
    csv_path=None, location=None, overwrite=False, start_date=None, end_date=None, *, app=None,
):
    start_date, end_date = _date_bounds(start_date, end_date)
    app = _pipeline_app(app)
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

    # 日期全部无效时 pandas 可保留空的 datetime64 列，不能与日历日直接比较。
    if not df.empty:
        if start_date is not None:
            df = df[df['date'] >= start_date]
        if end_date is not None:
            df = df[df['date'] <= end_date]

    df = df.drop_duplicates(subset=['date'])
    location = _normalize_location(location, app)
    result = {'location': location, 'rows': len(df), 'created': 0, 'updated': 0, 'skipped': 0}
    if df.empty:
        return result

    for col in ('temperature', 'temperature_max', 'temperature_min', 'humidity', 'wind_speed'):
        df[col] = pd.to_numeric(df[col], errors='coerce')

    with app.app_context():
        dates = df['date'].tolist()
        existing = WeatherData.query.filter(
            WeatherData.location == location,
            WeatherData.date.in_(dates)
        ).all()
        existing_map = {item.date: item for item in existing}

        for row in df.itertuples(index=False):
            record = existing_map.get(row.date)
            if record and not overwrite:
                result['skipped'] += 1
                continue
            if record is None:
                record = WeatherData(date=row.date, location=location)
                db.session.add(record)
                result['created'] += 1
            else:
                result['updated'] += 1

            record.temperature = row.temperature
            record.temperature_max = row.temperature_max
            record.temperature_min = row.temperature_min
            record.humidity = row.humidity
            record.wind_speed = row.wind_speed

        db.session.commit()
        return result


def sync_daily_weather(target_date=None, location=None, overwrite=True, *, app=None):
    target_date = _parse_date(target_date, '--date')
    app = _pipeline_app(app)
    with app.app_context():
        target_date = target_date or today_local()
        location = _normalize_location(location, app)
        weather_service = WeatherService()
        weather_data = weather_service.get_current_weather(location)
        validation = validate_action_weather(weather_data)
        if not validation['valid']:
            return {
                'location': location,
                'date': target_date,
                'updated': False,
                'skipped': True,
                'reason': validation['reason'],
                'weather_source': validation['weather_source'],
                'missing_fields': validation['missing_fields'],
            }

        if not write_daily_observation(location, target_date, weather_data, overwrite=overwrite):
            return {
                'location': location,
                'date': target_date,
                'updated': False,
                'skipped': True,
                'reason': 'existing_record',
                'weather_source': validation['weather_source'],
                'missing_fields': [],
            }
        db.session.commit()
        return {
            'location': location,
            'date': target_date,
            'updated': True,
            'skipped': False,
            'reason': None,
            'weather_source': validation['weather_source'],
            'missing_fields': [],
        }


def sync_action_daily(target_date=None, community_code=None, overwrite=False, *, app=None):
    """Sync daily heat action status for all active pairs."""
    target_date = _parse_date(target_date, '--date')
    app = _pipeline_app(app)
    with app.app_context():
        target_date = target_date or today_local()
        query = db.session.query(Pair.id, Pair.community_code).filter(Pair.status == 'active')
        if community_code:
            query = query.filter(Pair.community_code == community_code)
        communities = {}
        for pair_id, code in query:
            communities.setdefault(code, []).append(pair_id)
        if not communities:
            return {
                'date': target_date,
                'updated': 0,
                'communities': 0,
                'processed_communities': 0,
                'skipped': True,
                'reason': 'no_active_pairs',
                'skipped_communities': {},
            }

        weather_service = WeatherService()

        # 观测随该社区的天气一起写；下一社区拉取期间提交的新实况不会被补写的旧值覆盖。
        prepared = {}
        skipped_communities = {}
        for code in communities:
            weather_data = weather_service.get_current_weather(code)
            validation = validate_action_weather(weather_data)
            if not validation['valid']:
                skipped_communities[code] = {
                    'reason': validation['reason'],
                    'weather_source': validation['weather_source'],
                    'missing_fields': validation['missing_fields'],
                }
                continue

            _, risk_level = assess_heat_weather(code, weather_data, target_date=target_date)
            if not risk_level:
                skipped_communities[code] = {
                    'reason': 'risk_unavailable',
                    'weather_source': validation['weather_source'],
                    'missing_fields': [],
                }
                continue
            write_daily_observation(code, target_date, weather_data)
            prepared[code] = DailyRiskPlan(
                communities[code], day=target_date, community=code, risk_level=risk_level, overwrite=overwrite,
            )

        updated = sum(plan.apply() for plan in prepared.values())
        db.session.commit()

        for code in prepared:
            refresh_community_daily(code, target_date, member_ids=set(communities[code]), commit=False)

        db.session.commit()
        skipped = bool(skipped_communities)
        if skipped and not prepared:
            reason = 'weather_unavailable_for_all_communities'
        elif skipped:
            reason = 'some_communities_skipped'
        else:
            reason = None
        return {
            'date': target_date,
            'updated': updated,
            'communities': len(communities),
            'processed_communities': len(prepared),
            'skipped': skipped,
            'reason': reason,
            'skipped_communities': skipped_communities,
        }


def main():
    parser = argparse.ArgumentParser(description='Sync weather data.')
    parser.add_argument('--csv', dest='csv_path', help='CSV path for backfill')
    parser.add_argument('--backfill', action='store_true', help='Import historical CSV data')
    parser.add_argument('--daily', action='store_true', help='Sync daily weather from API')
    parser.add_argument('--action-daily', action='store_true', help='Sync daily heat action status')
    parser.add_argument('--date', dest='date_value', type=_cli_date, help='Target date (YYYY-MM-DD) for daily sync')
    parser.add_argument('--location', dest='location', help='Location label override')
    parser.add_argument('--community', dest='community', help='Community code override')
    parser.add_argument('--overwrite', action='store_true', help='Overwrite existing rows')
    parser.add_argument('--start-date', dest='start_date', type=_cli_date, help='Start date (YYYY-MM-DD) for CSV import')
    parser.add_argument('--end-date', dest='end_date', type=_cli_date, help='End date (YYYY-MM-DD) for CSV import')
    args = parser.parse_args()
    # 单项日期已按出现顺序校验，组合任务先核对最后生效的起止范围。
    target_date = args.date_value
    try:
        start_date, end_date = _date_bounds(args.start_date, args.end_date)
    except ValueError as exc:
        parser.error(str(exc))

    if not (args.backfill or args.daily or args.action_daily):
        parser.print_help()
        return

    app = _pipeline_app()
    if args.backfill:
        result = backfill_weather_from_csv(
            csv_path=args.csv_path,
            location=args.location,
            overwrite=args.overwrite,
            start_date=start_date,
            end_date=end_date,
            app=app,
        )
        print(f"CSV backfill: {result}")

    if args.daily and args.action_daily and target_date is None:
        # 从第一项实况任务开始固定归档日，跨过午夜仍使用同一天。
        with app.app_context():
            target_date = today_local()
    if args.daily:
        result = sync_daily_weather(
            target_date=target_date,
            location=args.location,
            overwrite=args.overwrite,
            app=app,
        )
        print(f"Daily sync: {result}")

    if args.action_daily:
        result = sync_action_daily(
            target_date=target_date,
            community_code=args.community,
            overwrite=args.overwrite,
            app=app,
        )
        print(f"Action daily sync: {result}")


if __name__ == '__main__':
    main()
