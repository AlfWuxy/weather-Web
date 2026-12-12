# -*- coding: utf-8 -*-
"""家庭页面使用核实后的县级气温。旧评分仅保留为研究对照。"""
from datetime import datetime, timedelta
import math

from flask import current_app

from core.constants import DEFAULT_CITY_LABEL
from core.heat_inputs import DAILY_LIMIT, LOCAL, measurement, parse_stamp, trusted
from core.hourly_reference import county_point
from core.time_utils import utcnow
from utils.parsers import parse_float


def score_level(score):
    """按分值映射页面展示等级。"""
    if score >= 70:
        return '高风险'
    if score >= 45:
        return '中等风险'
    return '低风险'


def level_bucket(score):
    """按分值映射条形图样式。"""
    if score >= 70:
        return 'high'
    if score >= 45:
        return 'mid'
    return 'low'


def forecast_date(value):
    """解析和风日期字段。"""
    try:
        return datetime.strptime(str(value), '%Y-%m-%d').date()
    except Exception:
        return None


def forecast_temp(value):
    """把温度转换成页面展示值，保留必要的小数。"""
    parsed = parse_float(value)
    if parsed is None or not math.isfinite(parsed):
        return None
    if float(parsed).is_integer():
        return int(parsed)
    return round(parsed, 1)


def forecast_day_labels(day, start_date):
    """生成卡片用的“今/明/周几”标签。"""
    delta = (day - start_date).days
    if delta == 0:
        return '今', '今天'
    if delta == 1:
        return '明', '明天'
    weekday = ['一', '二', '三', '四', '五', '六', '日'][day.weekday()]
    return weekday, f'周{weekday}'


# 只发布已知的天气词，不把预报旁路中的任意字符串带入网页或接口。
_CONDITIONS = frozenset("""
晴 多云 少云 晴间多云 阴 阵雨 强阵雨 雷阵雨 强雷阵雨 雷阵雨伴有冰雹 小雨 中雨 大雨 暴雨 大暴雨 特大暴雨
毛毛雨/细雨 冻雨 小到中雨 中到大雨 大到暴雨 暴雨到大暴雨 大暴雨到特大暴雨 雨 小雪 中雪 大雪 暴雪 雨夹雪
雨雪天气 阵雨夹雪 阵雪 小到中雪 中到大雪 大到暴雪 雪 薄雾 雾 霾 扬沙 浮尘 沙尘暴 强沙尘暴 浓雾 强浓雾
中度霾 重度霾 严重霾 大雾 特强浓雾
""".split())


def _week_point():
    """沿用小时参考点的区域约束，仍须与来源返回的原始点位标识相同。"""
    canonical = current_app.config.get('QWEATHER_CANONICAL_LOCATION')
    default = current_app.config.get('DEFAULT_LOCATION')
    if county_point(canonical, default) is None:
        return None
    return canonical or default


def _week_expiry(meta, entries, issued, now):
    """当前日、上游和各条资料须同时有效。七日卡和图表共用最早到期时刻。"""
    local_now = now.astimezone(LOCAL)
    midnight = (local_now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    deadline = min(midnight, issued + DAILY_LIMIT)
    for item in (meta, *entries):
        if not isinstance(item, dict):
            return None
        if 'expires_at' in item:
            expiry = parse_stamp(item['expires_at'])
            if not expiry or expiry <= now:
                return None
            deadline = min(deadline, expiry)
    # 兼容仅含上游发布时间的旧批次。出现缓存凭据时必须成对核对，不能从打开页面时续期。
    if 'cache_fetched_at_utc' not in meta and 'cache_valid_until_utc' not in meta:
        return deadline
    fetched = parse_stamp(meta.get('cache_fetched_at_utc'))
    expires = parse_stamp(meta.get('cache_valid_until_utc'))
    ttl = measurement(current_app.config.get('FORECAST_CACHE_TTL_MINUTES', 20), 0, 1440)
    if (not fetched or not expires or not ttl or not issued <= fetched <= now < expires
            or fetched.astimezone(LOCAL).date() != local_now.date()):
        return None
    return min(deadline, expires, fetched + timedelta(minutes=min(ttl, 120)))


def _same_week(item, issued, point):
    if (not trusted(item) or item.get('error') or item.get('success', True) is not True
            or any(k in item for k in ('receipt', 'fetched_at_utc', 'valid_until_utc', 'issued_at_utc'))
            or item.get('stale', False) is not False or item.get('temperature_estimated', False) is not False
            or item.get('temperature_unit', '°C') not in ('C', '°C', 'celsius')
            or item.get('unit', 'm') not in ('m', 'metric')
            or ('updateTime' in item and parse_stamp(item['updateTime']) != issued)
            or item.get('location', DEFAULT_CITY_LABEL) != DEFAULT_CITY_LABEL
            or item.get('location_code', point) != point
            or parse_stamp(item.get('update_time')) != issued):
        return False
    return True


def load_weather_week(fetch, start_date):
    """县内共用同一参考点。页面切换家庭或位置时无需向气象服务传递住址。"""
    try:
        if _week_point() is None:
            return [], False
        entries, cached, meta = fetch(DEFAULT_CITY_LABEL, days=7)
        return verified_weather_week(entries, meta, start_date), cached is True
    except (ValueError, TypeError, RuntimeError, OverflowError, OSError):
        return [], False


def verified_weather_week(entries, meta, start_date):
    """只从县级同批逐日预报生成天气卡。实况和空气资料没有未来七天的效力。"""
    now = utcnow()
    if (not isinstance(entries, list) or len(entries) != 7 or not isinstance(meta, dict)
            or start_date != now.astimezone(LOCAL).date() or meta.get('source') != 'QWeather'
            or meta.get('location') != DEFAULT_CITY_LABEL):
        return []
    point = _week_point()
    issued = parse_stamp(meta.get('update_time'))
    if (point is None or meta.get('location_code') != point or not issued
            or not timedelta(0) <= now - issued < DAILY_LIMIT
            or not _same_week(meta, issued, point)):
        return []
    expires = _week_expiry(meta, entries, issued, now)
    if not expires or now >= expires:
        return []
    threshold = 35
    cards = []
    for offset, entry in enumerate(entries):
        day = start_date + timedelta(days=offset)
        if (not _same_week(entry, issued, point) or entry.get('data_source') != 'QWeather'
                or entry.get('is_mock') is not False or 'cache_fetched_at_utc' in entry
                or 'cache_valid_until_utc' in entry or entry.get('date') != day.isoformat()
                or any(entry.get(key, day.isoformat()) != day.isoformat() for key in ('forecast_date', 'fxDate'))):
            return []
        low, high, mean = (
            measurement(entry.get(field), -65, 65)
            for field in ('temperature_min', 'temperature_max', 'temperature_mean')
        )
        humidity = measurement(entry.get('humidity'), 0, 100)
        if (None in (low, high, mean, humidity) or not low <= mean <= high
                or mean != round((low + high) / 2, 2)
                or measurement(entry.get('tempMax', high), -65, 65) != high
                or measurement(entry.get('tempMin', low), -65, 65) != low):
            return []
        # 保留原值判断是否达线，不能把 34.99 先显示成 35 再判断。
        dow, label = forecast_day_labels(day, start_date)
        condition = entry.get('condition')
        cards.append({
            'full_date': day.isoformat(), 'date': label, 'dow': dow,
            'temp_high': int(high) if high.is_integer() else high,
            'temp_low': int(low) if low.is_integer() else low,
            'temp_mean': mean, 'humidity': humidity,
            'condition': condition if isinstance(condition, str) and condition in _CONDITIONS else '天气现象待核实',
            'heat_threshold': threshold, 'heat': high >= threshold,
            'cold': low <= 5, 'issued_at': issued.astimezone(LOCAL).isoformat(),
            'checked_at': now.astimezone(LOCAL).isoformat(timespec='milliseconds'),
            'expires_at': expires.astimezone(LOCAL).isoformat(timespec='milliseconds'),
        })
    return cards


def build_forecast_cards(qweather_days, health_forecasts, start_date):
    """旧研究数据的复核入口。面向家庭的页面只使用 verified_weather_week。"""
    entries = list(qweather_days or [])
    for entry in entries:
        if not isinstance(entry, dict):
            return []
        for field in ('temperature_max', 'temperature_min', 'humidity'):
            value = parse_float(entry.get(field))
            if value is None or not math.isfinite(value):
                return []

    health_by_date = {
        item.get('date'): item
        for item in (health_forecasts or [])
        if isinstance(item, dict) and item.get('date')
    }
    cards = []
    for entry in entries:
        day = forecast_date(entry.get('date') or entry.get('forecast_date'))
        if not day:
            continue
        dow, date_label = forecast_day_labels(day, start_date)
        health = health_by_date.get(day.strftime('%Y-%m-%d'), {})
        composite = health.get('composite_exposure') or {}
        components = composite.get('components') or {}
        composite_inputs = composite.get('inputs') or {}
        temperature_input = composite_inputs.get('temperature') or {}
        temp_min_input = composite_inputs.get('temp_min') or {}
        humidity_input = composite_inputs.get('humidity') or {}
        pm25_input = composite_inputs.get('pm25') or {}
        visits = health.get('visits') or {}
        predictability = health.get('predictability') or {}
        predictability_inputs = predictability.get('inputs') or {}
        score = parse_float(composite.get('final_score'))
        if score is None:
            score = parse_float(composite.get('score'))
        risk_available = score is not None
        if risk_available:
            score = max(0, min(100, int(round(score))))
        cards.append({
            'dow': dow,
            'date': date_label,
            'full_date': day.strftime('%Y-%m-%d'),
            'temp_high': forecast_temp(entry.get('temperature_max')),
            'temp_low': forecast_temp(entry.get('temperature_min')),
            'condition': entry.get('condition') or entry.get('condition_night') or '未知',
            'risk_level': level_bucket(score) if risk_available else 'unknown',
            'risk_score': score,
            'risk_label': score_level(score) if risk_available else '待计算',
            'risk_available': risk_available,
            'risk_components': {
                'heat': parse_float(components.get('heat')),
                'pm25': parse_float(components.get('pm25')),
                'humidity': parse_float(components.get('humidity')),
                'hot_night': parse_float(components.get('hot_night')),
            },
            'composite_pre_clip_score': parse_float(composite.get('pre_clip_score')),
            'composite_final_score': parse_float(composite.get('final_score', composite.get('score'))),
            'composite_synergy_bonus': parse_float(composite.get('synergy_bonus')),
            'temperature_used': parse_float(temperature_input.get('used_value')),
            'temperature_imputed': temperature_input.get('imputed'),
            'temp_min_used': parse_float(temp_min_input.get('used_value')),
            'temp_min_imputed': temp_min_input.get('imputed'),
            'temp_min_source': temp_min_input.get('source'),
            'humidity_used': parse_float(humidity_input.get('used_value')),
            'humidity_imputed': humidity_input.get('imputed'),
            'humidity_source': humidity_input.get('source'),
            'pm25_used': parse_float(pm25_input.get('used_value')),
            'pm25_imputed': pm25_input.get('imputed'),
            'pm25_source': composite.get('pm25_source') or pm25_input.get('source'),
            'pm25_detail_source': pm25_input.get('detail_source'),
            'pm25_aqi_used': parse_float(pm25_input.get('aqi_used')),
            'pm25_proxy': parse_float(composite.get('pm25_proxy')),
            'probability_high_visits': parse_float(health.get('probability_high_visits')),
            'visit_point_estimate': parse_float(visits.get('point_estimate')),
            'visit_raw_point_estimate': parse_float(visits.get('raw_point_estimate')),
            'visit_rr': parse_float(visits.get('rr')),
            'visit_baseline': parse_float(visits.get('baseline')),
            'visit_dow_factor': parse_float(visits.get('dow_factor')),
            'visit_threshold_p90': parse_float(visits.get('visit_threshold_p90')),
            'visit_std_estimate': parse_float(visits.get('std_estimate')),
            'visit_probability_method': visits.get('probability_method'),
            'visit_guardrail_cap': parse_float(visits.get('guardrail_cap')),
            'visit_guardrail_applied': visits.get('guardrail_applied'),
            'predictability_score': parse_float(predictability.get('score')),
            'predictability_label': predictability.get('label'),
            'predictability_branch': predictability.get('branch'),
            'predictability_raw_score': parse_float(predictability.get('raw_score')),
            'predictability_external_score': parse_float(predictability_inputs.get('external_score')),
            'predictability_lead_day': predictability_inputs.get('lead_day'),
            'predictability_model_spread': parse_float(predictability_inputs.get('model_spread')),
            'predictability_model_count': predictability_inputs.get('model_count'),
            'predictability_lead_penalty': parse_float(predictability_inputs.get('lead_penalty')),
            'predictability_model_bonus': parse_float(predictability_inputs.get('model_bonus')),
        })
    return cards
