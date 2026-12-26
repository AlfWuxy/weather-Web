"""历史预警文字、实况窗口及命中统计的评估口径。"""
from dataclasses import dataclass
from datetime import date, timedelta

from core.db_models import MedicalRecord, WeatherAlert
from core.extensions import db
from core.time_utils import date_to_utc_end, date_to_utc_start, today_local, utc_to_local_date
from services.analysis_statistics import percentile
from utils.parsers import bounded_int, parse_date
from utils.validators import sanitize_input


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

    def observe(self, alert_day, follow_days, quantile, min_days):
        threshold = self.threshold(quantile, min_days)
        evaluable = alert_day is not None and threshold is not None and threshold > 0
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


class VisitBaselines:
    """一次读取就诊窗口，为两种报表提供同一份本地与县域对照样本。"""

    def __init__(self, records, start, end):
        by_location: dict[str, dict[date, int]] = {}
        county: dict[date, int] = {}
        for record in records:
            day = utc_to_local_date(record.visit_time)
            if day is None:
                continue
            key = (record.community or '').strip() or '未知'
            daily = by_location.setdefault(key, {})
            daily[day] = daily.get(day, 0) + 1
            county[day] = county.get(day, 0) + 1
        window_days = max(0, (end - start).days + 1)

        def baseline(key, label, counts, is_global=False):
            values = sorted(count for day, count in counts.items() if start <= day <= end)
            return VisitBaseline(key, label, is_global, counts, values, window_days)

        self.locations = {key: baseline(key, key, counts) for key, counts in by_location.items()}
        self.county = baseline('__GLOBAL__', '全局基线', county, True)

    @classmethod
    def load(cls, start_date, end_date, follow_days):
        start = start_date - timedelta(days=follow_days)
        end = end_date + timedelta(days=follow_days)
        records = MedicalRecord.query.filter(
            MedicalRecord.visit_time >= date_to_utc_start(start),
            MedicalRecord.visit_time <= date_to_utc_end(end),
        ).with_entities(MedicalRecord.community, MedicalRecord.visit_time).all()
        return cls(records, start, end)

    def for_location(self, label):
        return self.locations.get(label, self.county)

    def for_event(self, key):
        return self.county if key == '__GLOBAL__' else self.locations.get(key)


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
    elif severity == 'Unknown':
        urgency = 'Future'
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


def compute_date_overlap(start_a, end_a, start_b, end_b):
    if not all([start_a, end_a, start_b, end_b]):
        return None, None, False
    overlap_start = max(start_a, start_b)
    overlap_end = min(end_a, end_b)
    return overlap_start, overlap_end, overlap_start <= overlap_end


def load_alert_date_coverage():
    """分别聚合预警与就诊的 UTC 起止时刻，再按应用时区取本地日期。"""
    def local_bounds(column):
        first, last = db.session.query(db.func.min(column), db.func.max(column)).filter(column.isnot(None)).one()
        return utc_to_local_date(first), utc_to_local_date(last)

    alert_min, alert_max = local_bounds(WeatherAlert.alert_date)
    record_min, record_max = local_bounds(MedicalRecord.visit_time)
    start, end, exists = compute_date_overlap(alert_min, alert_max, record_min, record_max)
    return {
        'has_overlap': exists, 'overlap_start': start, 'overlap_end': end,
        'alert_min': alert_min, 'alert_max': alert_max, 'record_min': record_min, 'record_max': record_max,
    }


def resolve_alert_report_window(start_raw, end_raw, latest_alert, *, auto_days, default_days):
    """无日期输入时定位最近预警；已填写的无效日期沿用手动窗口的缺省值。"""
    if not start_raw and not end_raw and latest_alert is not None:
        return latest_alert - timedelta(days=auto_days), latest_alert, True, False
    end = parse_date(end_raw) or today_local()
    start = parse_date(start_raw) or end - timedelta(days=default_days)
    if start > end:
        return end, start, False, True
    return start, end, False, False


def _filtered_alerts(start, end, location, alert_type, level, *, history):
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
    columns = [WeatherAlert.id, WeatherAlert.alert_date, WeatherAlert.location, WeatherAlert.alert_type,
               WeatherAlert.alert_level, WeatherAlert.description]
    if history:
        columns.extend([WeatherAlert.affected_communities, WeatherAlert.disease_correlation])
    return (query.with_entities(*columns).order_by(WeatherAlert.alert_date.desc()).all(),
            options(WeatherAlert.alert_type), options(WeatherAlert.alert_level))


class AlertReport:
    """读取一个报表窗口。两个管理员页面共享筛选、选项和样本，历史页还需要两列详情。"""

    def __init__(self, values, *, history):
        self.location = sanitize_input(values.get('location'), max_length=100)
        self.alert_type = sanitize_input(values.get('alert_type'), max_length=60)
        self.alert_level = sanitize_input(values.get('alert_level'), max_length=30)
        self.follow_days = bounded_int(values.get('follow_days'), 3, minimum=1, maximum=7)
        self.min_days = bounded_int(values.get('min_days'), 7, minimum=3, maximum=45)
        self.threshold_q = threshold_quantile(values.get('threshold_q'))
        self.coverage = load_alert_date_coverage()
        self.start, self.end, self.auto_range, self.date_swapped = resolve_alert_report_window(
            values.get('start_date'), values.get('end_date'), self.coverage['alert_max'],
            auto_days=60 if history else 90, default_days=30 if history else 90,
        )
        self.alerts, self.type_options, self.level_options = _filtered_alerts(
            self.start, self.end, self.location, self.alert_type, self.alert_level, history=history,
        )
        self.samples = VisitBaselines.load(self.start, self.end, self.follow_days)
