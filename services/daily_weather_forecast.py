"""逐日预报的供应商字段、按日期融合和离散度计算。不处理请求、配额或缓存。"""
from statistics import mean, pstdev

from core.weather_values import condition_text, openmeteo_condition
from utils.parsers import parse_finite_number


def _daily_temperatures(maximum, minimum):
    """缺温日保留在请求窗口里，避免后续有效预报的提前期被缩短。"""
    high = parse_finite_number(maximum)
    low = parse_finite_number(minimum)
    average = None
    if high is not None and low is not None and high >= low:
        average = round((high + low) / 2, 2)
    return {
        'temperature_max': high,
        'temperature_min': low,
        'temperature_mean': average,
    }


def normalize_qweather_day(day):
    """将和风天气 daily 条目标准化为统一结构。"""
    return {
        'date': day.get('fxDate', ''),
        **_daily_temperatures(day.get('tempMax'), day.get('tempMin')),
        'condition': condition_text(day.get('textDay')),
        'condition_night': condition_text(day.get('textNight')),
        'humidity': parse_finite_number(day.get('humidity')),
        'wind_dir': day.get('windDirDay', ''),
        'wind_speed': parse_finite_number(day.get('windSpeedDay')),
        'uv_index': day.get('uvIndex', ''),
        'sunrise': day.get('sunrise', ''),
        'sunset': day.get('sunset', ''),
        'precip_probability': parse_finite_number(day.get('pop')),
        'data_source': 'QWeather',
        'is_mock': False,
    }


def normalize_openmeteo_days(daily, days):
    """按天气源原始日期下标配对各列，保留缺少可选列的预报日。"""
    if not isinstance(daily, dict):
        return []

    required = ('time', 'temperature_2m_max', 'temperature_2m_min')
    if not all(isinstance(daily.get(name), list) for name in required):
        return []

    def value(name, index):
        column = daily.get(name)
        return column[index] if isinstance(column, list) and index < len(column) else None

    entries = []
    for idx, date in enumerate(daily['time'][:days]):
        condition = openmeteo_condition(value('weather_code', idx), default='未知')
        entries.append({
            'date': date,
            **_daily_temperatures(value('temperature_2m_max', idx), value('temperature_2m_min', idx)),
            'condition': condition,
            'condition_night': condition,
            'humidity': None,
            'wind_dir': '',
            'wind_speed': None,
            'uv_index': '',
            'sunrise': '',
            'sunset': '',
            'precip_probability': parse_finite_number(value('precipitation_probability_max', idx)),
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
            if isinstance(date, str) and date:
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
            if tmax is not None and tmin is not None and tmax >= tmin:
                ranges.append(max(2.0, tmax - tmin))
        # 旧调用方可以只给日均温。此时仍有均值和分位数，但无法推断两端温度。
        half_range = mean(ranges) / 2 if ranges else None

        predictability_score, predictability_label = _predictability_from_spread(ensemble_std, lead_day=idx)

        merged.append({
            'date': date,
            'forecast_date': date,
            'temperature_max': round(ensemble_mean + half_range, 1) if half_range is not None else None,
            'temperature_min': round(ensemble_mean - half_range, 1) if half_range is not None else None,
            'temperature_ensemble_mean': round(ensemble_mean, 2),
            'temperature_ensemble_p10': round(p10, 2),
            'temperature_ensemble_p50': round(ensemble_mean, 2),
            'temperature_ensemble_p90': round(p90, 2),
            'temperature_ensemble_std': round(ensemble_std, 3),
            'model_count': len(model_means),
            'model_names': list(model_names),
            'predictability_score': predictability_score,
            'predictability_label': predictability_label,
            'condition': condition_text(primary.get('condition')),
            'condition_night': condition_text(primary.get('condition_night')),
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
