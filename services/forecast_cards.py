"""仅将已核对的日预报转为展示字段。天气、模型、角色行动各自保留日期和来源。"""
from datetime import date, timedelta
import re

from core.heat_inputs import measurement
from services.weather_alerts import safe_public_text


def forecast_day_labels(day, start_date):
    delta = (day - start_date).days
    if delta == 0:
        return '今', '今天'
    if delta == 1:
        return '明', '明天'
    weekday = '一二三四五六日'[day.weekday()]
    return weekday, f'周{weekday}'


def _clock(text):
    return text if isinstance(text, str) and re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', text) else None


def _display(value):
    # 保留触发线附近的原始小数，34.99°C 不应显示成 35°C。
    return int(value) if value.is_integer() else value


def _dict(value):
    return value if isinstance(value, dict) else {}


def _clinic_details(row, summary):
    """只允许同一批次、相同目标日、授权的实际到报路径进入复核栏。"""
    from services.forecast_service import is_clinic_reviewer
    from core.clinic_counts import VERSION
    visit = _dict(row.get('visits'))
    if (not summary.get('clinical_available') or not is_clinic_reviewer()
            or visit.get('model_version') != VERSION or visit.get('status') != 'review_only'
            or visit.get('clock') != 'received' or visit.get('target') != row.get('date')
            or visit.get('lead') != row.get('lead_day') or visit.get('probability_method') != 'poisson_exact'
            or measurement(visit.get('p_ge_6'), 0, 1) is None
            or measurement(visit.get('point_estimate'), 0, 10000) is None):
        return None
    return {key: visit[key] for key in (
        'decision', 'delay', 'point_estimate', 'p_ge_6', 'threshold', 'prepare',
        'training_days', 'q10', 'q50', 'q90', 'comparison_no_weather',
    )} if all(key in visit for key in (
        'decision', 'delay', 'threshold', 'prepare', 'training_days', 'q10', 'q50', 'q90', 'comparison_no_weather',
    )) else None


def build_forecast_cards(days, health_forecasts, start_date, summary=None):
    """湿度、风力、空气质量或可用模型缺失时仍保留各自独立的预报信号。"""
    from services.forecast_service import weather_signals

    if not isinstance(days, (list, tuple)) or not days or len(days) > 7 or type(start_date) is not date:
        return []
    source = _dict(days[0]).get('data_source')
    if source not in ('QWeather', 'Open-Meteo'):
        return []
    rows = health_forecasts if isinstance(health_forecasts, list) else []
    if len(rows) != len(days) or any(
        _dict(h).get('date') != _dict(d).get('date') or _dict(h).get('source', source) != source
        for h, d in zip(rows, days)
    ):
        rows = []
    cards = []
    for i, entry in enumerate(days):
        entry = _dict(entry)
        day = start_date + timedelta(days=i)
        low = measurement(entry.get('temperature_min'))
        high = measurement(entry.get('temperature_max'))
        if (low is None or high is None or low > high or entry.get('data_source') != source
                or entry.get('date') != day.isoformat() or entry.get('is_mock') is not False
                or entry.get('is_demo', False) is not False or entry.get('is_stale', False) is not False):
            return []
        dow, label = forecast_day_labels(day, start_date)
        health = rows[i] if rows else {}
        composite = _dict(health.get('composite_exposure'))
        score = measurement(composite.get('final_score', composite.get('score')), 0, 100)
        if (composite.get('status', 'ok') != 'ok' or composite.get('pm25_source') in
                ('current_observation_reuse', 'aqi_proxy', 'current_observation_aqi_proxy', 'default_aqi_50')):
            score = None
        components = _dict(composite.get('components')) if score is not None else {}
        tier = ('unknown' if score is None else 'high' if score >= 70 else 'mid' if score >= 45 else 'low')
        condition = entry.get('condition')
        if not isinstance(condition, str) or len(condition) > 32 or not safe_public_text(condition):
            condition = None
        signals, total, prob = weather_signals(entry)
        visits = _clinic_details(health, _dict(summary))
        heat = _dict(health.get('heat_history'))
        cards.append({
            'data_source': source, 'dow': dow, 'date': label, 'full_date': day.isoformat(),
            'horizon_day': f'H{i}', 'temp_high': _display(high), 'temp_low': _display(low),
            'condition': condition or '天气现象待核', 'precip_probability': prob, 'precipitation_mm': total,
            'sunrise': _clock(entry.get('sunrise')), 'sunset': _clock(entry.get('sunset')),
            'uv_index': measurement(entry.get('uv_index'), 0, 30),
            'risk_available': score is not None, 'risk_level': tier, 'risk_score': score,
            'risk_label': {'unknown': '待计算', 'high': '较高', 'mid': '中等', 'low': '较低'}[tier],
            'risk_components': {key: measurement(components.get(key), 0, 100)
                                for key in ('heat', 'cold', 'hot_night', 'variability')},
            'composite_pre_clip_score': measurement(composite.get('pre_clip_score'), 0, 120),
            'composite_synergy_bonus': measurement(composite.get('synergy_bonus'), 0, 100),
            'composite_final_score': score, 'temperature_used': (low + high) / 2,
            'temp_min_used': low, 'temp_max_used': high, 'lag_source': health.get('lag_source'),
            'air_quality_mode': 'unavailable_forecast', 'signals': signals,
            'heat_history': heat if heat.get('status') == 'accl_only' and heat.get('date') == day.isoformat() else None,
            'visits': visits, 'probability_high_visits': 100 * visits['p_ge_6'] if visits else None,
            'predictability_score': None,
        })
    return cards


def build_weather_only_forecast_cards(openmeteo_days, start_date):
    """兼容只需要气象卡的调用。"""
    if not openmeteo_days or any(_dict(entry).get('data_source') != 'Open-Meteo' for entry in openmeteo_days):
        return []
    return build_forecast_cards(openmeteo_days, [], start_date)
