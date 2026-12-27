"""预警报表的筛选、时区转换和数据库投影。"""
from datetime import date, timedelta

from core.db_models import MedicalRecord, WeatherAlert
from core.extensions import db
from core.time_utils import date_to_utc_end, date_to_utc_start, today_local, utc_to_local_date
from services.alert_evaluation import AlertCase, VisitBaseline, threshold_quantile
from utils.parsers import bounded_int, parse_date, safe_json_loads
from utils.validators import sanitize_input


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


def _history_field(value, expected):
    if isinstance(value, expected):
        return value
    # 旧明细先去掉全角等 Unicode 空白。二进制列不作为 JSON 文本解码。
    parsed = safe_json_loads(str(value).strip(), None)
    return parsed if isinstance(parsed, expected) else expected()


def _alert_case(record, samples, *, history):
    location = (record.location or '').strip() or '未知'
    return AlertCase(
        id=record.id, alert_date=record.alert_date, day=utc_to_local_date(record.alert_date),
        location=location, alert_type=record.alert_type, alert_level=record.alert_level,
        description=record.description, baseline=samples.for_location(location),
        affected_communities_count=len(_history_field(record.affected_communities, list)) if history else 0,
        disease_corr=_history_field(record.disease_correlation, dict) if history else {},
    )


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
        records, self.type_options, self.level_options = _filtered_alerts(
            self.start, self.end, self.location, self.alert_type, self.alert_level, history=history,
        )
        self.samples = VisitBaselines.load(self.start, self.end, self.follow_days)
        self.alerts = [_alert_case(record, self.samples, history=history) for record in records]
