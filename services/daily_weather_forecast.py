"""逐日预报的供应商字段、按日期融合和离散度计算。不处理请求、配额或缓存。"""
from statistics import mean, pstdev

from core.weather_values import openmeteo_condition
from utils.parsers import parse_finite_number


def normalize_qweather_day(day):
    """将和风天气 daily 条目标准化为统一结构"""
    tmax = parse_finite_number(day.get('tempMax'))
    tmin = parse_finite_number(day.get('tempMin'))
    humidity = parse_finite_number(day.get('humidity'))
    temperature_mean = round((tmax + tmin) / 2, 2) if tmax is not None and tmin is not None else None
    return {
        'date': day.get('fxDate', ''),
        'temperature_max': tmax,
        'temperature_min': tmin,
        'temperature_mean': temperature_mean,
        'condition': day.get('textDay', '晴'),
        'condition_night': day.get('textNight', '晴'),
        'humidity': humidity,
        'wind_dir': day.get('windDirDay', ''),
        'wind_speed': parse_finite_number(day.get('windSpeedDay'), 3.0),
        'uv_index': day.get('uvIndex', ''),
        'sunrise': day.get('sunrise', ''),
        'sunset': day.get('sunset', ''),
        'precip_probability': parse_finite_number(day.get('pop')),
        'data_source': 'QWeather',
        'is_mock': False,
    }


def normalize_openmeteo_days(daily, days):
    """按天气源原始日期下标配对各列，保留缺少可选列的预报日。"""
    dates = daily.get('time') or []
    tmax_list = daily.get('temperature_2m_max') or []
    tmin_list = daily.get('temperature_2m_min') or []
    pop_list = daily.get('precipitation_probability_max') or []
    code_list = daily.get('weather_code') or []

    entries = []
    max_len = min(days, len(dates), len(tmax_list), len(tmin_list))
    for idx in range(max_len):
        tmax = parse_finite_number(tmax_list[idx], 25.0)
        tmin = parse_finite_number(tmin_list[idx], 15.0)
        condition = openmeteo_condition(code_list[idx] if idx < len(code_list) else None)
        entries.append({
            'date': dates[idx],
            'temperature_max': tmax,
            'temperature_min': tmin,
            'temperature_mean': round((tmax + tmin) / 2, 2),
            'condition': condition,
            'condition_night': condition,
            'humidity': None,
            'wind_dir': '',
            'wind_speed': None,
            'uv_index': '',
            'sunrise': '',
            'sunset': '',
            'precip_probability': parse_finite_number(pop_list[idx] if idx < len(pop_list) else None),
            'data_source': 'Open-Meteo',
            'is_mock': False,
        })
    return entries


def _predictability_from_spread(spread, lead_day):
    """
    基于多模型离散度 + 提前期估计可预报性（0-100）。
    spread 越大，lead_day 越远，可预报性越低。
    """
    # 调用方始终传入非负的总体标准差和从 1 开始的预报日序号。
    day_penalty = (lead_day - 1) * 3.0
    score = max(5.0, min(99.0, 100.0 - spread * 16.0 - day_penalty))
    if score >= 75:
        label = '高'
    elif score >= 50:
        label = '中'
    else:
        label = '低'
    return round(score, 1), label


def merge_daily_forecasts(qweather_forecast, openmeteo_forecast, days=7):
    """融合多模型日预报，并给出概率化统计指标。"""
    by_date: dict[str, dict[str, dict]] = {}
    # 按优先级插入供应商，同源同日以后出现的条目为准。
    for provider, entries in (('QWeather', qweather_forecast), ('Open-Meteo', openmeteo_forecast)):
        for item in entries or ():
            date = item.get('date') or item.get('forecast_date')
            if date:
                by_date.setdefault(date, {})[provider] = item

    merged = []
    for idx, date in enumerate(sorted(by_date)[:days], start=1):
        # 名称、均温、温差和说明都来自同一组有效成员。
        members = []
        for name, entry in by_date[date].items():
            value = parse_finite_number(entry.get('temperature_mean'))
            if value is not None:
                members.append((name, entry, value))
        if not members:
            continue
        model_names, sources, model_means = zip(*members)
        primary = sources[0]

        ensemble_mean = mean(model_means)
        ensemble_std = pstdev(model_means) if len(model_means) > 1 else 0.0
        p10 = ensemble_mean - 1.2816 * ensemble_std
        p90 = ensemble_mean + 1.2816 * ensemble_std

        # 对昼夜温差做平均，以便保留 max/min 兼容字段
        ranges = []
        for src in sources:
            tmax = parse_finite_number(src.get('temperature_max'))
            tmin = parse_finite_number(src.get('temperature_min'))
            if tmax is not None and tmin is not None:
                ranges.append(max(2.0, tmax - tmin))
        diurnal_range = mean(ranges) if ranges else 8.0
        tmax_ens = ensemble_mean + diurnal_range / 2
        tmin_ens = ensemble_mean - diurnal_range / 2

        predictability_score, predictability_label = _predictability_from_spread(ensemble_std, lead_day=idx)

        merged.append({
            'date': date,
            'forecast_date': date,
            'temperature_max': round(tmax_ens, 1),
            'temperature_min': round(tmin_ens, 1),
            'temperature_ensemble_mean': round(ensemble_mean, 2),
            'temperature_ensemble_p10': round(p10, 2),
            'temperature_ensemble_p50': round(ensemble_mean, 2),
            'temperature_ensemble_p90': round(p90, 2),
            'temperature_ensemble_std': round(ensemble_std, 3),
            'model_count': len(model_means),
            'model_names': list(model_names),
            'predictability_score': predictability_score,
            'predictability_label': predictability_label,
            'condition': primary.get('condition', '多云'),
            'condition_night': primary.get('condition_night', '多云'),
            'humidity': primary.get('humidity'),
            'wind_dir': primary.get('wind_dir', ''),
            'wind_speed': primary.get('wind_speed'),
            'uv_index': primary.get('uv_index', ''),
            'sunrise': primary.get('sunrise', ''),
            'sunset': primary.get('sunset', ''),
            'precip_probability': primary.get('precip_probability'),
            'data_source': '+'.join(model_names),
            'is_mock': False,
        })
    return merged
