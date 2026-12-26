# -*- coding: utf-8 -*-
"""Sync minute-level weather cache for all locations."""
import argparse
import json
import logging
import os
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    # 兼容旧定时任务和手工命令从任意目录直接执行脚本。
    sys.path.insert(0, str(ROOT_DIR))

from core.constants import DEFAULT_CITY_LABEL  # noqa: E402
from core.db_models import WeatherCache  # noqa: E402
from core.extensions import db  # noqa: E402
from core.weather import normalize_location_name  # noqa: E402
from core.time_utils import today_local, utcnow  # noqa: E402
from services.pipelines.weather_observation import write_daily_observation  # noqa: E402
from services.weather_service import WeatherService  # noqa: E402

logger = logging.getLogger(__name__)


def _dedupe_locations(locations):
    seen = set()
    for loc in locations:
        if not loc:
            continue
        normalized = normalize_location_name(loc)
        if normalized in seen:
            continue
        seen.add(normalized)
        yield normalized


def _upsert_cache(location, weather_data, fetched_at):
    payload = json.dumps(weather_data, ensure_ascii=False)
    cache = WeatherCache.query.filter_by(location=location).first()
    if cache:
        cache.payload = payload
        cache.fetched_at = fetched_at
        cache.is_mock = bool(weather_data.get('is_mock'))
        return cache
    cache = WeatherCache(
        location=location,
        fetched_at=fetched_at,
        payload=payload,
        is_mock=bool(weather_data.get('is_mock'))
    )
    db.session.add(cache)
    return cache


def _resolve_locations(locations):
    if locations:
        return locations
    env_locations = os.getenv('WEATHER_SYNC_LOCATIONS', '').strip()
    if env_locations:
        return [item.strip() for item in env_locations.split(',') if item.strip()]
    # 后台默认只预热都昌县。村庄与页面选项共享县级缓存，禁止把 UI 选项批量当成 API 任务。
    return [DEFAULT_CITY_LABEL]


def sync_weather_cache(locations=None, update_daily=True, *, app=None):
    if app is None:
        from core.app import create_app

        app = create_app(register_blueprints=False)
    with app.app_context():
        locations = list(_dedupe_locations(_resolve_locations(locations)))
        if not locations:
            locations = list(_dedupe_locations([DEFAULT_CITY_LABEL]))

        weather_service = WeatherService()
        fetched_at = utcnow()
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
                _upsert_cache(location, weather_data, fetched_at)
                if update_daily:
                    write_daily_observation(location, target_date, weather_data)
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
