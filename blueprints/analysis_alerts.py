"""历史预警核验与准确率报告页面。"""
import json
from collections import defaultdict
from datetime import timedelta

from flask import render_template, request

from core.auth import admin_page_required
from core.db_models import MedicalRecord, WeatherAlert
from core.extensions import db
from core.time_utils import date_to_utc_end, date_to_utc_start, today_local, utc_to_local_date
from services.alert_evaluation import (
    THRESHOLD_QUANTILES, VisitBaselines, threshold_quantile,
    action_from_alert_semantics,
    alert_cap_semantics,
    certainty_to_probability,
    compute_contingency_scores,
    compute_date_overlap,
    impact_bucket_from_severity,
    likelihood_bucket_from_certainty,
    safe_ratio,
)
from services.analysis_statistics import roc_auc_from_pairs
from utils.parsers import bounded_int, parse_date
from utils.validators import sanitize_input


OUTCOME_LABELS = {'hit': '命中', 'false_alarm': '空报', 'insufficient': '样本不足'}
SEVERITY_LABELS = {'Extreme': '极高', 'Severe': '高', 'Moderate': '中', 'Minor': '低', 'Unknown': '未知'}
CERTAINTY_LABELS = {'Observed': '已发生', 'Likely': '较可能', 'Possible': '可能', 'Unlikely': '较不可能', 'Unknown': '未知'}
URGENCY_LABELS = {'Immediate': '立即', 'Expected': '预期', 'Future': '后续', 'Past': '已过', 'Unknown': '未知'}


def _filtered_alerts(start, end, location, alert_type, level):
    period = WeatherAlert.query.filter(
        WeatherAlert.alert_date >= date_to_utc_start(start),
        WeatherAlert.alert_date <= date_to_utc_end(end),
    )

    def options(column):
        return [value for (value,) in period.with_entities(column).distinct().order_by(column) if value]

    query = period
    if location:
        query = query.filter(WeatherAlert.location.contains(location))
    if alert_type:
        query = query.filter(WeatherAlert.alert_type == alert_type)
    if level:
        query = query.filter(WeatherAlert.alert_level == level)
    return (query.order_by(WeatherAlert.alert_date.desc()).all(),
            options(WeatherAlert.alert_type), options(WeatherAlert.alert_level))


def _json_loads_safe(raw_text, default):
    if raw_text is None:
        return default
    if isinstance(raw_text, (dict, list)):
        return raw_text
    text = str(raw_text).strip()
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


@admin_page_required
def alerts_history():
    """预警历史记录（预警-实况核验）"""
    location_filter = sanitize_input(request.values.get('location'), max_length=100)
    alert_type_filter = sanitize_input(request.values.get('alert_type'), max_length=60)
    alert_level_filter = sanitize_input(request.values.get('alert_level'), max_length=30)
    outcome_filter = sanitize_input(request.values.get('outcome'), max_length=20) or 'all'
    if outcome_filter not in {'all', 'hit', 'false_alarm', 'insufficient'}:
        outcome_filter = 'all'

    follow_days = bounded_int(request.values.get('follow_days'), 3, minimum=1, maximum=7)
    min_days = bounded_int(request.values.get('min_days'), 7, minimum=3, maximum=45)
    threshold_q = threshold_quantile(request.values.get('threshold_q'))

    alert_min_utc = WeatherAlert.query.with_entities(db.func.min(WeatherAlert.alert_date)).scalar()
    alert_max_utc = WeatherAlert.query.with_entities(db.func.max(WeatherAlert.alert_date)).scalar()
    record_min_utc = MedicalRecord.query.filter(MedicalRecord.visit_time.isnot(None)).with_entities(db.func.min(MedicalRecord.visit_time)).scalar()
    record_max_utc = MedicalRecord.query.filter(MedicalRecord.visit_time.isnot(None)).with_entities(db.func.max(MedicalRecord.visit_time)).scalar()
    alert_min_date = utc_to_local_date(alert_min_utc) if alert_min_utc else None
    alert_max_date = utc_to_local_date(alert_max_utc) if alert_max_utc else None
    record_min_date = utc_to_local_date(record_min_utc) if record_min_utc else None
    record_max_date = utc_to_local_date(record_max_utc) if record_max_utc else None
    overlap_start_all, overlap_end_all, overlap_exists_all = compute_date_overlap(
        alert_min_date, alert_max_date, record_min_date, record_max_date
    )

    start_raw = request.values.get('start_date')
    end_raw = request.values.get('end_date')
    start_date = parse_date(start_raw)
    end_date = parse_date(end_raw)
    auto_range = False
    date_swapped = False
    if not start_raw and not end_raw:
        latest_alert_utc = WeatherAlert.query.with_entities(db.func.max(WeatherAlert.alert_date)).scalar()
        latest_alert_date = utc_to_local_date(latest_alert_utc) if latest_alert_utc else None
        if latest_alert_date:
            end_date = latest_alert_date
            start_date = end_date - timedelta(days=60)
            auto_range = True
    if not end_date:
        end_date = today_local()
    if not start_date:
        start_date = end_date - timedelta(days=30)
    if start_date > end_date:
        start_date, end_date = end_date, start_date
        date_swapped = True

    alert_rows, alert_type_options, alert_level_options = _filtered_alerts(
        start_date, end_date, location_filter, alert_type_filter, alert_level_filter,
    )
    samples = VisitBaselines.load(start_date, end_date, follow_days)

    timeline_rows = []
    pre_rows = []
    for alert in alert_rows:
        alert_day = utc_to_local_date(alert.alert_date)
        location_key = (alert.location or '').strip() or '未知'
        baseline = samples.for_location(location_key)
        observation = baseline.observe(alert_day, follow_days, threshold_q, min_days)

        severity, certainty, urgency = alert_cap_semantics(
            alert.alert_level, alert.alert_type, alert.description
        )
        action_text = action_from_alert_semantics(severity, certainty, urgency)
        impact_bucket = impact_bucket_from_severity(severity)
        likelihood_bucket = likelihood_bucket_from_certainty(certainty)

        affected_communities = _json_loads_safe(alert.affected_communities, [])
        if not isinstance(affected_communities, list):
            affected_communities = []
        disease_corr = _json_loads_safe(alert.disease_correlation, {})
        if not isinstance(disease_corr, dict):
            disease_corr = {}

        row = {
            'id': alert.id,
            'alert_day': alert_day,
            'alert_time': alert.alert_date,
            'alert_time_text': alert.alert_date.strftime('%Y-%m-%d %H:%M') if alert.alert_date else '--',
            'location': location_key,
            'alert_type': alert.alert_type or '--',
            'alert_level': alert.alert_level or '--',
            'description': alert.description or '--',
            'threshold': observation.threshold,
            'threshold_evaluable': observation.evaluable,
            'threshold_source': baseline.label,
            'peak_visits': observation.peak_visits,
            'peak_day_text': observation.peak_day.strftime('%Y-%m-%d') if observation.peak_day else '--',
            'first_hit_day_text': observation.first_hit_day.strftime('%Y-%m-%d') if observation.first_hit_day else '--',
            'lead_days': observation.lead_days,
            'lead_hours': observation.lead_hours,
            'observed_ratio': observation.observed_ratio,
            'outcome': observation.outcome,
            'outcome_label': OUTCOME_LABELS[observation.outcome],
            'severity': severity,
            'severity_label': SEVERITY_LABELS.get(severity, severity),
            'certainty': certainty,
            'certainty_label': CERTAINTY_LABELS.get(certainty, certainty),
            'urgency': urgency,
            'urgency_label': URGENCY_LABELS.get(urgency, urgency),
            'action_text': action_text,
            'impact_bucket': impact_bucket,
            'likelihood_bucket': likelihood_bucket,
            'window_points': observation.window_points,
            'affected_communities_count': len(affected_communities),
            'disease_corr': disease_corr,
            'eval_key': baseline.key,
            'using_global': baseline.is_global
        }
        pre_rows.append(row)
        timeline_rows.append({
            'date': alert_day.strftime('%Y-%m-%d') if alert_day else '--',
            'time': row['alert_time_text'],
            'kind': 'alert',
            'kind_label': '预警发布',
            'location': location_key,
            'title': f"{row['alert_type']} {row['alert_level']}".strip(),
            'detail': row['description']
        })

    if outcome_filter == 'all':
        rows = pre_rows
    else:
        rows = [row for row in pre_rows if row['outcome'] == outcome_filter]

    outcome_counts = {'hit': 0, 'false_alarm': 0, 'insufficient': 0}
    for row in rows:
        outcome_counts[row['outcome']] = outcome_counts.get(row['outcome'], 0) + 1

    evaluable_rows = [row for row in rows if row['threshold_evaluable']]
    total_alerts = len(rows)
    evaluable_count = len(evaluable_rows)
    hit_count = sum(1 for row in evaluable_rows if row['outcome'] == 'hit')
    false_alarm_count = sum(1 for row in evaluable_rows if row['outcome'] == 'false_alarm')
    hit_rate = (hit_count / evaluable_count) * 100 if evaluable_count else None
    far = (false_alarm_count / evaluable_count) * 100 if evaluable_count else None
    lead_hours_values = [row['lead_hours'] for row in evaluable_rows if row['lead_hours'] is not None]
    avg_lead_hours = (sum(lead_hours_values) / len(lead_hours_values)) if lead_hours_values else None

    key_set = sorted({row['eval_key'] for row in rows})
    alert_days_by_key = {}
    for row in rows:
        if row['alert_day'] is None:
            continue
        alert_days_by_key.setdefault(row['eval_key'], set()).add(row['alert_day'])

    events_by_day = {}
    event_rows = []
    matched_events = 0
    total_events = 0
    for key in key_set:
        baseline = samples.for_event(key)
        if baseline is None:
            continue
        threshold = baseline.threshold(threshold_q, min_days)
        if threshold is None or threshold <= 0:
            continue
        day_map, key_label = baseline.daily, baseline.label

        alert_days = sorted(alert_days_by_key.get(key, set()))
        cursor = start_date
        while cursor <= end_date:
            visits = day_map.get(cursor, 0)
            if visits >= threshold:
                total_events += 1
                matched = False
                for alert_day in alert_days:
                    delta_days = (cursor - alert_day).days
                    if 0 <= delta_days <= follow_days:
                        matched = True
                        break
                if matched:
                    matched_events += 1
                events_by_day[cursor] = events_by_day.get(cursor, 0) + 1
                event_rows.append({
                    'date': cursor,
                    'date_text': cursor.strftime('%Y-%m-%d'),
                    'location': key_label,
                    'visits': visits,
                    'threshold': threshold,
                    'matched': matched
                })
                timeline_rows.append({
                    'date': cursor.strftime('%Y-%m-%d'),
                    'time': f"{cursor.strftime('%Y-%m-%d')} 23:59",
                    'kind': 'observed',
                    'kind_label': '实况超阈值',
                    'location': key_label,
                    'title': f"病例 {visits} ≥ 阈值 {threshold:.2f}",
                    'detail': '与预警窗口匹配' if matched else '未在预警窗口内'
                })
            cursor += timedelta(days=1)

    miss_count = max(0, total_events - matched_events)
    pod = (matched_events / total_events) * 100 if total_events else None

    trend_labels = []
    trend_alerts = []
    trend_hits = []
    trend_events = []
    alerts_by_day = {}
    hits_by_day = {}
    for row in rows:
        day = row['alert_day']
        if day is None:
            continue
        alerts_by_day[day] = alerts_by_day.get(day, 0) + 1
        if row['outcome'] == 'hit':
            hits_by_day[day] = hits_by_day.get(day, 0) + 1

    cursor = start_date
    while cursor <= end_date:
        trend_labels.append(cursor.strftime('%m-%d'))
        trend_alerts.append(alerts_by_day.get(cursor, 0))
        trend_hits.append(hits_by_day.get(cursor, 0))
        trend_events.append(events_by_day.get(cursor, 0))
        cursor += timedelta(days=1)

    matrix_counts = {
        'high': {'high': 0, 'medium': 0, 'low': 0},
        'medium': {'high': 0, 'medium': 0, 'low': 0},
        'low': {'high': 0, 'medium': 0, 'low': 0}
    }
    for row in rows:
        impact_bucket = row['impact_bucket']
        likelihood_bucket = row['likelihood_bucket']
        matrix_counts[impact_bucket][likelihood_bucket] += 1

    timeline_rows = sorted(
        timeline_rows,
        key=lambda item: item['time'],
        reverse=True
    )[:120]

    event_rows = sorted(event_rows, key=lambda item: item['date'], reverse=True)[:40]
    row_detail_payload = {}
    for row in rows:
        row_detail_payload[str(row['id'])] = {
            'id': row['id'],
            'time': row['alert_time_text'],
            'location': row['location'],
            'alert_type': row['alert_type'],
            'alert_level': row['alert_level'],
            'description': row['description'],
            'outcome_label': row['outcome_label'],
            'threshold': row['threshold'],
            'threshold_source': row['threshold_source'],
            'peak_visits': row['peak_visits'],
            'peak_day_text': row['peak_day_text'],
            'first_hit_day_text': row['first_hit_day_text'],
            'lead_hours': row['lead_hours'],
            'observed_ratio': row['observed_ratio'],
            'severity': row['severity'],
            'severity_label': row['severity_label'],
            'certainty': row['certainty'],
            'certainty_label': row['certainty_label'],
            'urgency': row['urgency'],
            'urgency_label': row['urgency_label'],
            'action_text': row['action_text'],
            'window_points': row['window_points']
        }
    top_risk_alerts = sorted(
        evaluable_rows,
        key=lambda row: (
            row['observed_ratio'] if row['observed_ratio'] is not None else 0,
            row['peak_visits'],
            row['lead_days'] if row['lead_days'] is not None else -1
        ),
        reverse=True
    )[:5]

    data_notes = []
    if auto_range:
        data_notes.append("已自动定位到最近有预警记录的时间区间")
    if date_swapped:
        data_notes.append("开始日期晚于结束日期，系统已自动交换")
    if total_alerts == 0:
        data_notes.append("当前筛选条件下无预警记录")
    if samples.county.observed_days and not evaluable_count:
        data_notes.append("病例样本不足，当前预警均无法核验")
    if not samples.county.observed_days:
        data_notes.append("当前窗口无门诊记录，无法进行实况核验")
    global_fallback_count = sum(1 for row in rows if row['using_global'])
    if global_fallback_count > 0:
        data_notes.append(f"{global_fallback_count} 条预警无对应社区病例，使用全局基线核验")
    if alert_min_date and alert_max_date and record_min_date and record_max_date and not overlap_exists_all:
        data_notes.append(
            f"预警时间范围 {alert_min_date}~{alert_max_date} 与病例时间范围 {record_min_date}~{record_max_date} 无重叠，命中仅可视为不可核验"
        )

    return render_template(
        'alerts_history.html',
        start_date=start_date.strftime('%Y-%m-%d'),
        end_date=end_date.strftime('%Y-%m-%d'),
        location_filter=location_filter,
        alert_type_filter=alert_type_filter,
        alert_level_filter=alert_level_filter,
        outcome_filter=outcome_filter,
        follow_days=follow_days,
        min_days=min_days,
        threshold_q=threshold_q,
        threshold_q_options=THRESHOLD_QUANTILES,
        follow_days_options=[1, 2, 3, 5, 7],
        min_days_options=[3, 5, 7, 14, 21],
        alert_type_options=alert_type_options,
        alert_level_options=alert_level_options,
        rows=rows,
        row_detail_payload=row_detail_payload,
        top_risk_alerts=top_risk_alerts,
        timeline_rows=timeline_rows,
        event_rows=event_rows,
        matrix_counts=matrix_counts,
        data_notes=data_notes,
        data_summary={
            'total_alerts': total_alerts,
            'evaluable_count': evaluable_count,
            'hit_count': hit_count,
            'false_alarm_count': false_alarm_count,
            'hit_rate': hit_rate,
            'far': far,
            'avg_lead_hours': avg_lead_hours,
            'total_events': total_events,
            'matched_events': matched_events,
            'miss_count': miss_count,
            'pod': pod,
            'ground_truth_overlap': overlap_exists_all,
            'overlap_start': overlap_start_all,
            'overlap_end': overlap_end_all
        },
        chart_payload={
            'outcome': {
                'labels': ['命中', '空报', '样本不足'],
                'values': [
                    outcome_counts['hit'],
                    outcome_counts['false_alarm'],
                    outcome_counts['insufficient']
                ]
            },
            'trend': {
                'labels': trend_labels,
                'alerts': trend_alerts,
                'hits': trend_hits,
                'events': trend_events
            }
        }
    )


@admin_page_required
def alerts_accuracy():
    """预警准确率统计（分类核验 + 可靠性 + 阈值敏感性）"""
    location_filter = sanitize_input(request.values.get('location'), max_length=100)
    alert_type_filter = sanitize_input(request.values.get('alert_type'), max_length=60)
    alert_level_filter = sanitize_input(request.values.get('alert_level'), max_length=30)

    follow_days = bounded_int(request.values.get('follow_days'), 3, minimum=1, maximum=7)
    min_days = bounded_int(request.values.get('min_days'), 7, minimum=3, maximum=45)
    threshold_q = threshold_quantile(request.values.get('threshold_q'))

    alert_min_utc = WeatherAlert.query.with_entities(db.func.min(WeatherAlert.alert_date)).scalar()
    alert_max_utc = WeatherAlert.query.with_entities(db.func.max(WeatherAlert.alert_date)).scalar()
    record_min_utc = MedicalRecord.query.filter(MedicalRecord.visit_time.isnot(None)).with_entities(db.func.min(MedicalRecord.visit_time)).scalar()
    record_max_utc = MedicalRecord.query.filter(MedicalRecord.visit_time.isnot(None)).with_entities(db.func.max(MedicalRecord.visit_time)).scalar()
    alert_min_date = utc_to_local_date(alert_min_utc) if alert_min_utc else None
    alert_max_date = utc_to_local_date(alert_max_utc) if alert_max_utc else None
    record_min_date = utc_to_local_date(record_min_utc) if record_min_utc else None
    record_max_date = utc_to_local_date(record_max_utc) if record_max_utc else None
    overlap_start_all, overlap_end_all, overlap_exists_all = compute_date_overlap(
        alert_min_date, alert_max_date, record_min_date, record_max_date
    )

    start_raw = request.values.get('start_date')
    end_raw = request.values.get('end_date')
    start_date = parse_date(start_raw)
    end_date = parse_date(end_raw)
    auto_range = False
    date_swapped = False
    if not start_raw and not end_raw:
        latest_alert_utc = WeatherAlert.query.with_entities(db.func.max(WeatherAlert.alert_date)).scalar()
        latest_alert_date = utc_to_local_date(latest_alert_utc) if latest_alert_utc else None
        if latest_alert_date:
            end_date = latest_alert_date
            start_date = end_date - timedelta(days=90)
            auto_range = True
    if not end_date:
        end_date = today_local()
    if not start_date:
        start_date = end_date - timedelta(days=90)
    if start_date > end_date:
        start_date, end_date = end_date, start_date
        date_swapped = True

    alert_rows, alert_type_options, alert_level_options = _filtered_alerts(
        start_date, end_date, location_filter, alert_type_filter, alert_level_filter,
    )
    samples = VisitBaselines.load(start_date, end_date, follow_days)

    lead_bucket_labels = ['当天', '+24h', '+48h', '+72h', '>72h']

    def lead_bucket_for_hours(lead_hours):
        if lead_hours is None:
            return None
        if lead_hours <= 0:
            return '当天'
        if lead_hours <= 24:
            return '+24h'
        if lead_hours <= 48:
            return '+48h'
        if lead_hours <= 72:
            return '+72h'
        return '>72h'

    def evaluate_quantile(q_value, include_rows=False):
        total_alerts = len(alert_rows)
        evaluable_alerts = 0
        hit_alerts = 0
        false_alarm_alerts = 0
        insufficient_alerts = 0
        global_fallback_count = 0
        lead_hours_values = []
        lead_bucket_counts = {label: 0 for label in lead_bucket_labels}

        alert_days_by_key = defaultdict(set)
        alerts_by_day = defaultdict(int)
        hit_alerts_by_day = defaultdict(int)
        certainty_pairs = []
        weekly_calibration_map = {}
        level_groups = {}
        type_groups = {}
        certainty_groups = {}
        rows = []

        for alert in alert_rows:
            alert_day = utc_to_local_date(alert.alert_date)
            location_key = (alert.location or '').strip() or '未知'
            baseline = samples.for_location(location_key)
            observation = baseline.observe(alert_day, follow_days, q_value, min_days)

            severity, certainty, urgency = alert_cap_semantics(
                alert.alert_level, alert.alert_type, alert.description
            )
            probability = certainty_to_probability(certainty)

            if observation.evaluable:
                evaluable_alerts += 1
                if baseline.is_global:
                    global_fallback_count += 1
                if alert_day is not None:
                    alerts_by_day[alert_day] += 1
                    alert_days_by_key[baseline.key].add(alert_day)
                if observation.outcome == 'hit':
                    hit_alerts += 1
                    if alert_day is not None:
                        hit_alerts_by_day[alert_day] += 1
                    if observation.lead_hours is not None:
                        lead_hours_values.append(observation.lead_hours)
                        lead_bucket = lead_bucket_for_hours(observation.lead_hours)
                        if lead_bucket:
                            lead_bucket_counts[lead_bucket] += 1
                else:
                    false_alarm_alerts += 1

                certainty_pairs.append({
                    'probability': probability,
                    'observed': 1 if observation.outcome == 'hit' else 0,
                    'certainty': certainty
                })
                if alert_day is not None:
                    iso = alert_day.isocalendar()
                    week_key = f"{iso.year}-W{iso.week:02d}"
                    week_item = weekly_calibration_map.setdefault(week_key, {
                        'year': iso.year,
                        'week': iso.week,
                        'pairs': []
                    })
                    week_item['pairs'].append({
                        'probability': probability,
                        'observed': 1 if observation.outcome == 'hit' else 0
                    })

                level_key = alert.alert_level or '--'
                level_group = level_groups.setdefault(level_key, {
                    'name': level_key,
                    'alerts': 0,
                    'hit': 0,
                    'false_alarm': 0,
                    'lead_sum': 0.0,
                    'lead_n': 0
                })
                level_group['alerts'] += 1
                if observation.outcome == 'hit':
                    level_group['hit'] += 1
                    if observation.lead_hours is not None:
                        level_group['lead_sum'] += observation.lead_hours
                        level_group['lead_n'] += 1
                else:
                    level_group['false_alarm'] += 1

                type_key = alert.alert_type or '--'
                type_group = type_groups.setdefault(type_key, {
                    'name': type_key,
                    'alerts': 0,
                    'hit': 0,
                    'false_alarm': 0,
                    'lead_sum': 0.0,
                    'lead_n': 0
                })
                type_group['alerts'] += 1
                if observation.outcome == 'hit':
                    type_group['hit'] += 1
                    if observation.lead_hours is not None:
                        type_group['lead_sum'] += observation.lead_hours
                        type_group['lead_n'] += 1
                else:
                    type_group['false_alarm'] += 1

                certainty_group = certainty_groups.setdefault(certainty, {
                    'certainty': certainty,
                    'label': CERTAINTY_LABELS.get(certainty, certainty),
                    'probability': probability,
                    'alerts': 0,
                    'hit': 0,
                    'false_alarm': 0
                })
                certainty_group['alerts'] += 1
                if observation.outcome == 'hit':
                    certainty_group['hit'] += 1
                else:
                    certainty_group['false_alarm'] += 1
            else:
                insufficient_alerts += 1

            if include_rows:
                rows.append({
                    'id': alert.id,
                    'alert_time_text': alert.alert_date.strftime('%Y-%m-%d %H:%M') if alert.alert_date else '--',
                    'alert_day': alert_day,
                    'location': location_key,
                    'alert_type': alert.alert_type or '--',
                    'alert_level': alert.alert_level or '--',
                    'description': alert.description or '--',
                    'threshold': observation.threshold,
                    'threshold_source': baseline.label,
                    'threshold_evaluable': observation.evaluable,
                    'peak_visits': observation.peak_visits,
                    'peak_day_text': observation.peak_day.strftime('%Y-%m-%d') if observation.peak_day else '--',
                    'first_hit_day_text': observation.first_hit_day.strftime('%Y-%m-%d') if observation.first_hit_day else '--',
                    'lead_hours': observation.lead_hours,
                    'observed_ratio': observation.observed_ratio,
                    'outcome': observation.outcome,
                    'outcome_label': OUTCOME_LABELS[observation.outcome],
                    'severity': severity,
                    'severity_label': SEVERITY_LABELS.get(severity, severity),
                    'certainty': certainty,
                    'certainty_label': CERTAINTY_LABELS.get(certainty, certainty),
                    'urgency': urgency,
                    'urgency_label': URGENCY_LABELS.get(urgency, urgency),
                    'probability': probability,
                    'using_global': baseline.is_global,
                    'window_points': observation.window_points
                })

        warned_days_by_key = {}
        for key, alert_days in alert_days_by_key.items():
            warned_set = set()
            for alert_day in alert_days:
                for offset in range(follow_days + 1):
                    day = alert_day + timedelta(days=offset)
                    if start_date <= day <= end_date:
                        warned_set.add(day)
            warned_days_by_key[key] = warned_set

        hit_count = 0
        false_alarm_count = 0
        miss_count = 0
        correct_negative_count = 0
        event_rows = []
        miss_rows = []
        events_by_day = defaultdict(int)
        warned_events_by_day = defaultdict(int)

        for key, warned_days in warned_days_by_key.items():
            baseline = samples.for_event(key)
            if baseline is None:
                continue
            threshold = baseline.threshold(q_value, min_days)
            if threshold is None or threshold <= 0:
                continue
            day_map, key_label = baseline.daily, baseline.label

            cursor = start_date
            while cursor <= end_date:
                visits = day_map.get(cursor, 0)
                observed = visits >= threshold
                warned = cursor in warned_days
                if warned and observed:
                    hit_count += 1
                elif warned and not observed:
                    false_alarm_count += 1
                elif (not warned) and observed:
                    miss_count += 1
                else:
                    correct_negative_count += 1

                if observed:
                    events_by_day[cursor] += 1
                    if warned:
                        warned_events_by_day[cursor] += 1
                    item = {
                        'date': cursor,
                        'date_text': cursor.strftime('%Y-%m-%d'),
                        'location': key_label,
                        'visits': visits,
                        'threshold': threshold,
                        'warned': warned,
                        'exceed_ratio': (visits / threshold) if threshold > 0 else None
                    }
                    event_rows.append(item)
                    if not warned:
                        miss_rows.append(item)
                cursor += timedelta(days=1)

        contingency = {
            'hit': hit_count,
            'false_alarm': false_alarm_count,
            'miss': miss_count,
            'correct_negative': correct_negative_count,
            'total': hit_count + false_alarm_count + miss_count + correct_negative_count
        }
        scores = compute_contingency_scores(
            hit_count=hit_count,
            false_alarm_count=false_alarm_count,
            miss_count=miss_count,
            correct_negative_count=correct_negative_count
        )

        alert_hit_rate = safe_ratio(hit_alerts, evaluable_alerts)
        alert_far = safe_ratio(false_alarm_alerts, evaluable_alerts)
        avg_lead_hours = (sum(lead_hours_values) / len(lead_hours_values)) if lead_hours_values else None

        reliability_rows = []
        reliability_specs = [
            (0.00, 0.40, '0.00-0.40'),
            (0.40, 0.60, '0.40-0.60'),
            (0.60, 0.80, '0.60-0.80'),
            (0.80, 1.01, '0.80-1.00')
        ]
        for left, right, label in reliability_specs:
            subset = [item for item in certainty_pairs if left <= item['probability'] < right]
            count = len(subset)
            avg_probability = None
            observed_rate = None
            if count > 0:
                avg_probability = sum(item['probability'] for item in subset) / count
                observed_rate = sum(item['observed'] for item in subset) / count
            reliability_rows.append({
                'label': label,
                'count': count,
                'avg_probability': avg_probability,
                'observed_rate': observed_rate
            })

        brier_score = None
        brier_skill = None
        climatology = None
        sharpness = None
        roc_auc = None
        if certainty_pairs:
            brier_score = sum(
                (item['probability'] - item['observed']) ** 2
                for item in certainty_pairs
            ) / len(certainty_pairs)
            climatology = sum(item['observed'] for item in certainty_pairs) / len(certainty_pairs)
            sharpness = sum(
                (item['probability'] - climatology) ** 2
                for item in certainty_pairs
            ) / len(certainty_pairs)
            brier_reference = sum(
                (climatology - item['observed']) ** 2
                for item in certainty_pairs
            ) / len(certainty_pairs)
            if brier_reference > 0:
                brier_skill = 1 - (brier_score / brier_reference)
            roc_auc = roc_auc_from_pairs(certainty_pairs)

        weekly_calibration_rows = []
        for week_key, week_item in sorted(weekly_calibration_map.items(), key=lambda kv: kv[0]):
            pairs = week_item['pairs']
            sample_count = len(pairs)
            if sample_count <= 0:
                continue
            week_prob_avg = sum(item['probability'] for item in pairs) / sample_count
            week_obs_rate = sum(item['observed'] for item in pairs) / sample_count
            week_brier = sum(
                (item['probability'] - item['observed']) ** 2
                for item in pairs
            ) / sample_count
            week_sharpness = sum(
                (item['probability'] - week_prob_avg) ** 2
                for item in pairs
            ) / sample_count
            week_auc = roc_auc_from_pairs(pairs)
            weekly_calibration_rows.append({
                'week_key': week_key,
                'sample_count': sample_count,
                'avg_probability': week_prob_avg,
                'observed_rate': week_obs_rate,
                'brier_score': week_brier,
                'sharpness': week_sharpness,
                'roc_auc': week_auc
            })

        level_rows = []
        for group in level_groups.values():
            level_rows.append({
                'name': group['name'],
                'alerts': group['alerts'],
                'hit': group['hit'],
                'false_alarm': group['false_alarm'],
                'hit_rate': safe_ratio(group['hit'], group['alerts']),
                'far': safe_ratio(group['false_alarm'], group['alerts']),
                'avg_lead_hours': (group['lead_sum'] / group['lead_n']) if group['lead_n'] else None
            })
        level_rows = sorted(level_rows, key=lambda item: (item['alerts'], item['hit']), reverse=True)

        type_rows = []
        for group in type_groups.values():
            type_rows.append({
                'name': group['name'],
                'alerts': group['alerts'],
                'hit': group['hit'],
                'false_alarm': group['false_alarm'],
                'hit_rate': safe_ratio(group['hit'], group['alerts']),
                'far': safe_ratio(group['false_alarm'], group['alerts']),
                'avg_lead_hours': (group['lead_sum'] / group['lead_n']) if group['lead_n'] else None
            })
        type_rows = sorted(type_rows, key=lambda item: (item['alerts'], item['hit']), reverse=True)

        certainty_rows = []
        for group in certainty_groups.values():
            certainty_rows.append({
                'certainty': group['certainty'],
                'label': group['label'],
                'probability': group['probability'],
                'alerts': group['alerts'],
                'hit': group['hit'],
                'false_alarm': group['false_alarm'],
                'observed_rate': safe_ratio(group['hit'], group['alerts'])
            })
        certainty_rows = sorted(certainty_rows, key=lambda item: item['probability'], reverse=True)

        top_false_alerts = sorted(
            [row for row in rows if row['outcome'] == 'false_alarm'],
            key=lambda item: (
                item['peak_visits'],
                item['observed_ratio'] if item['observed_ratio'] is not None else 0,
                item['alert_time_text']
            ),
            reverse=True
        )[:8]
        miss_rows = sorted(
            miss_rows,
            key=lambda item: (
                item['exceed_ratio'] if item['exceed_ratio'] is not None else 0,
                item['date']
            ),
            reverse=True
        )[:12]
        event_rows = sorted(event_rows, key=lambda item: item['date'], reverse=True)[:60]

        trend = {
            'labels': [],
            'alerts': [],
            'hits': [],
            'events': [],
            'warned_events': []
        }
        if include_rows:
            cursor = start_date
            while cursor <= end_date:
                trend['labels'].append(cursor.strftime('%m-%d'))
                trend['alerts'].append(alerts_by_day.get(cursor, 0))
                trend['hits'].append(hit_alerts_by_day.get(cursor, 0))
                trend['events'].append(events_by_day.get(cursor, 0))
                trend['warned_events'].append(warned_events_by_day.get(cursor, 0))
                cursor += timedelta(days=1)

        lead_buckets = [
            {'label': label, 'count': lead_bucket_counts[label]}
            for label in lead_bucket_labels
        ]

        return {
            'total_alerts': total_alerts,
            'evaluable_alerts': evaluable_alerts,
            'insufficient_alerts': insufficient_alerts,
            'hit_alerts': hit_alerts,
            'false_alarm_alerts': false_alarm_alerts,
            'alert_hit_rate': alert_hit_rate,
            'alert_far': alert_far,
            'avg_lead_hours': avg_lead_hours,
            'global_fallback_count': global_fallback_count,
            'contingency': contingency,
            'scores': scores,
            'event_total': hit_count + miss_count,
            'event_matched': hit_count,
            'event_miss': miss_count,
            'rows': rows,
            'level_rows': level_rows,
            'type_rows': type_rows,
            'certainty_rows': certainty_rows,
            'lead_buckets': lead_buckets,
            'event_rows': event_rows,
            'miss_rows': miss_rows,
            'top_false_alerts': top_false_alerts,
            'reliability_rows': reliability_rows,
            'reliability_summary': {
                'brier_score': brier_score,
                'brier_skill': brier_skill,
                'climatology': climatology,
                'sample_count': len(certainty_pairs),
                'sharpness': sharpness,
                'roc_auc': roc_auc
            },
            'weekly_calibration_rows': weekly_calibration_rows,
            'trend': trend
        }

    evaluations = {}
    for q_value in THRESHOLD_QUANTILES:
        evaluations[q_value] = evaluate_quantile(
            q_value,
            include_rows=(q_value == threshold_q)
        )
    selected = evaluations[threshold_q]

    def ratio_to_percent(value):
        return (value * 100.0) if value is not None else None

    sensitivity_rows = []
    for q_value in THRESHOLD_QUANTILES:
        result = evaluations[q_value]
        sensitivity_rows.append({
            'quantile': q_value,
            'label': f"P{int(round(q_value * 100))}",
            'evaluable_alerts': result['evaluable_alerts'],
            'alert_hit_rate': result['alert_hit_rate'],
            'pod': result['scores']['pod'],
            'csi': result['scores']['csi'],
            'hss': result['scores']['hss']
        })

    reliability_points = []
    for item in selected['reliability_rows']:
        if item['avg_probability'] is None or item['observed_rate'] is None:
            continue
        reliability_points.append({
            'x': item['avg_probability'] * 100,
            'y': item['observed_rate'] * 100,
            'count': item['count'],
            'label': item['label']
        })

    chart_payload = {
        'reliability': {
            'points': reliability_points
        },
        'sensitivity': {
            'labels': [item['label'] for item in sensitivity_rows],
            'alert_hit_rate': [ratio_to_percent(item['alert_hit_rate']) for item in sensitivity_rows],
            'pod': [ratio_to_percent(item['pod']) for item in sensitivity_rows],
            'csi': [ratio_to_percent(item['csi']) for item in sensitivity_rows]
        },
        'lead': {
            'labels': [item['label'] for item in selected['lead_buckets']],
            'counts': [item['count'] for item in selected['lead_buckets']]
        },
        'trend': selected['trend']
        ,
        'weekly_calibration': {
            'labels': [item['week_key'] for item in selected['weekly_calibration_rows']],
            'brier': [item['brier_score'] for item in selected['weekly_calibration_rows']],
            'sharpness': [item['sharpness'] for item in selected['weekly_calibration_rows']],
            'roc_auc': [item['roc_auc'] for item in selected['weekly_calibration_rows']]
        }
    }

    data_summary = {
        'total_alerts': selected['total_alerts'],
        'evaluable_alerts': selected['evaluable_alerts'],
        'insufficient_alerts': selected['insufficient_alerts'],
        'hit_alerts': selected['hit_alerts'],
        'false_alarm_alerts': selected['false_alarm_alerts'],
        'alert_hit_rate': ratio_to_percent(selected['alert_hit_rate']),
        'alert_far': ratio_to_percent(selected['alert_far']),
        'avg_lead_hours': selected['avg_lead_hours'],
        'event_total': selected['event_total'],
        'event_matched': selected['event_matched'],
        'event_miss': selected['event_miss'],
        'pod': ratio_to_percent(selected['scores']['pod']),
        'far': ratio_to_percent(selected['scores']['far']),
        'csi': ratio_to_percent(selected['scores']['csi']),
        'accuracy': ratio_to_percent(selected['scores']['accuracy']),
        'bias': selected['scores']['bias'],
        'pofd': ratio_to_percent(selected['scores']['pofd']),
        'tss': selected['scores']['tss'],
        'f1': ratio_to_percent(selected['scores']['f1']),
        'ets': selected['scores']['ets'],
        'hss': selected['scores']['hss'],
        'brier_score': selected['reliability_summary']['brier_score'],
        'brier_skill': selected['reliability_summary']['brier_skill'],
        'sharpness': selected['reliability_summary']['sharpness'],
        'roc_auc': selected['reliability_summary']['roc_auc'],
        'climatology': ratio_to_percent(selected['reliability_summary']['climatology']),
        'reliability_n': selected['reliability_summary']['sample_count']
    }

    contingency = selected['contingency']
    data_notes = []
    if auto_range:
        data_notes.append("已自动定位到最近有预警记录的时间区间")
    if date_swapped:
        data_notes.append("开始日期晚于结束日期，系统已自动交换")
    if not alert_rows:
        data_notes.append("当前筛选条件下无预警记录")
    if not samples.county.observed_days:
        data_notes.append("当前窗口无门诊记录，无法进行实况核验")
    if samples.county.observed_days and selected['evaluable_alerts'] == 0 and alert_rows:
        data_notes.append("病例样本不足或阈值不可用，当前预警无法进入标准核验")
    if selected['global_fallback_count'] > 0:
        data_notes.append(f"{selected['global_fallback_count']} 条预警无对应社区病例，已回退到全局基线")
    if contingency['total'] == 0 and selected['evaluable_alerts'] > 0:
        data_notes.append("当前评估窗口未形成可用于日级混淆矩阵的样本网格")
    if alert_min_date and alert_max_date and record_min_date and record_max_date and not overlap_exists_all:
        data_notes.append(
            f"预警时间范围 {alert_min_date}~{alert_max_date} 与病例时间范围 {record_min_date}~{record_max_date} 无重叠，命中仅可视为不可核验"
        )

    return render_template(
        'alerts_accuracy.html',
        start_date=start_date.strftime('%Y-%m-%d'),
        end_date=end_date.strftime('%Y-%m-%d'),
        location_filter=location_filter,
        alert_type_filter=alert_type_filter,
        alert_level_filter=alert_level_filter,
        follow_days=follow_days,
        min_days=min_days,
        threshold_q=threshold_q,
        follow_days_options=[1, 2, 3, 5, 7],
        min_days_options=[3, 5, 7, 14, 21],
        threshold_q_options=THRESHOLD_QUANTILES,
        alert_type_options=alert_type_options,
        alert_level_options=alert_level_options,
        rows=selected['rows'],
        contingency=contingency,
        data_summary=data_summary,
        data_notes=data_notes,
        level_rows=selected['level_rows'],
        type_rows=selected['type_rows'],
        certainty_rows=selected['certainty_rows'],
        reliability_rows=selected['reliability_rows'],
        weekly_calibration_rows=selected['weekly_calibration_rows'],
        sensitivity_rows=sensitivity_rows,
        top_false_alerts=selected['top_false_alerts'],
        miss_rows=selected['miss_rows'],
        event_rows=selected['event_rows'],
        chart_payload=chart_payload
        ,
        overlap_meta={
            'has_overlap': overlap_exists_all,
            'overlap_start': overlap_start_all,
            'overlap_end': overlap_end_all,
            'alert_min': alert_min_date,
            'alert_max': alert_max_date,
            'record_min': record_min_date,
            'record_max': record_max_date
        }
    )
