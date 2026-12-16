"""病例与天气暴露的历史、热力、滞后和社区对比页面。"""
import math
from datetime import timedelta

from flask import current_app, render_template, request

from core.auth import admin_page_required
from core.constants import DEFAULT_CITY_LABEL
from core.db_models import Community, MedicalRecord, WeatherData
from core.extensions import db
from core.time_utils import date_to_utc_end, date_to_utc_start, today_local, utc_to_local_date
from services.analysis_statistics import (
    build_quantile_bins,
    corr_with_ci,
    gini,
    pearson_corr,
    percentile,
    rr_with_ci,
)
from utils.parsers import bounded_int, parse_date
from utils.validators import sanitize_input


def _default_city():
    return current_app.config.get('DEFAULT_CITY', DEFAULT_CITY_LABEL) or DEFAULT_CITY_LABEL


def _weather_source_label(location, default_city):
    if location and location == default_city:
        return f"{location}（县级）"
    return location or default_city


def _load_weather_records(start_date, end_date, community_filter):
    base_query = WeatherData.query.filter(
        WeatherData.date >= start_date,
        WeatherData.date <= end_date
    )
    default_city = _default_city()
    weather_location = community_filter or default_city
    used_fallback = False
    weather_records = []

    if community_filter:
        weather_records = base_query.filter(WeatherData.location == community_filter).all()
        if not weather_records:
            weather_records = base_query.filter(WeatherData.location == default_city).all()
            used_fallback = True
            weather_location = default_city
    else:
        weather_records = base_query.filter(WeatherData.location == default_city).all()
        if not weather_records:
            weather_records = base_query.all()
            if weather_records:
                weather_location = weather_records[0].location
                used_fallback = True

    return weather_records, weather_location, used_fallback


def _latest_visit_date(community_filter=None, disease_filter=None):
    query = MedicalRecord.query.filter(MedicalRecord.visit_time.isnot(None))
    if community_filter:
        query = query.filter(MedicalRecord.community == community_filter)
    if disease_filter:
        query = query.filter(MedicalRecord.disease_category == disease_filter)
    latest = query.with_entities(db.func.max(MedicalRecord.visit_time)).scalar()
    return latest.date() if latest else None


def _latest_weather_date(location):
    query = WeatherData.query
    if location:
        query = query.filter(WeatherData.location == location)
    latest = query.with_entities(db.func.max(WeatherData.date)).scalar()
    return latest


def _normalize_gender(raw_gender):
    if raw_gender is None:
        return ''
    value = str(raw_gender).strip().lower()
    if value in {'male', 'm', 'man'}:
        return 'male'
    if value in {'female', 'f', 'woman'}:
        return 'female'
    if '男' in value and '女' not in value:
        return 'male'
    if '女' in value and '男' not in value:
        return 'female'
    return value


def _record_matches_stratum(age, gender, stratum):
    if stratum == 'all':
        return True
    if stratum == 'elderly':
        return age is not None and age >= 65
    if stratum == 'non_elderly':
        return age is not None and age < 65
    normalized = _normalize_gender(gender)
    if stratum == 'male':
        return normalized == 'male'
    if stratum == 'female':
        return normalized == 'female'
    return True


def _build_daily_weather(records):
    weather_by_date = {}
    for row in records:
        day = row.date
        bucket = weather_by_date.setdefault(day, {
            'temp_sum': 0.0,
            'temp_n': 0,
            'hum_sum': 0.0,
            'hum_n': 0
        })
        if row.temperature is not None:
            bucket['temp_sum'] += row.temperature
            bucket['temp_n'] += 1
        if row.humidity is not None:
            bucket['hum_sum'] += row.humidity
            bucket['hum_n'] += 1

    daily_avg = {}
    for day, values in weather_by_date.items():
        temp = values['temp_sum'] / values['temp_n'] if values['temp_n'] else None
        humidity = values['hum_sum'] / values['hum_n'] if values['hum_n'] else None
        daily_avg[day] = {'temperature': temp, 'humidity': humidity}
    return daily_avg


def _lag_exposure_for_date(target_date, lag_window, weather_by_date):
    temps = []
    humidities = []
    for offset in range(lag_window + 1):
        day = target_date - timedelta(days=offset)
        row = weather_by_date.get(day)
        if not row:
            return None
        temp = row.get('temperature')
        humidity = row.get('humidity')
        if temp is None or humidity is None:
            return None
        temps.append(temp)
        humidities.append(humidity)
    return {
        'temperature': sum(temps) / len(temps),
        'humidity': sum(humidities) / len(humidities)
    }


def _find_bin(value, bins):
    if value is None:
        return None
    for idx in range(len(bins) - 1):
        left = bins[idx]
        right = bins[idx + 1]
        if left <= value < right:
            return idx
    if value >= bins[-1]:
        return len(bins) - 2
    return None


def _format_bucket_label(left, right, unit):
    def fmt(num):
        if num is None:
            return '--'
        if abs(num - round(num)) < 0.05:
            return str(int(round(num)))
        return f"{num:.1f}"

    return f"{fmt(left)}~{fmt(right)}{unit}"


def _certainty_level(days, visits, ci_low, ci_high, min_days):
    if days < min_days:
        return 'insufficient'
    if ci_low is None or ci_high is None:
        return 'low'
    width = ci_high - ci_low
    if days >= max(10, min_days + 6) and visits >= 12 and width <= 1.2:
        return 'high'
    if days >= max(5, min_days + 2) and visits >= 4 and width <= 2.0:
        return 'medium'
    return 'low'


def _action_level(rr, significant, certainty, days, min_days):
    if rr is None or days < min_days:
        return '样本不足'
    if rr >= 1.6 and significant and certainty == 'high':
        return '立即行动'
    if rr >= 1.3 and (significant or certainty in {'high', 'medium'}):
        return '准备干预'
    if rr <= 0.75 and significant:
        return '观察（低风险）'
    return '观察'


def _heatmap_cell_color(rr, days, min_days):
    if rr is None or days < min_days:
        return 'rgba(148, 163, 184, 0.18)'
    capped = max(0.4, min(2.4, rr))
    if capped >= 1:
        alpha = 0.18 + 0.5 * ((capped - 1.0) / 1.4)
        return f"rgba(201, 72, 72, {alpha:.3f})"
    alpha = 0.18 + 0.5 * ((1.0 - capped) / 0.6)
    return f"rgba(52, 120, 189, {alpha:.3f})"


@admin_page_required
def analysis_history():
    """历史数据回溯分析"""
    community_filter = sanitize_input(request.values.get('community'), max_length=100)
    disease_filter = sanitize_input(request.values.get('disease'), max_length=100)
    start_raw = request.values.get('start_date')
    end_raw = request.values.get('end_date')
    start_date = parse_date(start_raw)
    end_date = parse_date(end_raw)
    auto_range = False
    if not start_raw and not end_raw:
        last_visit = _latest_visit_date(community_filter, disease_filter)
        default_city = _default_city()
        weather_location = community_filter or default_city
        last_weather = _latest_weather_date(weather_location)
        if not last_weather and community_filter:
            last_weather = _latest_weather_date(default_city)
        candidates = [d for d in (last_visit, last_weather) if d]
        if candidates:
            end_date = min(candidates)
            start_date = end_date - timedelta(days=30)
            auto_range = True
    if not end_date:
        end_date = today_local()
    if not start_date:
        start_date = end_date - timedelta(days=30)

    communities = Community.query.all()
    diseases = db.session.query(MedicalRecord.disease_category).filter(
        MedicalRecord.disease_category.isnot(None)
    ).distinct().order_by(MedicalRecord.disease_category).all()
    diseases = [d[0] for d in diseases]

    # 统计每日病例
    record_query = MedicalRecord.query.filter(
        MedicalRecord.visit_time.isnot(None),
        MedicalRecord.visit_time >= date_to_utc_start(start_date),
        MedicalRecord.visit_time <= date_to_utc_end(end_date)
    )
    if community_filter:
        record_query = record_query.filter(MedicalRecord.community == community_filter)
    if disease_filter:
        record_query = record_query.filter(MedicalRecord.disease_category == disease_filter)

    records = record_query.all()
    visits_by_date = {}
    for record in records:
        date_key = utc_to_local_date(record.visit_time)
        visits_by_date[date_key] = visits_by_date.get(date_key, 0) + 1

    # 天气数据（按日平均）
    weather_records, weather_location, used_fallback = _load_weather_records(
        start_date, end_date, community_filter
    )
    default_city = _default_city()
    weather_source = _weather_source_label(weather_location, default_city)

    weather_by_date = {}
    weather_counts = {}
    for w in weather_records:
        date_key = w.date
        if date_key not in weather_by_date:
            weather_by_date[date_key] = {
                'temperature': 0,
                'humidity': 0
            }
            weather_counts[date_key] = 0
        weather_by_date[date_key]['temperature'] += w.temperature or 0
        weather_by_date[date_key]['humidity'] += w.humidity or 0
        weather_counts[date_key] += 1

    for date_key, count in weather_counts.items():
        if count > 0:
            weather_by_date[date_key]['temperature'] /= count
            weather_by_date[date_key]['humidity'] /= count

    dates = []
    visits = []
    temperatures = []
    humidities = []
    cursor = start_date
    while cursor <= end_date:
        dates.append(cursor.strftime('%Y-%m-%d'))
        visits.append(visits_by_date.get(cursor, 0))
        weather = weather_by_date.get(cursor)
        temperatures.append(weather['temperature'] if weather else None)
        humidities.append(weather['humidity'] if weather else None)
        cursor += timedelta(days=1)

    # 相关性
    paired_temp = [(v, t) for v, t in zip(visits, temperatures) if t is not None]
    paired_hum = [(v, h) for v, h in zip(visits, humidities) if h is not None]
    temp_corr = pearson_corr([p[0] for p in paired_temp], [p[1] for p in paired_temp])
    hum_corr = pearson_corr([p[0] for p in paired_hum], [p[1] for p in paired_hum])
    temp_n = len(paired_temp)
    hum_n = len(paired_hum)

    total_days = (end_date - start_date).days + 1
    visit_days = len(visits_by_date)
    weather_days = len(weather_by_date)
    overlap_days = len(set(visits_by_date.keys()) & set(weather_by_date.keys()))
    total_visits = sum(visits)
    data_notes = []
    if auto_range:
        data_notes.append("已自动定位到最近有数据的时间区间")
    if community_filter and used_fallback:
        data_notes.append(f"社区无天气数据，已使用{weather_source}")
    if total_visits == 0:
        data_notes.append("所选区间无门诊记录")
    if weather_days == 0:
        data_notes.append(f"所选区间无{weather_source}天气数据")
    if total_visits > 0 and weather_days > 0 and overlap_days == 0:
        data_notes.append("病例与天气日期无重叠")
    if weather_days < total_days:
        data_notes.append(f"天气覆盖{weather_days}/{total_days}天")

    data_summary = {
        'total_days': total_days,
        'visit_days': visit_days,
        'total_visits': total_visits,
        'weather_days': weather_days,
        'overlap_days': overlap_days,
        'weather_source': weather_source
    }

    return render_template(
        'analysis_history.html',
        communities=communities,
        diseases=diseases,
        start_date=start_date.strftime('%Y-%m-%d'),
        end_date=end_date.strftime('%Y-%m-%d'),
        community_filter=community_filter,
        disease_filter=disease_filter,
        dates=dates,
        visits=visits,
        temperatures=temperatures,
        humidities=humidities,
        temp_corr=temp_corr,
        hum_corr=hum_corr,
        temp_n=temp_n,
        hum_n=hum_n,
        data_summary=data_summary,
        data_notes=data_notes,
        ui_version='HISTORY-WIREFRAME-2026-02-13',
        runtime_root=current_app.root_path
    )


@admin_page_required
def analysis_heatmap():
    """天气-疾病相关性热力图（RR + 滞后 + 不确定性）"""
    community_filter = sanitize_input(request.values.get('community'), max_length=100)
    disease_filter = sanitize_input(request.values.get('disease'), max_length=100)
    stratum = sanitize_input(request.values.get('stratum'), max_length=30) or 'all'
    if stratum not in {'all', 'elderly', 'non_elderly', 'male', 'female'}:
        stratum = 'all'

    lag_window = bounded_int(request.values.get('lag_window'), 7, minimum=0, maximum=21)
    if lag_window not in {0, 3, 7, 14, 21}:
        lag_window = 7

    binning = sanitize_input(request.values.get('binning'), max_length=20) or 'fixed'
    if binning not in {'fixed', 'quantile'}:
        binning = 'fixed'

    min_days = bounded_int(request.values.get('min_days'), 3, minimum=1, maximum=14)

    start_raw = request.values.get('start_date')
    end_raw = request.values.get('end_date')
    start_date = parse_date(start_raw)
    end_date = parse_date(end_raw)
    auto_range = False
    if not start_raw and not end_raw:
        last_visit = _latest_visit_date(community_filter, disease_filter)
        default_city = _default_city()
        weather_location = community_filter or default_city
        last_weather = _latest_weather_date(weather_location)
        if not last_weather and community_filter:
            last_weather = _latest_weather_date(default_city)
        candidates = [d for d in (last_visit, last_weather) if d]
        if candidates:
            end_date = min(candidates)
            start_date = end_date - timedelta(days=90)
            auto_range = True
    if not end_date:
        end_date = today_local()
    if not start_date:
        start_date = end_date - timedelta(days=90)

    communities = Community.query.all()
    diseases = db.session.query(MedicalRecord.disease_category).filter(
        MedicalRecord.disease_category.isnot(None)
    ).distinct().order_by(MedicalRecord.disease_category).all()
    diseases = [d[0] for d in diseases]

    record_query = MedicalRecord.query.filter(
        MedicalRecord.visit_time.isnot(None),
        MedicalRecord.visit_time >= date_to_utc_start(start_date),
        MedicalRecord.visit_time <= date_to_utc_end(end_date)
    )
    if community_filter:
        record_query = record_query.filter(MedicalRecord.community == community_filter)
    if disease_filter:
        record_query = record_query.filter(MedicalRecord.disease_category == disease_filter)

    daily_counts = {}
    filtered_record_count = 0
    record_rows = record_query.with_entities(
        MedicalRecord.visit_time,
        MedicalRecord.age,
        MedicalRecord.gender
    ).all()
    for record in record_rows:
        if not _record_matches_stratum(record.age, record.gender, stratum):
            continue
        date_key = utc_to_local_date(record.visit_time)
        daily_counts[date_key] = daily_counts.get(date_key, 0) + 1
        filtered_record_count += 1

    # 为了支持 lag exposure，天气查询窗口前移 lag_window 天。
    lag_start_date = start_date - timedelta(days=lag_window)
    weather_records, weather_location, used_fallback = _load_weather_records(
        lag_start_date, end_date, community_filter
    )
    default_city = _default_city()
    weather_source = _weather_source_label(weather_location, default_city)
    weather_by_date = _build_daily_weather(weather_records)

    # 构建日级别分析样本（每一天一个 exposure + outcome）。
    analysis_points = []
    cursor = start_date
    while cursor <= end_date:
        exposure = _lag_exposure_for_date(cursor, lag_window, weather_by_date)
        if exposure:
            analysis_points.append({
                'date': cursor,
                'visits': daily_counts.get(cursor, 0),
                'temperature': exposure['temperature'],
                'humidity': exposure['humidity'],
                'month': cursor.month,
                'weekday': cursor.weekday()
            })
        cursor += timedelta(days=1)

    temp_values = [point['temperature'] for point in analysis_points]
    hum_values = [point['humidity'] for point in analysis_points]
    fixed_temp_bins = [-30, -10, 0, 10, 20, 30, 40, 55]
    fixed_hum_bins = [0, 20, 40, 60, 80, 100]
    if binning == 'quantile':
        temp_bins = build_quantile_bins(temp_values, len(fixed_temp_bins) - 1, fixed_temp_bins)
        humidity_bins = build_quantile_bins(hum_values, len(fixed_hum_bins) - 1, fixed_hum_bins)
    else:
        temp_bins = fixed_temp_bins
        humidity_bins = fixed_hum_bins

    # 以 month + weekday 做简化校正基线，减少季节/周内结构偏差。
    baseline_bucket = {}
    for point in analysis_points:
        key = (point['month'], point['weekday'])
        stats = baseline_bucket.setdefault(key, {'visits': 0, 'days': 0})
        stats['visits'] += point['visits']
        stats['days'] += 1

    valid_exposure_days = len(analysis_points)
    total_visits = sum(daily_counts.values())
    overall_baseline_rate = (total_visits / valid_exposure_days) if valid_exposure_days else 0.0
    baseline_rate = {}
    for key, stats in baseline_bucket.items():
        if stats['days'] > 0:
            baseline_rate[key] = stats['visits'] / stats['days']
        else:
            baseline_rate[key] = overall_baseline_rate

    # 统计每个温湿度格子的 observed / expected。
    matrix_raw = [
        [
            {'visits': 0, 'days': 0, 'expected': 0.0}
            for _ in range(len(humidity_bins) - 1)
        ]
        for _ in range(len(temp_bins) - 1)
    ]

    for point in analysis_points:
        temp_idx = _find_bin(point['temperature'], temp_bins)
        hum_idx = _find_bin(point['humidity'], humidity_bins)
        if temp_idx is None or hum_idx is None:
            continue
        cell = matrix_raw[temp_idx][hum_idx]
        cell['visits'] += point['visits']
        cell['days'] += 1
        key = (point['month'], point['weekday'])
        cell['expected'] += baseline_rate.get(key, overall_baseline_rate)

    temp_labels = [
        _format_bucket_label(temp_bins[idx], temp_bins[idx + 1], '°C')
        for idx in range(len(temp_bins) - 1)
    ]
    hum_labels = [
        _format_bucket_label(humidity_bins[idx], humidity_bins[idx + 1], '%')
        for idx in range(len(humidity_bins) - 1)
    ]

    certainty_counts = {'high': 0, 'medium': 0, 'low': 0, 'insufficient': 0}
    heatmap_rows = []
    top_risk_cells = []

    for temp_idx, row in enumerate(matrix_raw):
        row_cells = []
        for hum_idx, raw_cell in enumerate(row):
            visits = raw_cell['visits']
            days = raw_cell['days']
            expected = raw_cell['expected']
            rate = (visits / days) if days > 0 else None
            rr, ci_low, ci_high = rr_with_ci(visits, expected) if days > 0 else (None, None, None)
            significant = bool(
                rr is not None and
                days >= min_days and
                ci_low is not None and
                ci_high is not None and
                (ci_low > 1 or ci_high < 1)
            )
            certainty = _certainty_level(days, visits, ci_low, ci_high, min_days)
            certainty_counts[certainty] += 1
            action = _action_level(rr, significant, certainty, days, min_days)

            cell = {
                'temp_idx': temp_idx,
                'hum_idx': hum_idx,
                'temp_label': temp_labels[temp_idx],
                'hum_label': hum_labels[hum_idx],
                'visits': visits,
                'days': days,
                'expected': expected,
                'rate': rate,
                'rr': rr,
                'ci_low': ci_low,
                'ci_high': ci_high,
                'significant': significant,
                'certainty': certainty,
                'action': action,
                'bg_color': _heatmap_cell_color(rr, days, min_days)
            }
            row_cells.append(cell)
            if rr is not None and days >= min_days and rr >= 1.2:
                top_risk_cells.append(cell)
        heatmap_rows.append(row_cells)

    high_risk_cell_total = len(top_risk_cells)
    top_risk_cells = sorted(
        top_risk_cells,
        key=lambda cell: ((cell['rr'] or 0), cell['visits'], cell['days']),
        reverse=True
    )[:5]

    max_rr = 0.0
    max_visits = 0
    for row in heatmap_rows:
        for cell in row:
            if cell['rr'] is not None and cell['days'] >= min_days:
                max_rr = max(max_rr, cell['rr'])
            max_visits = max(max_visits, cell['visits'])

    total_days = (end_date - start_date).days + 1
    visit_days = len(daily_counts)
    weather_days = len([
        day for day in weather_by_date.keys()
        if start_date <= day <= end_date
    ])
    overlap_days = len(set(daily_counts.keys()) & set(
        day for day in weather_by_date.keys() if start_date <= day <= end_date
    ))
    missing_exposure_days = max(0, total_days - valid_exposure_days)

    stratum_labels = {
        'all': '全人群',
        'elderly': '老年人(>=65)',
        'non_elderly': '非老年(<65)',
        'male': '男性',
        'female': '女性'
    }
    binning_labels = {
        'fixed': '固定阈值分箱',
        'quantile': '分位数分箱'
    }

    data_notes = []
    if auto_range:
        data_notes.append("已自动定位到最近有数据的时间区间")
    if community_filter and used_fallback:
        data_notes.append(f"社区无天气数据，已使用{weather_source}")
    if total_visits == 0:
        data_notes.append("所选区间无门诊记录")
    if weather_days == 0:
        data_notes.append(f"所选区间无{weather_source}天气数据")
    if total_visits > 0 and weather_days > 0 and overlap_days == 0:
        data_notes.append("病例与天气日期无重叠")
    if weather_days < total_days:
        data_notes.append(f"天气覆盖{weather_days}/{total_days}天")
    if missing_exposure_days > 0:
        data_notes.append(f"滞后窗口为 {lag_window} 天，可用于建模的暴露样本为 {valid_exposure_days}/{total_days} 天")
    if valid_exposure_days == 0:
        data_notes.append("当前筛选下没有可计算的暴露-病例样本")

    data_summary = {
        'total_days': total_days,
        'visit_days': visit_days,
        'total_visits': total_visits,
        'weather_days': weather_days,
        'overlap_days': overlap_days,
        'weather_source': weather_source,
        'valid_exposure_days': valid_exposure_days,
        'missing_exposure_days': missing_exposure_days,
        'baseline_daily_rate': overall_baseline_rate,
        'max_rr': max_rr,
        'high_risk_cells': high_risk_cell_total,
        'filtered_record_count': filtered_record_count
    }

    return render_template(
        'analysis_heatmap.html',
        communities=communities,
        diseases=diseases,
        start_date=start_date.strftime('%Y-%m-%d'),
        end_date=end_date.strftime('%Y-%m-%d'),
        community_filter=community_filter,
        disease_filter=disease_filter,
        stratum=stratum,
        stratum_labels=stratum_labels,
        lag_window=lag_window,
        binning=binning,
        min_days=min_days,
        lag_options=[0, 3, 7, 14, 21],
        min_days_options=[1, 2, 3, 5, 7],
        binning_labels=binning_labels,
        temp_labels=temp_labels,
        hum_labels=hum_labels,
        heatmap_rows=heatmap_rows,
        certainty_counts=certainty_counts,
        top_risk_cells=top_risk_cells,
        max_visits=max_visits,
        data_summary=data_summary,
        data_notes=data_notes
    )


@admin_page_required
def analysis_lag():
    """滞后效应可视化（lag-response + cumulative + risk semantics）"""
    community_filter = sanitize_input(request.values.get('community'), max_length=100)
    disease_filter = sanitize_input(request.values.get('disease'), max_length=100)
    stratum = sanitize_input(request.values.get('stratum'), max_length=30) or 'all'
    if stratum not in {'all', 'elderly', 'non_elderly', 'male', 'female'}:
        stratum = 'all'

    max_lag = bounded_int(request.values.get('max_lag'), 14, minimum=7, maximum=21)
    if max_lag not in {7, 14, 21}:
        max_lag = 14
    min_days = bounded_int(request.values.get('min_days'), 3, minimum=1, maximum=14)

    communities = Community.query.all()
    diseases = db.session.query(MedicalRecord.disease_category).filter(
        MedicalRecord.disease_category.isnot(None)
    ).distinct().order_by(MedicalRecord.disease_category).all()
    diseases = [d[0] for d in diseases]

    start_raw = request.values.get('start_date')
    end_raw = request.values.get('end_date')
    start_date = parse_date(start_raw)
    end_date = parse_date(end_raw)
    auto_range = False
    if not start_raw and not end_raw:
        last_visit = _latest_visit_date(community_filter, disease_filter)
        default_city = _default_city()
        weather_location = community_filter or default_city
        last_weather = _latest_weather_date(weather_location)
        if not last_weather and community_filter:
            last_weather = _latest_weather_date(default_city)
        candidates = [d for d in (last_visit, last_weather) if d]
        if candidates:
            end_date = min(candidates)
            start_date = end_date - timedelta(days=90)
            auto_range = True
    if not end_date:
        end_date = today_local()
    if not start_date:
        start_date = end_date - timedelta(days=90)

    record_query = MedicalRecord.query.filter(
        MedicalRecord.visit_time.isnot(None),
        MedicalRecord.visit_time >= date_to_utc_start(start_date),
        MedicalRecord.visit_time <= date_to_utc_end(end_date)
    )
    if community_filter:
        record_query = record_query.filter(MedicalRecord.community == community_filter)
    if disease_filter:
        record_query = record_query.filter(MedicalRecord.disease_category == disease_filter)

    visits_by_date = {}
    filtered_record_count = 0
    for record in record_query.with_entities(MedicalRecord.visit_time, MedicalRecord.age, MedicalRecord.gender).all():
        if not _record_matches_stratum(record.age, record.gender, stratum):
            continue
        date_key = utc_to_local_date(record.visit_time)
        visits_by_date[date_key] = visits_by_date.get(date_key, 0) + 1
        filtered_record_count += 1

    lag_start_date = start_date - timedelta(days=max_lag)
    weather_records, weather_location, used_fallback = _load_weather_records(
        lag_start_date, end_date, community_filter
    )
    default_city = _default_city()
    weather_source = _weather_source_label(weather_location, default_city)
    weather_by_date = _build_daily_weather(weather_records)

    analysis_days = []
    cursor = start_date
    while cursor <= end_date:
        analysis_days.append(cursor)
        cursor += timedelta(days=1)

    baseline_bucket = {}
    total_visits = 0
    for day in analysis_days:
        visits = visits_by_date.get(day, 0)
        total_visits += visits
        key = (day.month, day.weekday())
        stats = baseline_bucket.setdefault(key, {'visits': 0, 'days': 0})
        stats['visits'] += visits
        stats['days'] += 1

    total_days = len(analysis_days)
    overall_baseline = (total_visits / total_days) if total_days else 0.0
    baseline_rate = {}
    for key, stats in baseline_bucket.items():
        baseline_rate[key] = (stats['visits'] / stats['days']) if stats['days'] else overall_baseline

    all_temps = sorted(
        row['temperature']
        for day, row in weather_by_date.items()
        if lag_start_date <= day <= end_date and row.get('temperature') is not None
    )
    heat_threshold = percentile(all_temps, 0.9) if all_temps else None
    cold_threshold = percentile(all_temps, 0.1) if all_temps else None

    lag_axis = list(range(0, max_lag + 1))
    lag_results = []
    for lag in lag_axis:
        x_vals = []
        y_vals = []
        heat_obs = 0
        heat_exp = 0.0
        heat_days = 0
        cold_obs = 0
        cold_exp = 0.0
        cold_days = 0

        for day in analysis_days:
            exposure_day = day - timedelta(days=lag)
            weather = weather_by_date.get(exposure_day)
            temp = weather.get('temperature') if weather else None
            if temp is None:
                continue

            visits = visits_by_date.get(day, 0)
            baseline = baseline_rate.get((day.month, day.weekday()), overall_baseline)
            x_vals.append(temp)
            y_vals.append(visits)

            if heat_threshold is not None and temp >= heat_threshold:
                heat_obs += visits
                heat_exp += baseline
                heat_days += 1
            if cold_threshold is not None and temp <= cold_threshold:
                cold_obs += visits
                cold_exp += baseline
                cold_days += 1

        corr, corr_low, corr_high = corr_with_ci(x_vals, y_vals)
        heat_rr, heat_ci_low, heat_ci_high = rr_with_ci(heat_obs, heat_exp) if heat_days else (None, None, None)
        cold_rr, cold_ci_low, cold_ci_high = rr_with_ci(cold_obs, cold_exp) if cold_days else (None, None, None)
        heat_sig = bool(
            heat_rr is not None and heat_days >= min_days and
            heat_ci_low is not None and heat_ci_high is not None and
            (heat_ci_low > 1 or heat_ci_high < 1)
        )
        cold_sig = bool(
            cold_rr is not None and cold_days >= min_days and
            cold_ci_low is not None and cold_ci_high is not None and
            (cold_ci_low > 1 or cold_ci_high < 1)
        )

        lag_results.append({
            'lag': lag,
            'n': len(x_vals),
            'corr': corr,
            'corr_low': corr_low,
            'corr_high': corr_high,
            'heat_rr': heat_rr,
            'heat_ci_low': heat_ci_low,
            'heat_ci_high': heat_ci_high,
            'heat_days': heat_days,
            'heat_significant': heat_sig,
            'cold_rr': cold_rr,
            'cold_ci_low': cold_ci_low,
            'cold_ci_high': cold_ci_high,
            'cold_days': cold_days,
            'cold_significant': cold_sig
        })

    cumulative_windows = [w for w in [0, 3, 7, 14, 21] if w <= max_lag]
    cumulative_results = []
    for window in cumulative_windows:
        day_samples = []
        exposure_values = []
        for day in analysis_days:
            temp_list = []
            ok = True
            for offset in range(window + 1):
                weather = weather_by_date.get(day - timedelta(days=offset))
                temp = weather.get('temperature') if weather else None
                if temp is None:
                    ok = False
                    break
                temp_list.append(temp)
            if not ok:
                continue

            avg_temp = sum(temp_list) / len(temp_list)
            visits = visits_by_date.get(day, 0)
            baseline = baseline_rate.get((day.month, day.weekday()), overall_baseline)
            day_samples.append((avg_temp, visits, baseline))
            exposure_values.append(avg_temp)

        if not day_samples:
            cumulative_results.append({
                'window': window,
                'sample_days': 0,
                'heat_rr': None,
                'heat_ci_low': None,
                'heat_ci_high': None,
                'cold_rr': None,
                'cold_ci_low': None,
                'cold_ci_high': None
            })
            continue

        sorted_values = sorted(exposure_values)
        w_heat_thr = percentile(sorted_values, 0.9)
        w_cold_thr = percentile(sorted_values, 0.1)

        heat_obs = 0
        heat_exp = 0.0
        heat_days = 0
        cold_obs = 0
        cold_exp = 0.0
        cold_days = 0
        for avg_temp, visits, baseline in day_samples:
            if w_heat_thr is not None and avg_temp >= w_heat_thr:
                heat_obs += visits
                heat_exp += baseline
                heat_days += 1
            if w_cold_thr is not None and avg_temp <= w_cold_thr:
                cold_obs += visits
                cold_exp += baseline
                cold_days += 1

        heat_rr, heat_ci_low, heat_ci_high = rr_with_ci(heat_obs, heat_exp) if heat_days else (None, None, None)
        cold_rr, cold_ci_low, cold_ci_high = rr_with_ci(cold_obs, cold_exp) if cold_days else (None, None, None)

        cumulative_results.append({
            'window': window,
            'sample_days': len(day_samples),
            'heat_rr': heat_rr,
            'heat_ci_low': heat_ci_low,
            'heat_ci_high': heat_ci_high,
            'cold_rr': cold_rr,
            'cold_ci_low': cold_ci_low,
            'cold_ci_high': cold_ci_high
        })

    temp_bins = [-30, -10, 0, 10, 20, 30, 40, 55]
    temp_labels = [_format_bucket_label(temp_bins[i], temp_bins[i + 1], '°C') for i in range(len(temp_bins) - 1)]
    matrix_raw = [
        [{'visits': 0, 'days': 0, 'expected': 0.0} for _ in lag_axis]
        for _ in range(len(temp_bins) - 1)
    ]

    for lag_idx, lag in enumerate(lag_axis):
        for day in analysis_days:
            weather = weather_by_date.get(day - timedelta(days=lag))
            temp = weather.get('temperature') if weather else None
            if temp is None:
                continue
            bin_idx = _find_bin(temp, temp_bins)
            if bin_idx is None:
                continue
            baseline = baseline_rate.get((day.month, day.weekday()), overall_baseline)
            cell = matrix_raw[bin_idx][lag_idx]
            cell['visits'] += visits_by_date.get(day, 0)
            cell['days'] += 1
            cell['expected'] += baseline

    lag_heatmap = []
    max_heatmap_rr = 0.0
    for bin_idx, row in enumerate(matrix_raw):
        cells = []
        for lag_idx, raw_cell in enumerate(row):
            visits = raw_cell['visits']
            days = raw_cell['days']
            rr, ci_low, ci_high = rr_with_ci(visits, raw_cell['expected']) if days > 0 else (None, None, None)
            significant = bool(
                rr is not None and days >= min_days and
                ci_low is not None and ci_high is not None and
                (ci_low > 1 or ci_high < 1)
            )
            certainty = _certainty_level(days, visits, ci_low, ci_high, min_days)
            action = _action_level(rr, significant, certainty, days, min_days)
            max_heatmap_rr = max(max_heatmap_rr, rr or 0)
            cells.append({
                'lag': lag_axis[lag_idx],
                'temp_label': temp_labels[bin_idx],
                'days': days,
                'visits': visits,
                'rr': rr,
                'ci_low': ci_low,
                'ci_high': ci_high,
                'significant': significant,
                'certainty': certainty,
                'action': action,
                'bg_color': _heatmap_cell_color(rr, days, min_days)
            })
        lag_heatmap.append(cells)

    heat_candidates = [item for item in lag_results if item['heat_rr'] is not None and item['heat_days'] >= min_days]
    cold_candidates = [item for item in lag_results if item['cold_rr'] is not None and item['cold_days'] >= min_days]
    peak_heat = max(heat_candidates, key=lambda item: item['heat_rr']) if heat_candidates else None
    peak_cold = max(cold_candidates, key=lambda item: item['cold_rr']) if cold_candidates else None

    peak_type = None
    peak_lag = None
    peak_rr = None
    peak_significant = False
    peak_days = 0
    if peak_heat and (not peak_cold or (peak_heat['heat_rr'] or 0) >= (peak_cold['cold_rr'] or 0)):
        peak_type = '热暴露'
        peak_lag = peak_heat['lag']
        peak_rr = peak_heat['heat_rr']
        peak_significant = peak_heat['heat_significant']
        peak_days = peak_heat['heat_days']
    elif peak_cold:
        peak_type = '冷暴露'
        peak_lag = peak_cold['lag']
        peak_rr = peak_cold['cold_rr']
        peak_significant = peak_cold['cold_significant']
        peak_days = peak_cold['cold_days']

    if peak_rr is None:
        severity = 'Minor'
    elif peak_rr >= 2.0:
        severity = 'Extreme'
    elif peak_rr >= 1.6:
        severity = 'Severe'
    elif peak_rr >= 1.3:
        severity = 'Moderate'
    else:
        severity = 'Minor'

    if peak_rr is None:
        certainty = 'Possible'
    elif peak_significant and peak_lag == 0:
        certainty = 'Observed'
    elif peak_significant:
        certainty = 'Likely'
    else:
        certainty = 'Possible'

    if peak_lag is None:
        urgency = 'Future'
    elif peak_lag <= 2:
        urgency = 'Immediate'
    elif peak_lag <= 5:
        urgency = 'Expected'
    else:
        urgency = 'Future'

    if severity in {'Severe', 'Extreme'} and urgency in {'Immediate', 'Expected'}:
        action_text = '立即行动'
    elif severity in {'Moderate', 'Severe'}:
        action_text = '准备干预'
    else:
        action_text = '持续观察'

    action_semantics = {
        'severity': severity,
        'certainty': certainty,
        'urgency': urgency,
        'action': action_text,
        'peak_type': peak_type,
        'peak_lag': peak_lag,
        'peak_rr': peak_rr
    }

    visit_days = len(visits_by_date)
    weather_days = len([
        day for day in analysis_days
        if weather_by_date.get(day) and weather_by_date.get(day).get('temperature') is not None
    ])
    overlap_days = len(set(visits_by_date.keys()) & set(
        day for day in analysis_days
        if weather_by_date.get(day) and weather_by_date.get(day).get('temperature') is not None
    ))

    data_notes = []
    if auto_range:
        data_notes.append("已自动定位到最近有数据的时间区间")
    if community_filter and used_fallback:
        data_notes.append(f"社区无天气数据，已使用{weather_source}")
    if total_visits == 0:
        data_notes.append("所选区间无门诊记录")
    if weather_days == 0:
        data_notes.append(f"所选区间无{weather_source}天气数据")
    if total_visits > 0 and weather_days > 0 and overlap_days == 0:
        data_notes.append("病例与天气日期无重叠")
    if weather_days < total_days:
        data_notes.append(f"天气覆盖{weather_days}/{total_days}天")
    if heat_threshold is not None and cold_threshold is not None:
        data_notes.append(f"温度分位阈值：冷暴露≤{cold_threshold:.1f}°C，热暴露≥{heat_threshold:.1f}°C")
    if filtered_record_count == 0:
        data_notes.append("当前分层条件下无病例记录")

    data_summary = {
        'total_days': total_days,
        'visit_days': visit_days,
        'total_visits': total_visits,
        'weather_days': weather_days,
        'overlap_days': overlap_days,
        'weather_source': weather_source,
        'filtered_record_count': filtered_record_count,
        'overall_baseline': overall_baseline,
        'max_lag': max_lag,
        'max_heatmap_rr': max_heatmap_rr,
        'peak_type': peak_type,
        'peak_lag': peak_lag,
        'peak_rr': peak_rr
    }

    stratum_labels = {
        'all': '全人群',
        'elderly': '老年人(>=65)',
        'non_elderly': '非老年(<65)',
        'male': '男性',
        'female': '女性'
    }

    return render_template(
        'analysis_lag.html',
        communities=communities,
        diseases=diseases,
        start_date=start_date.strftime('%Y-%m-%d'),
        end_date=end_date.strftime('%Y-%m-%d'),
        community_filter=community_filter,
        disease_filter=disease_filter,
        stratum=stratum,
        stratum_labels=stratum_labels,
        max_lag=max_lag,
        min_days=min_days,
        max_lag_options=[7, 14, 21],
        min_days_options=[1, 2, 3, 5, 7],
        lag_axis=lag_axis,
        temp_labels=temp_labels,
        lag_results=lag_results,
        lag_heatmap=lag_heatmap,
        cumulative_results=cumulative_results,
        action_semantics=action_semantics,
        data_summary=data_summary,
        data_notes=data_notes
    )


@admin_page_required
def analysis_community_compare():
    """社区对比分析（SIR + 漏斗图 + 不平等指标）"""
    disease_filter = sanitize_input(request.values.get('disease'), max_length=100)
    stratum = sanitize_input(request.values.get('stratum'), max_length=30) or 'all'
    if stratum not in {'all', 'elderly', 'non_elderly', 'male', 'female'}:
        stratum = 'all'

    min_days = bounded_int(request.values.get('min_days'), 3, minimum=1, maximum=14)
    smoothing_alpha = bounded_int(request.values.get('smoothing_alpha'), 5, minimum=0, maximum=30)
    top_n = bounded_int(request.values.get('top_n'), 12, minimum=5, maximum=25)

    start_raw = request.values.get('start_date')
    end_raw = request.values.get('end_date')
    start_date = parse_date(start_raw)
    end_date = parse_date(end_raw)
    auto_range = False
    date_swapped = False

    if not start_raw and not end_raw:
        last_visit = _latest_visit_date(None, disease_filter)
        if last_visit:
            end_date = last_visit
            start_date = end_date - timedelta(days=90)
            auto_range = True
    if not end_date:
        end_date = today_local()
    if not start_date:
        start_date = end_date - timedelta(days=90)
    if start_date > end_date:
        start_date, end_date = end_date, start_date
        date_swapped = True

    communities = Community.query.order_by(Community.name.asc()).all()
    community_map = {item.name: item for item in communities}
    diseases = db.session.query(MedicalRecord.disease_category).filter(
        MedicalRecord.disease_category.isnot(None)
    ).distinct().order_by(MedicalRecord.disease_category).all()
    diseases = [d[0] for d in diseases]

    record_query = MedicalRecord.query.filter(
        MedicalRecord.visit_time.isnot(None),
        MedicalRecord.visit_time >= date_to_utc_start(start_date),
        MedicalRecord.visit_time <= date_to_utc_end(end_date)
    )
    if disease_filter:
        record_query = record_query.filter(MedicalRecord.disease_category == disease_filter)

    records = record_query.with_entities(
        MedicalRecord.community,
        MedicalRecord.visit_time,
        MedicalRecord.age,
        MedicalRecord.gender
    ).all()

    unknown_community_label = '未标注社区'
    visits_by_community = {}
    visit_days_by_community = {}
    filtered_record_count = 0
    for row in records:
        if not _record_matches_stratum(row.age, row.gender, stratum):
            continue
        community_name = (row.community or '').strip() or unknown_community_label
        day = utc_to_local_date(row.visit_time)
        visits_by_community[community_name] = visits_by_community.get(community_name, 0) + 1
        visit_days_by_community.setdefault(community_name, set()).add(day)
        filtered_record_count += 1

    community_names = sorted(set(community_map.keys()) | set(visits_by_community.keys()))
    total_days = max(1, (end_date - start_date).days + 1)

    population_known_count = 0
    total_population = 0
    total_person_days = 0.0
    total_observed_for_baseline = 0
    for name in community_names:
        meta = community_map.get(name)
        population = int(meta.population) if meta and meta.population and meta.population > 0 else 0
        if population <= 0:
            continue
        population_known_count += 1
        total_population += population
        person_days = population * total_days
        total_person_days += person_days
        total_observed_for_baseline += visits_by_community.get(name, 0)

    baseline_rate = (total_observed_for_baseline / total_person_days) if total_person_days > 0 else None

    stats = []
    funnel_outlier_95 = 0
    funnel_outlier_998 = 0
    for name in community_names:
        meta = community_map.get(name)
        observed = visits_by_community.get(name, 0)
        visit_days = len(visit_days_by_community.get(name, set()))
        population = int(meta.population) if meta and meta.population and meta.population > 0 else None
        person_days = (population * total_days) if population else None
        expected = (baseline_rate * person_days) if (baseline_rate is not None and person_days) else None
        sir, ci_low, ci_high = rr_with_ci(observed, expected) if expected else (None, None, None)
        smoothed_sir = None
        if expected:
            if smoothing_alpha > 0:
                smoothed_sir = (observed + smoothing_alpha) / (expected + smoothing_alpha)
            else:
                smoothed_sir = sir
        signal_rr = smoothed_sir if smoothed_sir is not None else sir
        significant = bool(
            signal_rr is not None and
            visit_days >= min_days and
            ci_low is not None and
            ci_high is not None and
            (ci_low > 1 or ci_high < 1)
        )
        certainty = _certainty_level(visit_days, observed, ci_low, ci_high, min_days)
        action = _action_level(signal_rr, significant, certainty, visit_days, min_days)
        incidence_rate = ((observed / person_days) * 10000) if person_days else None
        excess_cases = (observed - expected) if expected is not None else None
        excess_rate = ((excess_cases / person_days) * 10000) if (person_days and excess_cases is not None) else None

        funnel_flag = 'insufficient'
        funnel_low_95 = None
        funnel_high_95 = None
        funnel_low_998 = None
        funnel_high_998 = None
        if expected and expected > 0 and signal_rr is not None:
            root_e = math.sqrt(expected)
            funnel_low_95 = math.exp(-1.96 / root_e)
            funnel_high_95 = math.exp(1.96 / root_e)
            funnel_low_998 = math.exp(-3.0 / root_e)
            funnel_high_998 = math.exp(3.0 / root_e)
            if signal_rr < funnel_low_998 or signal_rr > funnel_high_998:
                funnel_flag = 'outside_998'
                funnel_outlier_998 += 1
            elif signal_rr < funnel_low_95 or signal_rr > funnel_high_95:
                funnel_flag = 'outside_95'
                funnel_outlier_95 += 1
            else:
                funnel_flag = 'inside'

        stats.append({
            'name': name,
            'observed': observed,
            'visit_days': visit_days,
            'population': population,
            'person_days': person_days,
            'expected': expected,
            'sir': sir,
            'ci_low': ci_low,
            'ci_high': ci_high,
            'smoothed_sir': smoothed_sir,
            'incidence_rate': incidence_rate,
            'excess_cases': excess_cases,
            'excess_rate': excess_rate,
            'significant': significant,
            'certainty': certainty,
            'action': action,
            'funnel_flag': funnel_flag,
            'funnel_low_95': funnel_low_95,
            'funnel_high_95': funnel_high_95,
            'funnel_low_998': funnel_low_998,
            'funnel_high_998': funnel_high_998,
            'risk_level': meta.risk_level if meta and meta.risk_level else '未知',
            'vulnerability_index': meta.vulnerability_index if meta and meta.vulnerability_index is not None else None
        })

    stats = sorted(
        stats,
        key=lambda item: (
            item['smoothed_sir'] if item['smoothed_sir'] is not None else (
                item['sir'] if item['sir'] is not None else -1
            ),
            item['observed'],
            item['visit_days']
        ),
        reverse=True
    )
    for index, row in enumerate(stats, start=1):
        row['rank'] = index

    valid_rates = sorted(
        row['incidence_rate'] for row in stats
        if row['incidence_rate'] is not None and row['population']
    )
    risk_values = sorted(
        row['smoothed_sir'] if row['smoothed_sir'] is not None else row['sir']
        for row in stats
        if (row['smoothed_sir'] is not None or row['sir'] is not None)
    )
    p90_rate = percentile(valid_rates, 0.9) if valid_rates else None
    p10_rate = percentile(valid_rates, 0.1) if valid_rates else None
    p90_p10_ratio = (p90_rate / p10_rate) if (p90_rate is not None and p10_rate and p10_rate > 0) else None
    gini_rate = gini(valid_rates)
    max_risk = max(risk_values) if risk_values else None
    min_risk = min(risk_values) if risk_values else None
    risk_gap_ratio = (max_risk / min_risk) if (max_risk is not None and min_risk and min_risk > 0) else None

    chart_rows = [
        row for row in stats
        if row['smoothed_sir'] is not None or row['sir'] is not None
    ][:top_n]
    if not chart_rows:
        chart_rows = stats[:top_n]

    ranking_payload = {
        'labels': [row['name'] for row in chart_rows],
        'values': [
            row['smoothed_sir'] if row['smoothed_sir'] is not None else row['sir']
            for row in chart_rows
        ],
        'ci_low': [row['ci_low'] for row in chart_rows],
        'ci_high': [row['ci_high'] for row in chart_rows],
        'observed': [row['observed'] for row in chart_rows],
        'expected': [row['expected'] for row in chart_rows],
        'incidence_rate': [row['incidence_rate'] for row in chart_rows]
    }

    funnel_points = []
    max_expected = 0.0
    max_funnel_y = 1.0
    for row in stats:
        signal_rr = row['smoothed_sir'] if row['smoothed_sir'] is not None else row['sir']
        expected = row['expected']
        if expected is None or expected <= 0 or signal_rr is None:
            continue
        max_expected = max(max_expected, expected)
        max_funnel_y = max(max_funnel_y, signal_rr)
        funnel_points.append({
            'x': expected,
            'y': signal_rr,
            'name': row['name'],
            'observed': row['observed'],
            'expected': expected,
            'sir': row['sir'],
            'smoothed_sir': row['smoothed_sir'],
            'funnel_flag': row['funnel_flag']
        })

    if max_expected <= 0:
        max_expected = 1.0
    funnel_upper_95 = []
    funnel_lower_95 = []
    funnel_upper_998 = []
    funnel_lower_998 = []
    funnel_center = []
    for idx in range(1, 41):
        x_val = max(0.1, max_expected * idx / 40)
        root_e = math.sqrt(x_val)
        upper_95 = math.exp(1.96 / root_e)
        lower_95 = math.exp(-1.96 / root_e)
        upper_998 = math.exp(3.0 / root_e)
        lower_998 = math.exp(-3.0 / root_e)
        funnel_upper_95.append({'x': x_val, 'y': upper_95})
        funnel_lower_95.append({'x': x_val, 'y': lower_95})
        funnel_upper_998.append({'x': x_val, 'y': upper_998})
        funnel_lower_998.append({'x': x_val, 'y': lower_998})
        funnel_center.append({'x': x_val, 'y': 1.0})
        max_funnel_y = max(max_funnel_y, upper_998)

    ranked_rows = [
        row for row in stats
        if row['smoothed_sir'] is not None or row['sir'] is not None
    ]
    top_risk_communities = ranked_rows[:5]
    low_risk_communities = sorted(
        ranked_rows,
        key=lambda row: row['smoothed_sir'] if row['smoothed_sir'] is not None else row['sir']
    )[:5]

    total_visits = sum(row['observed'] for row in stats)
    data_notes = []
    if auto_range:
        data_notes.append("已自动定位到最近有数据的时间区间")
    if date_swapped:
        data_notes.append("开始日期晚于结束日期，系统已自动交换")
    if not communities and not visits_by_community:
        data_notes.append("暂无社区数据")
    if total_visits == 0:
        data_notes.append("当前筛选条件下无门诊记录")
    if filtered_record_count == 0 and stratum != 'all':
        data_notes.append("当前人群分层无有效样本")
    if baseline_rate is None:
        data_notes.append("缺少可用人口分母，无法计算标准化风险（SIR）")
    if stats and population_known_count < len(stats):
        missing_count = len(stats) - population_known_count
        data_notes.append(f"{missing_count} 个社区缺少人口，相关指标会显示为 --")

    stratum_labels = {
        'all': '全人群',
        'elderly': '老年人(>=65)',
        'non_elderly': '非老年(<65)',
        'male': '男性',
        'female': '女性'
    }
    funnel_flag_labels = {
        'outside_998': '超出99.8%控制限',
        'outside_95': '超出95%控制限',
        'inside': '控制限内',
        'insufficient': '样本不足'
    }

    return render_template(
        'analysis_community_compare.html',
        communities=communities,
        diseases=diseases,
        start_date=start_date.strftime('%Y-%m-%d'),
        end_date=end_date.strftime('%Y-%m-%d'),
        disease_filter=disease_filter,
        stratum=stratum,
        stratum_labels=stratum_labels,
        min_days=min_days,
        smoothing_alpha=smoothing_alpha,
        top_n=top_n,
        min_days_options=[1, 2, 3, 5, 7],
        smoothing_alpha_options=[0, 3, 5, 8, 12, 20],
        top_n_options=[8, 12, 15, 20, 25],
        stats=stats,
        top_risk_communities=top_risk_communities,
        low_risk_communities=low_risk_communities,
        ranking_payload=ranking_payload,
        funnel_points=funnel_points,
        funnel_upper_95=funnel_upper_95,
        funnel_lower_95=funnel_lower_95,
        funnel_upper_998=funnel_upper_998,
        funnel_lower_998=funnel_lower_998,
        funnel_center=funnel_center,
        funnel_y_max=max_funnel_y * 1.08,
        funnel_flag_labels=funnel_flag_labels,
        data_notes=data_notes,
        data_summary={
            'total_days': total_days,
            'total_visits': total_visits,
            'community_count': len(stats),
            'population_covered_count': population_known_count,
            'total_population': total_population,
            'baseline_rate_per_10k_pd': (baseline_rate * 10000) if baseline_rate is not None else None,
            'outlier_95': funnel_outlier_95 + funnel_outlier_998,
            'outlier_998': funnel_outlier_998,
            'p90_p10_ratio': p90_p10_ratio,
            'gini_rate': gini_rate,
            'risk_gap_ratio': risk_gap_ratio
        }
    )
