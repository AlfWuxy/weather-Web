"""历史预警文字、实况窗口及命中统计的评估口径。"""
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from services.analysis_statistics import percentile


OUTCOME_LABELS = {'hit': '命中', 'false_alarm': '空报', 'insufficient': '样本不足'}
SEVERITY_LABELS = {'Extreme': '极高', 'Severe': '高', 'Moderate': '中', 'Minor': '低', 'Unknown': '未知'}
CERTAINTY_LABELS = {'Observed': '已发生', 'Likely': '较可能', 'Possible': '可能', 'Unlikely': '较不可能', 'Unknown': '未知'}
URGENCY_LABELS = {'Immediate': '立即', 'Expected': '预期', 'Future': '后续', 'Past': '已过', 'Unknown': '未知'}
THRESHOLD_QUANTILES = (0.75, 0.80, 0.85, 0.90, 0.95)


def threshold_quantile(value):
    try:
        selected = float(value)
    except (TypeError, ValueError):
        selected = 0.90
    if selected in THRESHOLD_QUANTILES:
        return selected
    return min(THRESHOLD_QUANTILES, key=lambda option: abs(option - selected))


@dataclass(frozen=True)
class AlertObservation:
    threshold: float | None
    evaluable: bool
    window_points: list
    peak_visits: int
    peak_day: date | None
    first_hit_day: date | None
    lead_days: int | None
    lead_hours: int | None
    observed_ratio: float | None
    outcome: str


@dataclass(frozen=True)
class VisitBaseline:
    key: str
    label: str
    is_global: bool
    daily: dict[date, int]
    positive_counts: list[int]
    window_days: int

    @property
    def observed_days(self):
        return len(self.positive_counts)

    def threshold(self, quantile, min_days):
        if self.observed_days < min_days:
            return None
        return percentile(self.positive_counts, quantile, leading_zeros=self.window_days - self.observed_days)

    def observe(self, alert_day, follow_days, threshold):
        evaluable = _evaluable(alert_day, threshold)
        points = []
        peak_visits = 0
        peak_day = first_hit_day = None
        if alert_day is not None:
            for offset in range(follow_days + 1):
                day = alert_day + timedelta(days=offset)
                visits = self.daily.get(day, 0)
                points.append({'day': day.isoformat(), 'visits': visits})
                if visits > peak_visits:
                    peak_day, peak_visits = day, visits
                if evaluable and first_hit_day is None and visits >= threshold:
                    first_hit_day = day
        lead = (first_hit_day - alert_day).days if first_hit_day is not None else None
        outcome = 'insufficient'
        if evaluable:
            outcome = 'hit' if first_hit_day is not None else 'false_alarm'
        return AlertObservation(
            threshold, evaluable, points, peak_visits, peak_day, first_hit_day, lead,
            lead * 24 if lead is not None else None, peak_visits / threshold if evaluable else None,
            outcome,
        )


@dataclass(frozen=True)
class AlertCase:
    """单条预警的本地评估日与基线。明细时间仍按原记录格式展示。"""

    id: int
    alert_date: datetime | None
    day: date | None
    location: str
    alert_type: str | None
    alert_level: str | None
    description: str | None
    baseline: VisitBaseline
    affected_communities_count: int
    disease_corr: dict

    def detail(self, observation: AlertObservation) -> dict:
        severity, certainty, urgency = alert_cap_semantics(self.alert_level, self.alert_type, self.description)
        return {
            'id': self.id,
            'alert_time_text': self.alert_date.strftime('%Y-%m-%d %H:%M') if self.alert_date else '--',
            'alert_day': self.day,
            'location': self.location,
            'alert_type': self.alert_type or '--',
            'alert_level': self.alert_level or '--',
            'description': self.description or '--',
            'threshold': observation.threshold,
            'threshold_source': self.baseline.label,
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
            'using_global': self.baseline.is_global,
            'window_points': observation.window_points,
        }


def alert_cap_semantics(alert_level, alert_type, description):
    level_text = str(alert_level or '')
    type_text = str(alert_type or '')
    desc_text = str(description or '')
    merged_cn = f"{level_text}{type_text}{desc_text}"
    merged_low = merged_cn.lower()

    if any(token in merged_cn for token in ['红', '极端', '特别严重']) or 'extreme' in merged_low:
        severity = 'Extreme'
    elif any(token in merged_cn for token in ['橙', '严重']) or 'severe' in merged_low:
        severity = 'Severe'
    elif any(token in merged_cn for token in ['黄', '中度']) or 'moderate' in merged_low:
        severity = 'Moderate'
    elif any(token in merged_cn for token in ['蓝', '阈值', '提醒']) or 'minor' in merged_low:
        severity = 'Minor'
    else:
        severity = 'Unknown'

    if any(token in merged_cn for token in ['已发生', '正在', '实况']) or 'observed' in merged_low:
        certainty = 'Observed'
    elif any(token in merged_cn for token in ['预计', '将', '可能出现']) or 'likely' in merged_low:
        certainty = 'Likely'
    elif 'possible' in merged_low or '可能' in merged_cn:
        certainty = 'Possible'
    elif 'unlikely' in merged_low or '不太可能' in merged_cn:
        certainty = 'Unlikely'
    else:
        certainty = 'Possible' if severity != 'Unknown' else 'Unknown'

    if severity in {'Extreme', 'Severe'}:
        urgency = 'Immediate'
    elif certainty in {'Observed', 'Likely'}:
        urgency = 'Expected'
    else:
        urgency = 'Future'

    return severity, certainty, urgency


def impact_bucket_from_severity(severity):
    if severity in {'Extreme', 'Severe'}:
        return 'high'
    if severity == 'Moderate':
        return 'medium'
    return 'low'


def likelihood_bucket_from_certainty(certainty):
    if certainty in {'Observed', 'Likely'}:
        return 'high'
    if certainty == 'Possible':
        return 'medium'
    return 'low'


def action_from_alert_semantics(severity, certainty, urgency):
    if severity in {'Extreme', 'Severe'} and urgency in {'Immediate', 'Expected'} and certainty in {'Observed', 'Likely'}:
        return '立即行动'
    if severity in {'Moderate', 'Severe'} and certainty in {'Possible', 'Likely', 'Observed'}:
        return '准备干预'
    if severity == 'Minor':
        return '加强观察'
    return '持续观察'


def safe_ratio(numerator, denominator):
    if denominator is None or denominator == 0:
        return None
    return numerator / denominator


def compute_contingency_scores(hit_count, false_alarm_count, miss_count, correct_negative_count):
    total = hit_count + false_alarm_count + miss_count + correct_negative_count
    pod = safe_ratio(hit_count, hit_count + miss_count)
    far = safe_ratio(false_alarm_count, hit_count + false_alarm_count)
    csi = safe_ratio(hit_count, hit_count + false_alarm_count + miss_count)
    accuracy = safe_ratio(hit_count + correct_negative_count, total)
    bias = safe_ratio(hit_count + false_alarm_count, hit_count + miss_count)
    pofd = safe_ratio(false_alarm_count, false_alarm_count + correct_negative_count)
    tss = (pod - pofd) if pod is not None and pofd is not None else None
    f1 = safe_ratio(2 * hit_count, 2 * hit_count + false_alarm_count + miss_count)

    random_hit = None
    ets = None
    if total > 0:
        random_hit = ((hit_count + false_alarm_count) * (hit_count + miss_count)) / total
        denominator = hit_count + false_alarm_count + miss_count - random_hit
        if denominator > 0:
            ets = (hit_count - random_hit) / denominator

    hss_denominator = (
        (hit_count + miss_count) * (miss_count + correct_negative_count) +
        (hit_count + false_alarm_count) * (false_alarm_count + correct_negative_count)
    )
    hss = None
    if hss_denominator > 0:
        hss = (2 * (hit_count * correct_negative_count - false_alarm_count * miss_count)) / hss_denominator

    return {
        'pod': pod,
        'far': far,
        'csi': csi,
        'accuracy': accuracy,
        'bias': bias,
        'pofd': pofd,
        'tss': tss,
        'f1': f1,
        'ets': ets,
        'hss': hss,
        'random_hit': random_hit
    }


def certainty_to_probability(certainty):
    mapping = {
        'Observed': 0.95,
        'Likely': 0.80,
        'Possible': 0.60,
        'Unlikely': 0.35,
        'Unknown': 0.50
    }
    return mapping.get(certainty, 0.50)


def _evaluable(day, threshold):
    return day is not None and threshold is not None and threshold > 0


class AlertEvaluation:
    """同一报表各预警共用基线和阈值。所有中间结果只在本次计算内有效。"""

    def __init__(self, report):
        self.report = report
        self._thresholds: dict[tuple[str, bool, float], float | None] = {}

    def _threshold(self, baseline, quantile):
        # 同一报表内窗口与最小天数固定。县域回退与同名的本地样本必须分开。
        key = (baseline.key, baseline.is_global, quantile)
        if key not in self._thresholds:
            self._thresholds[key] = baseline.threshold(quantile, self.report.min_days)
        return self._thresholds[key]

    def observations(self):
        for alert in self.report.alerts:
            threshold = self._threshold(alert.baseline, self.report.threshold_q)
            yield alert, alert.baseline.observe(alert.day, self.report.follow_days, threshold)

    def hit_at(self, alert, peak_visits, quantile):
        threshold = self._threshold(alert.baseline, quantile)
        return peak_visits >= threshold if _evaluable(alert.day, threshold) else None

    def evaluate_days(self, alert_days_by_key, quantile, *, include_events):
        """同一基线同一天只计一次。无记录日计入完整窗口，但不会超过正阈值。"""
        report = self.report
        window_days = (report.end - report.start).days + 1
        hit = false_alarm = miss = total = 0
        events = []
        for key, days in alert_days_by_key.items():
            baseline = report.samples.for_event(key)
            if baseline is None:
                continue
            threshold = self._threshold(baseline, quantile)
            if threshold is None or threshold <= 0:
                continue
            warned = set()
            for start in days:
                for offset in range(report.follow_days + 1):
                    day = start + timedelta(days=offset)
                    if report.start <= day <= report.end:
                        warned.add(day)
            observed = {
                day for day, visits in baseline.daily.items()
                if report.start <= day <= report.end and visits >= threshold
            }
            matches = len(warned & observed)
            hit += matches
            miss += len(observed) - matches
            false_alarm += len(warned) - matches
            total += window_days
            if include_events:
                for day in sorted(observed):
                    events.append({
                        'date': day, 'date_text': day.strftime('%Y-%m-%d'),
                        'location': baseline.label, 'visits': baseline.daily[day],
                        'threshold': threshold, 'warned': day in warned,
                    })
        counts = {
            'hit': hit, 'false_alarm': false_alarm, 'miss': miss,
            'correct_negative': total - hit - false_alarm - miss, 'total': total,
        }
        return counts, events


def daily_trend(report, rows, events, *, show_coverage):
    """调用方分别传入历史筛选结果或可核验结果，空白日期补零。"""
    labels = []
    count = (report.end - report.start).days + 1
    for offset in range(count):
        labels.append((report.start + timedelta(days=offset)).strftime('%m-%d'))
    alerts, hits = [0] * count, [0] * count
    observed, warned = [0] * count, [0] * count
    for row in rows:
        if row['alert_day'] is not None:
            index = (row['alert_day'] - report.start).days
            if 0 <= index < count:
                alerts[index] += 1
                if row['outcome'] == 'hit':
                    hits[index] += 1
    for event in events:
        index = (event['date'] - report.start).days
        observed[index] += 1
        if show_coverage and event['warned']:
            warned[index] += 1
    trend = {'labels': labels, 'alerts': alerts, 'hits': hits, 'events': observed}
    if show_coverage:
        trend['warned_events'] = warned
    return trend
