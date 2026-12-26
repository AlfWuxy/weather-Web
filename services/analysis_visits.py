"""读取暴露分析用到的就诊字段，按原有分层和本地日期汇总。"""
from core.db_models import MedicalRecord
from core.time_utils import date_to_utc_end, date_to_utc_start, utc_to_local_date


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


def _matches_stratum(row, stratum):
    if stratum == 'elderly':
        return row.age is not None and row.age >= 65
    if stratum == 'non_elderly':
        return row.age is not None and row.age < 65
    if stratum in {'male', 'female'}:
        return _normalize_gender(row.gender) == stratum
    return True


def _visit_rows(start_date, end_date, community_filter, disease_filter, stratum, *, include_community=False):
    columns = [MedicalRecord.visit_time]
    if include_community:
        columns.append(MedicalRecord.community)
    if stratum in {'elderly', 'non_elderly'}:
        columns.append(MedicalRecord.age)
    elif stratum in {'male', 'female'}:
        columns.append(MedicalRecord.gender)

    query = MedicalRecord.query.with_entities(*columns).filter(
        MedicalRecord.visit_time.isnot(None),
        MedicalRecord.visit_time >= date_to_utc_start(start_date),
        MedicalRecord.visit_time <= date_to_utc_end(end_date),
    )
    if community_filter:
        query = query.filter(MedicalRecord.community == community_filter)
    if disease_filter:
        query = query.filter(MedicalRecord.disease_category == disease_filter)

    for row in query.yield_per(500):
        if _matches_stratum(row, stratum):
            yield row


def daily_visit_counts(start_date, end_date, community_filter, disease_filter, stratum='all'):
    """历史、热图与滞后页共用的本地就诊日计数。"""
    counts = {}
    for row in _visit_rows(start_date, end_date, community_filter, disease_filter, stratum):
        day = utc_to_local_date(row.visit_time)
        counts[day] = counts.get(day, 0) + 1
    return counts


def iter_community_visit_days(start_date, end_date, disease_filter, stratum):
    """社区对比跨全部社区，原始社区名称交由该页归组。"""
    rows = _visit_rows(start_date, end_date, None, disease_filter, stratum, include_community=True)
    for row in rows:
        yield row.community, utc_to_local_date(row.visit_time)
