"""历史预警核验与准确率报告页面。"""

from flask import render_template, request

from core.auth import admin_page_required
from services.alert_accuracy import evaluate_accuracy
from services.alert_evaluation import (
    OUTCOME_LABELS, THRESHOLD_QUANTILES, action_from_alert_semantics,
    AlertEvaluation, daily_trend, impact_bucket_from_severity, likelihood_bucket_from_certainty,
)
from services.alert_reports import AlertReport
from utils.validators import sanitize_input


def _filter_context(report):
    return {
        'start_date': report.start.strftime('%Y-%m-%d'),
        'end_date': report.end.strftime('%Y-%m-%d'),
        'location_filter': report.location, 'alert_type_filter': report.alert_type,
        'alert_level_filter': report.alert_level, 'follow_days': report.follow_days,
        'min_days': report.min_days, 'threshold_q': report.threshold_q,
        'threshold_q_options': THRESHOLD_QUANTILES,
        'follow_days_options': [1, 2, 3, 5, 7], 'min_days_options': [3, 5, 7, 14, 21],
        'alert_type_options': report.type_options, 'alert_level_options': report.level_options,
    }


def _date_notes(report):
    notes = []
    if report.auto_range:
        notes.append("已自动定位到最近有预警记录的时间区间")
    if report.date_swapped:
        notes.append("开始日期晚于结束日期，系统已自动交换")
    return notes


def _append_no_overlap_note(notes, coverage):
    if coverage['overlap_start'] is not None and not coverage['has_overlap']:
        notes.append(
            f"预警时间范围 {coverage['alert_min']}~{coverage['alert_max']} 与病例时间范围 "
            f"{coverage['record_min']}~{coverage['record_max']} 无重叠，命中仅可视为不可核验"
        )


@admin_page_required
def alerts_history():
    """预警历史记录（预警-实况核验）"""
    report = AlertReport(request.values, history=True)
    outcome_filter = sanitize_input(request.values.get('outcome'), max_length=20) or 'all'
    if outcome_filter not in OUTCOME_LABELS:
        outcome_filter = 'all'

    timeline_rows = []
    pre_rows = []
    evaluation = AlertEvaluation(report)
    for alert, observation in evaluation.observations():
        row = alert.detail(observation)
        row.update(
            alert_time=alert.alert_date,
            lead_days=observation.lead_days,
            action_text=action_from_alert_semantics(row['severity'], row['certainty'], row['urgency']),
            impact_bucket=impact_bucket_from_severity(row['severity']),
            likelihood_bucket=likelihood_bucket_from_certainty(row['certainty']),
            affected_communities_count=alert.affected_communities_count,
            disease_corr=alert.disease_corr,
            eval_key=alert.baseline.key,
        )
        pre_rows.append(row)
        timeline_rows.append({
            'date': alert.day.strftime('%Y-%m-%d') if alert.day else '--',
            'time': row['alert_time_text'],
            'kind': 'alert',
            'kind_label': '预警发布',
            'location': alert.location,
            'title': f"{row['alert_type']} {row['alert_level']}".strip(),
            'detail': row['description']
        })

    if outcome_filter == 'all':
        rows = pre_rows
    else:
        rows = [row for row in pre_rows if row['outcome'] == outcome_filter]

    outcome_counts = dict.fromkeys(OUTCOME_LABELS, 0)
    for row in rows:
        outcome_counts[row['outcome']] += 1

    evaluable_rows = [row for row in rows if row['threshold_evaluable']]
    total_alerts = len(rows)
    evaluable_count = len(evaluable_rows)
    hit_count = outcome_counts['hit']
    false_alarm_count = outcome_counts['false_alarm']
    hit_rate = (hit_count / evaluable_count) * 100 if evaluable_count else None
    far = (false_alarm_count / evaluable_count) * 100 if evaluable_count else None
    lead_hours_values = [row['lead_hours'] for row in evaluable_rows if row['lead_hours'] is not None]
    avg_lead_hours = (sum(lead_hours_values) / len(lead_hours_values)) if lead_hours_values else None

    alert_days_by_key = {key: set() for key in sorted({row['eval_key'] for row in rows})}
    for row in rows:
        if row['alert_day'] is not None:
            alert_days_by_key[row['eval_key']].add(row['alert_day'])

    counts, event_rows = evaluation.evaluate_days(alert_days_by_key, report.threshold_q, include_events=True)
    matched_events, miss_count = counts['hit'], counts['miss']
    total_events = matched_events + miss_count
    pod = (matched_events / total_events) * 100 if total_events else None
    trend = daily_trend(report, rows, event_rows, show_coverage=False)
    for event in event_rows:
        event['matched'] = event.pop('warned')
        timeline_rows.append({
            'date': event['date_text'],
            'time': f"{event['date_text']} 23:59",
            'kind': 'observed',
            'kind_label': '实况超阈值',
            'location': event['location'],
            'title': f"病例 {event['visits']} ≥ 阈值 {event['threshold']:.2f}",
            'detail': '与预警窗口匹配' if event['matched'] else '未在预警窗口内',
        })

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

    data_notes = _date_notes(report)
    if total_alerts == 0:
        data_notes.append("当前筛选条件下无预警记录")
    if report.samples.county.observed_days and not evaluable_count:
        data_notes.append("病例样本不足，当前预警均无法核验")
    if not report.samples.county.observed_days:
        data_notes.append("当前窗口无门诊记录，无法进行实况核验")
    global_fallback_count = sum(1 for row in rows if row['using_global'])
    if global_fallback_count > 0:
        data_notes.append(f"{global_fallback_count} 条预警无对应社区病例，使用全局基线核验")
    _append_no_overlap_note(data_notes, report.coverage)

    return render_template(
        'alerts_history.html',
        **_filter_context(report),
        outcome_filter=outcome_filter,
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
            'ground_truth_overlap': report.coverage['has_overlap'],
            'overlap_start': report.coverage['overlap_start'],
            'overlap_end': report.coverage['overlap_end']
        },
        chart_payload={
            'outcome': {
                'labels': list(OUTCOME_LABELS.values()),
                'values': list(outcome_counts.values()),
            },
            'trend': trend
        }
    )


@admin_page_required
def alerts_accuracy():
    """预警准确率统计（分类核验 + 可靠性 + 阈值敏感性）"""
    report = AlertReport(request.values, history=False)

    selected, sensitivity_rows = evaluate_accuracy(report)

    def ratio_to_percent(value):
        return (value * 100.0) if value is not None else None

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
        'trend': selected['trend'],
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
    data_notes = _date_notes(report)
    if not report.alerts:
        data_notes.append("当前筛选条件下无预警记录")
    if not report.samples.county.observed_days:
        data_notes.append("当前窗口无门诊记录，无法进行实况核验")
    if report.samples.county.observed_days and selected['evaluable_alerts'] == 0 and report.alerts:
        data_notes.append("病例样本不足或阈值不可用，当前预警无法进入标准核验")
    if selected['global_fallback_count'] > 0:
        data_notes.append(f"{selected['global_fallback_count']} 条预警无对应社区病例，已回退到全局基线")
    if contingency['total'] == 0 and selected['evaluable_alerts'] > 0:
        data_notes.append("当前评估窗口未形成可用于日级混淆矩阵的样本网格")
    _append_no_overlap_note(data_notes, report.coverage)

    return render_template(
        'alerts_accuracy.html',
        **_filter_context(report),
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
        chart_payload=chart_payload,
        overlap_meta=report.coverage
    )
