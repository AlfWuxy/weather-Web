"""预警准确率和阈值敏感性。此模块只使用已按本地日期整理的预警和就诊计数。"""
from services.alert_evaluation import (
    AlertEvaluation, THRESHOLD_QUANTILES, certainty_to_probability, compute_contingency_scores,
    daily_trend, safe_ratio,
)
from services.analysis_statistics import ProbabilityObservation, brier_score_from_pairs, roc_auc_from_pairs


def _lead_buckets(hours):
    buckets = {'当天': 0, '+24h': 0, '+48h': 0, '+72h': 0, '>72h': 0}
    for value in hours:
        if value <= 0:
            label = '当天'
        elif value <= 24:
            label = '+24h'
        elif value <= 48:
            label = '+48h'
        elif value <= 72:
            label = '+72h'
        else:
            label = '>72h'
        buckets[label] += 1
    return [{'label': label, 'count': count} for label, count in buckets.items()]


def _group_rows(rows, field):
    groups: dict[str, list] = {}
    for row in rows:
        groups.setdefault(row[field], []).append(row)
    result = []
    for name, members in groups.items():
        n = len(members)
        hits = sum(row['outcome'] == 'hit' for row in members)
        hours = [row['lead_hours'] for row in members if row['lead_hours'] is not None]
        result.append({
            'name': name, 'alerts': n, 'hit': hits, 'false_alarm': n - hits,
            'hit_rate': hits / n, 'far': (n - hits) / n, 'avg_lead_hours': safe_ratio(sum(hours), len(hours)),
        })
    # 同分时沿用预警查询的首见顺序。
    return sorted(result, key=lambda group: (group['alerts'], group['hit']), reverse=True)


def _probability_summary(pairs):
    n = len(pairs)
    brier = brier_score_from_pairs(pairs)
    climatology = skill = sharpness = auc = None
    if n:
        climatology = sum(item['observed'] for item in pairs) / n
        # 报表的全期离散度以实际命中率为中心，周度离散度以周平均预测概率为中心。
        sharpness = sum((item['probability'] - climatology) ** 2 for item in pairs) / n
        reference = sum((climatology - item['observed']) ** 2 for item in pairs) / n
        if reference > 0 and brier is not None:
            skill = 1 - brier / reference
        auc = roc_auc_from_pairs(pairs)
    return {
        'brier_score': brier, 'brier_skill': skill, 'climatology': climatology,
        'sample_count': n, 'sharpness': sharpness, 'roc_auc': auc,
    }


def _reliability_bands(pairs):
    bands = [
        (0.00, 0.40, '0.00-0.40'), (0.40, 0.60, '0.40-0.60'),
        (0.60, 0.80, '0.60-0.80'), (0.80, 1.01, '0.80-1.00'),
    ]
    result = []
    for left, right, label in bands:
        members = [pair for pair in pairs if left <= pair['probability'] < right]
        n = len(members)
        result.append({
            'label': label, 'count': n,
            'avg_probability': safe_ratio(sum(pair['probability'] for pair in members), n),
            'observed_rate': safe_ratio(sum(pair['observed'] for pair in members), n),
        })
    return result


def _calibration(rows):
    pairs: list[ProbabilityObservation] = []
    weeks: dict[str, list[ProbabilityObservation]] = {}
    groups: dict[str, dict] = {}
    for row in rows:
        observed = int(row['outcome'] == 'hit')
        pair: ProbabilityObservation = {'probability': row['probability'], 'observed': observed}
        pairs.append(pair)
        iso = row['alert_day'].isocalendar()
        weeks.setdefault(f'{iso.year}-W{iso.week:02d}', []).append(pair)
        group = groups.setdefault(row['certainty'], {
            'certainty': row['certainty'], 'label': row['certainty_label'], 'probability': row['probability'],
            'alerts': 0, 'hit': 0, 'false_alarm': 0,
        })
        group['alerts'] += 1
        group['hit'] += observed
        group['false_alarm'] += 1 - observed
    for group in groups.values():
        group['observed_rate'] = group['hit'] / group['alerts']

    weekly = []
    for week, members in sorted(weeks.items()):
        n = len(members)
        mean = sum(pair['probability'] for pair in members) / n
        weekly.append({
            'week_key': week, 'sample_count': n, 'avg_probability': mean,
            'observed_rate': sum(pair['observed'] for pair in members) / n,
            'brier_score': brier_score_from_pairs(members),
            'sharpness': sum((pair['probability'] - mean) ** 2 for pair in members) / n,
            'roc_auc': roc_auc_from_pairs(members),
        })
    return {
        'reliability_summary': _probability_summary(pairs),
        'weekly_calibration_rows': weekly,
        'reliability_rows': _reliability_bands(pairs),
        'certainty_rows': sorted(groups.values(), key=lambda group: group['probability'], reverse=True),
    }


def _selected_details(report, observations, events, counts, scores, hit_alerts):
    rows = []
    for alert, observation in observations:
        row = alert.detail(observation)
        row['probability'] = certainty_to_probability(row['certainty'])
        rows.append(row)
    verified = [row for row in rows if row['threshold_evaluable']]
    n = len(verified)
    hours = [row['lead_hours'] for row in verified if row['lead_hours'] is not None]
    for event in events:
        event['exceed_ratio'] = event['visits'] / event['threshold']
    missed = sorted(
        (event for event in events if not event['warned']),
        key=lambda event: (event['exceed_ratio'], event['date']), reverse=True,
    )
    false_alerts = sorted(
        (row for row in verified if row['outcome'] == 'false_alarm'),
        key=lambda row: (row['peak_visits'], row['observed_ratio'], row['alert_time_text']), reverse=True,
    )
    return {
        'total_alerts': len(rows), 'evaluable_alerts': n, 'insufficient_alerts': len(rows) - n,
        'hit_alerts': hit_alerts, 'false_alarm_alerts': n - hit_alerts,
        'alert_hit_rate': safe_ratio(hit_alerts, n), 'alert_far': safe_ratio(n - hit_alerts, n),
        'avg_lead_hours': safe_ratio(sum(hours), len(hours)),
        'global_fallback_count': sum(row['using_global'] for row in verified),
        'contingency': counts, 'scores': scores,
        'event_total': counts['hit'] + counts['miss'], 'event_matched': counts['hit'], 'event_miss': counts['miss'],
        'rows': rows, 'level_rows': _group_rows(verified, 'alert_level'), 'type_rows': _group_rows(verified, 'alert_type'),
        'lead_buckets': _lead_buckets(hours),
        'event_rows': sorted(events, key=lambda event: event['date'], reverse=True)[:60],
        'miss_rows': missed[:12], 'top_false_alerts': false_alerts[:8],
        'trend': daily_trend(report, verified, events, show_coverage=True),
        **_calibration(verified),
    }


def evaluate_accuracy(report):
    """每条预警只读取一次观察窗口。五档分别核验，只有选中档需要明细和概率校准。"""
    evaluation = AlertEvaluation(report)
    observations = list(evaluation.observations())
    selected = {}
    sensitivity = []
    for quantile in THRESHOLD_QUANTILES:
        current = quantile == report.threshold_q
        days_by_key: dict[str, set] = {}
        evaluable = hits = 0
        for alert, observation in observations:
            hit = evaluation.hit_at(alert, observation.peak_visits, quantile)
            if hit is None:
                continue
            evaluable += 1
            hits += int(hit)
            days_by_key.setdefault(alert.baseline.key, set()).add(alert.day)
        counts, events = evaluation.evaluate_days(days_by_key, quantile, include_events=current)
        scores = compute_contingency_scores(
            counts['hit'], counts['false_alarm'], counts['miss'], counts['correct_negative'],
        )
        sensitivity.append({
            'quantile': quantile, 'label': f'P{int(round(quantile * 100))}',
            'evaluable_alerts': evaluable, 'alert_hit_rate': safe_ratio(hits, evaluable),
            'pod': scores['pod'], 'csi': scores['csi'], 'hss': scores['hss'],
        })
        if current:
            selected = _selected_details(report, observations, events, counts, scores, hits)
    return selected, sensitivity
