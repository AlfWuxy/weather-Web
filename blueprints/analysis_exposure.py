"""病例与天气暴露的历史、热力、滞后和社区对比页面。"""
import math
from datetime import timedelta

from flask import current_app, render_template, request

from core.auth import admin_page_required
from core.constants import DEFAULT_CITY_LABEL
from core.db_models import Community, MedicalRecord, WeatherData
from core.extensions import db
from core.time_utils import date_to_utc_end, date_to_utc_start, today_local, utc_to_local_date
from services.analysis_statistics import gini, pearson_corr, percentile, rr_with_ci
from services.exposure_analysis import ExposureSeries, assess_signal
from utils.parsers import bounded_int, parse_date
from utils.validators import sanitize_input


_STRATA = {
    'all': '全人群',
    'elderly': '老年人(>=65)',
    'non_elderly': '非老年(<65)',
    'male': '男性',
    'female': '女性'
}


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


def _load_exposure_series(lookback):
    """查询分层就诊日与天气记录，只向计算模块传递按本地日期汇总的数值。"""
    community_filter = sanitize_input(request.values.get('community'), max_length=100)
    disease_filter = sanitize_input(request.values.get('disease'), max_length=100)
    stratum = sanitize_input(request.values.get('stratum'), max_length=30) or 'all'
    if stratum not in _STRATA:
        stratum = 'all'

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

    lag_start_date = start_date - timedelta(days=lookback)
    weather_records, weather_location, used_fallback = _load_weather_records(
        lag_start_date, end_date, community_filter
    )
    default_city = _default_city()
    weather_source = _weather_source_label(weather_location, default_city)
    weather_by_date = _build_daily_weather(weather_records)

    data_notes = []
    if auto_range:
        data_notes.append("已自动定位到最近有数据的时间区间")
    if community_filter and used_fallback:
        data_notes.append(f"社区无天气数据，已使用{weather_source}")

    context = {
        'communities': communities, 'diseases': diseases,
        'start_date': start_date.isoformat(), 'end_date': end_date.isoformat(),
        'community_filter': community_filter, 'disease_filter': disease_filter,
        'stratum': stratum, 'stratum_labels': _STRATA, 'data_notes': data_notes,
        'min_days_options': [1, 2, 3, 5, 7],
    }
    return ExposureSeries(start_date, end_date, daily_counts, weather_by_date), weather_source, context


def _format_exposure(report, matrix, weather_source, data_notes, min_days):
    """补充来源、缺测提示和模板颜色，计算层不依赖页面样式。"""
    for row in matrix:
        for cell in row:
            cell['bg_color'] = _heatmap_cell_color(cell['rr'], cell['days'], min_days)
    summary = report['data_summary']
    summary['weather_source'] = weather_source
    total_visits = summary['total_visits']
    weather_days = summary['weather_days']
    overlap_days = summary['overlap_days']
    total_days = summary['total_days']
    if total_visits == 0:
        data_notes.append("所选区间无门诊记录")
    if weather_days == 0:
        data_notes.append(f"所选区间无{weather_source}天气数据")
    if total_visits > 0 and weather_days > 0 and overlap_days == 0:
        data_notes.append("病例与天气日期无重叠")
    if weather_days < total_days:
        data_notes.append(f"天气覆盖{weather_days}/{total_days}天")


@admin_page_required
def analysis_heatmap():
    """天气-疾病相关性热力图（RR + 滞后 + 不确定性）"""
    lag_window = bounded_int(request.values.get('lag_window'), 7, minimum=0, maximum=21)
    if lag_window not in {0, 3, 7, 14, 21}:
        lag_window = 7

    binning = sanitize_input(request.values.get('binning'), max_length=20) or 'fixed'
    if binning not in {'fixed', 'quantile'}:
        binning = 'fixed'

    min_days = bounded_int(request.values.get('min_days'), 3, minimum=1, maximum=14)

    binning_labels = {
        'fixed': '固定阈值分箱',
        'quantile': '分位数分箱'
    }

    series, source, context = _load_exposure_series(lag_window)
    report = series.heatmap(lag_window, binning, min_days)
    data_notes = context['data_notes']
    _format_exposure(report, report['heatmap_rows'], source, data_notes, min_days)
    total_days = report['data_summary']['total_days']
    missing_exposure_days = report['data_summary']['missing_exposure_days']
    valid_exposure_days = report['data_summary']['valid_exposure_days']
    if missing_exposure_days > 0:
        data_notes.append(f"滞后窗口为 {lag_window} 天，可用于建模的暴露样本为 {valid_exposure_days}/{total_days} 天")
    if valid_exposure_days == 0:
        data_notes.append("当前筛选下没有可计算的暴露-病例样本")

    return render_template(
        'analysis_heatmap.html', **context, **report,
        lag_window=lag_window, lag_options=[0, 3, 7, 14, 21], min_days=min_days,
        binning=binning, binning_labels=binning_labels,
    )


@admin_page_required
def analysis_lag():
    """滞后效应可视化（lag-response + cumulative + risk semantics）"""
    max_lag = bounded_int(request.values.get('max_lag'), 14, minimum=7, maximum=21)
    if max_lag not in {7, 14, 21}:
        max_lag = 14
    min_days = bounded_int(request.values.get('min_days'), 3, minimum=1, maximum=14)

    series, source, context = _load_exposure_series(max_lag)
    report, (cold_threshold, heat_threshold) = series.lag(max_lag, min_days)
    data_notes = context['data_notes']
    _format_exposure(report, report['lag_heatmap'], source, data_notes, min_days)
    if heat_threshold is not None and cold_threshold is not None:
        data_notes.append(f"温度分位阈值：冷暴露≤{cold_threshold:.1f}°C，热暴露≥{heat_threshold:.1f}°C")
    if report['data_summary']['filtered_record_count'] == 0:
        data_notes.append("当前分层条件下无病例记录")

    return render_template(
        'analysis_lag.html', **context, **report,
        max_lag=max_lag, min_days=min_days, max_lag_options=[7, 14, 21],
    )


@admin_page_required
def analysis_community_compare():
    """社区对比分析（SIR + 漏斗图 + 不平等指标）"""
    disease_filter = sanitize_input(request.values.get('disease'), max_length=100)
    stratum = sanitize_input(request.values.get('stratum'), max_length=30) or 'all'
    if stratum not in _STRATA:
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
        signal = assess_signal(signal_rr, ci_low, ci_high, visit_days, observed, min_days)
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
            **signal,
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
        stratum_labels=_STRATA,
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
