"""乡镇七天预报。只接受公开参考点代码，缓存按点分开，查不到时不更换地点。"""
from copy import deepcopy
from datetime import timedelta
from threading import Lock
from time import monotonic

from flask import current_app

from core.hourly_reference_points import POINTS
from core.heat_inputs import parse_stamp
from core.provider_flags import valid_source_flags
from core.time_utils import utcnow
from core.weather import get_weather_fetcher, is_demo_mode
from core.weather_evidence import forecast_provenance


def town_code(value):
    """兼容旧版表单里的公开镇名，不接受地址、姓名、任意经纬度或模糊匹配。"""
    if type(value) is not str:
        return None
    if value in POINTS:
        return value
    return next((p.code for p in POINTS.values() if p.name == value), None)


def resolve_week_scope(point=None, city=None):
    """兼容显式县级查询。未知地点和相互冲突的选择都不回落到默认点。"""
    from services.warning_service import reference_location
    if point is not None and city is not None:
        raise ValueError('ambiguous_location')
    if point is not None:
        if point == 'county':
            return None
        if type(point) is not str or point not in POINTS:
            raise ValueError('invalid_reference')
        return point
    if city is None or city == '':
        return None
    code = town_code(city)
    if code is not None:
        return code
    if not reference_location(city):
        raise ValueError('location_out_of_scope')
    return None


def valid_town_week(code, days, meta, at):
    if type(code) is not str or code not in POINTS or not isinstance(meta, dict):
        return False
    p = POINTS[code]
    return (
        isinstance(days, list) and len(days) == 7
        and meta.get('reference_code') == code and meta.get('location') == p.name
        and forecast_provenance(days, meta, 'Open-Meteo', f'{p.lon},{p.lat}', at)
    )


class _TownWeeks:
    """每个进程最多保留 24 个成功批次。同一点串行核对，失败后短暂退避。"""

    def __init__(self):
        self.locks = {code: Lock() for code in POINTS}
        self.batches = {}
        self.retry = {}

    def read(self, code):
        with self.locks[code]:
            previous = self.batches.get(code)
            if previous and valid_town_week(code, *previous, utcnow()):
                rows, meta = deepcopy(previous)
                return rows, dict(meta, from_cache=True)
            self.batches.pop(code, None)
            if monotonic() < self.retry.get(code, 0):
                return [], {}
            try:
                data = get_weather_fetcher().get_openmeteo_daily_forecast(
                    POINTS[code].name, days=7, reference_code=code,
                )
                if not valid_source_flags(data, 'Open-Meteo') or data.get('success') is not True:
                    raise ValueError('invalid_source')
                rows = data['daily']
                stamp = parse_stamp(data['meta']['update_time'])
                # 缓存期限从实际取得该产品的时间起算，不因读取或重试顺延。
                if not stamp or 'expires_at' in data['meta'] or 'fetched_at' in data['meta']:
                    raise ValueError('invalid_source_clock')
                meta = dict(data['meta'], from_cache=False,
                            fetched_at=stamp.isoformat(), expires_at=(stamp + timedelta(minutes=20)).isoformat())
                if valid_town_week(code, rows, meta, utcnow()):
                    self.batches[code] = deepcopy((rows, meta))
                    self.retry.pop(code, None)
                    return rows, meta
            except Exception:
                current_app.logger.warning('乡镇日预报暂不可用')
            self.retry[code] = monotonic() + 60
            return [], {}


def town_week(code):
    if type(code) is not str or code not in POINTS or is_demo_mode():
        return [], {}
    key = 'duchang_town_weeks'
    if key not in current_app.extensions:
        current_app.extensions.setdefault(key, _TownWeeks())
    return current_app.extensions[key].read(code)
