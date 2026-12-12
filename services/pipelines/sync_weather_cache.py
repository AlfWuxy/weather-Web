# -*- coding: utf-8 -*-
"""Sync minute-level weather cache for all locations."""
import argparse
import logging
import os
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    # 兼容旧定时任务和手工命令从任意目录直接执行脚本。
    sys.path.insert(0, str(ROOT_DIR))

from core.app import create_app  # noqa: E402
from core.constants import DEFAULT_CITY_LABEL  # noqa: E402
from core.db_models import WeatherData  # noqa: E402
from core.extensions import db  # noqa: E402
from core.heat_inputs import checked_weather  # noqa: E402
from core.weather import _weather_cache_location, merge_weather_cache, set_weather_values  # noqa: E402
from core.time_utils import today_local  # noqa: E402
from services.weather_service import WeatherService  # noqa: E402

logger = logging.getLogger(__name__)
app = create_app(register_blueprints=False)


def _dedupe_locations(locations):
    seen = set()
    for loc in locations:
        if not loc:
            continue
        normalized = _weather_cache_location(loc)
        if normalized in seen:
            continue
        seen.add(normalized)
        yield normalized


def _upsert_daily(location, weather_data, target_date, service):
    record = WeatherData.query.filter_by(date=target_date, location=location).first()
    if record is None:
        record = WeatherData(date=target_date, location=location)
        db.session.add(record)

    set_weather_values(record, weather_data, service)
    return record


def _resolve_locations(locations):
    if locations:
        return locations
    env_locations = os.getenv('WEATHER_SYNC_LOCATIONS', '').strip()
    if env_locations:
        return [item.strip() for item in env_locations.split(',') if item.strip()]
    # 后台默认只预热都昌县。村庄与页面选项共享县级缓存，禁止把 UI 选项批量当成 API 任务。
    return [DEFAULT_CITY_LABEL]


def sync_weather_cache(locations=None, update_daily=True):
    with app.app_context():
        locations = list(_dedupe_locations(_resolve_locations(locations)))
        if not locations:
            locations = list(_dedupe_locations([DEFAULT_CITY_LABEL]))

        weather_service = WeatherService()
        target_date = today_local()
        updated = 0

        for location in locations:
            try:
                weather_data = weather_service.get_current_weather(location)
            except Exception as exc:
                logger.exception("Weather sync failed for %s: %s", location, exc)
                db.session.rollback()
                continue
            if not weather_data:
                logger.warning("No weather data returned for %s", location)
                continue
            try:
                weather_data = merge_weather_cache(location, weather_data, publish=True)
                clean = checked_weather(weather_data, target_date)
                if update_daily and clean is not None:
                    _upsert_daily(location, clean, target_date, weather_service)
                db.session.commit()
            except Exception as exc:
                logger.exception("Weather cache upsert failed for %s: %s", location, exc)
                db.session.rollback()
                continue
            updated += 1
        return {
            'locations': len(locations),
            'updated': updated,
            'update_daily': update_daily
        }


def main():
    parser = argparse.ArgumentParser(description='Sync minute-level weather cache.')
    parser.add_argument('--location', action='append', dest='locations', help='Location label override')
    parser.add_argument('--no-daily', action='store_true', help='Skip WeatherData daily upsert')
    args = parser.parse_args()

    result = sync_weather_cache(
        locations=args.locations,
        update_daily=not args.no_daily
    )
    print(f"Cache sync: {result}")


if __name__ == '__main__':
    main()
