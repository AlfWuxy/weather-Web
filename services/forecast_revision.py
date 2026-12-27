"""网站和家庭提醒共用的当日预报取舍。实况本身不参与版本竞争。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from core.heat_inputs import LOCAL, parse_stamp
from services.alert_temperature import verified_daily, verified_forecast
from services.weather_alerts import parse_alert_time


@dataclass(frozen=True)
class DailyDecision:
    daily: tuple[float, float, datetime] | None
    source: str | None
    days: int
    revision: bool = False
    conflict: bool = False
    superseded_first: bool = False


def at_weather_read(weather, now):
    """先冻结取回时可见的字段，防止查询和排队等待把未来报文变成有效记录。"""
    if not isinstance(weather, dict):
        return None
    received = parse_stamp(weather.get("fetched_at", now))
    if not received or received > now:
        return None
    result = dict(weather)
    for key in ("observed_at", "temperature_range_updated_at", "air_observed_at"):
        stamp = parse_stamp(result.get(key))
        if stamp and stamp > received:
            result[key] = None
    if result.get("temperature_range_date") != now.astimezone(LOCAL).date().isoformat():
        result.pop("temperature_range_updated_at", None)
    return result


def resolve_daily(weather, forecast, point, now, *, source="QWeather", allow_model=False, previous=None):
    """分别核验随实况附带的日极值和独立预报。过期复核不得让已被订正的版本重新生效。"""
    attached = verified_daily(weather, point, now, allow_model=allow_model)
    attached_source = weather["data_source"] if attached else None
    rows, meta = forecast or ([], {})
    pairs = verified_forecast(rows, meta, point, now, limit=7, source=source) if source else []
    if previous:
        # 同一批次排队或计算期间只允许撤下已失效信息。新一轮查询另作判断。
        if not previous.days:
            pairs = []
        if previous.conflict:
            return DailyDecision(None, None, len(pairs), conflict=True)
        if previous.superseded_first:
            return DailyDecision(attached, attached_source, len(pairs), revision=True, superseded_first=True)
        if previous.revision and not pairs:
            return DailyDecision(None, None, 0, revision=True)
    if not pairs:
        return DailyDecision(attached, attached_source, 0)
    issued = parse_alert_time(meta["update_time"])
    batch = (*pairs[0], issued)
    # 跨产品不比较时间。Open-Meteo 仅有抓取时间，无法证明新旧版关系。
    if not attached or source != attached_source or source != "QWeather":
        return DailyDecision(batch, source, len(pairs))
    changed = attached[:2] != pairs[0]
    if issued == attached[2] and changed:
        return DailyDecision(None, None, len(pairs), conflict=True)
    if issued < attached[2]:
        return DailyDecision(attached, source, len(pairs), revision=changed, superseded_first=changed)
    return DailyDecision(batch, source, len(pairs), revision=changed)
