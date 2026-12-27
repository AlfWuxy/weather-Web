"""管理后台病例统计及其图表数据。"""
from core.db_models import Community, MedicalRecord, User, WeatherAlert
from core.extensions import db


def _visit_month(dialect):
    if dialect == 'postgresql':
        return db.func.to_char(MedicalRecord.visit_time, 'YYYY-MM')
    if dialect == 'mysql':
        return db.func.date_format(MedicalRecord.visit_time, '%Y-%m')
    return db.func.strftime('%Y-%m', MedicalRecord.visit_time)


def _monthly_counts(visits):
    month = _visit_month(db.engine.dialect.name)
    rows = visits.with_entities(month.label('month'), db.func.count(MedicalRecord.id)).filter(
        MedicalRecord.visit_time.isnot(None)
    ).group_by(month).order_by(month).all()
    return [label for label, count in rows if label], [count for label, count in rows if label]


def _disease_counts(visits, limit=None):
    disease = MedicalRecord.disease_category
    count = db.func.count(MedicalRecord.id)
    ranked = visits.with_entities(disease, count).filter(disease.isnot(None)).group_by(disease).order_by(count.desc())
    if limit is not None:
        ranked = ranked.limit(limit)
    rows = ranked.all()
    return [name for name, count in rows], [count for name, count in rows]


def _row_count(model, *filters):
    return db.session.query(db.func.count()).select_from(model).filter(*filters).scalar()


def dashboard_statistics(active_alert_since):
    """仪表板按全部病历统计月份和前十种疾病。"""
    result = {
        'total_users': _row_count(User),
        'total_records': _row_count(MedicalRecord),
        'total_communities': _row_count(Community),
        'active_alerts': _row_count(WeatherAlert, WeatherAlert.alert_date >= active_alert_since),
    }
    result['month_labels'], result['month_trend'] = _monthly_counts(MedicalRecord.query)
    result['disease_labels'], result['disease_counts'] = _disease_counts(MedicalRecord.query, limit=10)
    return result


def _age_distribution(visits):
    age = MedicalRecord.age
    bands = [(18, '0-18岁'), (35, '19-35岁'), (50, '36-50岁'), (65, '51-65岁')]
    oldest = '65岁以上'
    group = db.case(*[(age <= upper, label) for upper, label in bands], else_=oldest)
    counts = {label: 0 for upper, label in bands}
    counts[oldest] = 0
    counts.update(visits.with_entities(group, db.func.count(MedicalRecord.id)).filter(
        age.isnot(None)
    ).group_by(group).all())
    return list(counts), list(counts.values())


def _community_distribution(period):
    community, gender = MedicalRecord.community, MedicalRecord.gender
    count = db.func.count(MedicalRecord.id)
    known = period.filter(community.isnot(None))
    rows = known.with_entities(community, count).group_by(community).all()
    labels = [name for name, count in rows]
    counts = [count for name, count in rows]
    by_gender = {name: {'male': 0, 'female': 0} for name in labels}
    if labels:
        # 社区总数含性别缺失或其他值；分性别图仅显示数据库原值恰为“男”或“女”的病例。
        keys = {'男': 'male', '女': 'female'}
        genders = known.with_entities(community, gender, count).filter(gender.in_(keys)).group_by(community, gender)
        for name, value, subtotal in genders:
            if name in by_gender and value in keys:
                by_gender[name][keys[value]] = subtotal
    return labels, counts, by_gender


def record_statistics(start_date, end_date, community_filter):
    """社区间对比使用同一日期窗口，病例明细图另按所选村庄缩小范围。"""
    period = MedicalRecord.query
    if start_date is not None:
        period = period.filter(MedicalRecord.visit_time >= start_date)
    if end_date is not None:
        period = period.filter(MedicalRecord.visit_time <= end_date)
    selected = period.filter(MedicalRecord.community == community_filter) if community_filter else period

    disease_labels, disease_counts = _disease_counts(selected)
    age_labels, age_counts = _age_distribution(selected)
    gender = MedicalRecord.gender
    gender_stats = selected.with_entities(gender, db.func.count(MedicalRecord.id)).filter(
        gender.isnot(None)
    ).group_by(gender).all()
    community_labels, community_counts, community_gender_stats = _community_distribution(period)
    month_labels, month_counts = _monthly_counts(selected)

    # 图例和下拉共用登记顺序，避免较窄的投影因覆盖索引变成按名称排列。
    catalog = db.session.query(Community.name, Community.vulnerability_index).order_by(Community.id).all()
    return {
        'disease_labels': disease_labels,
        'disease_counts': disease_counts,
        'total_filtered': sum(disease_counts),
        'age_labels': age_labels,
        'age_counts': age_counts,
        'gender_stats': gender_stats,
        'community_labels': community_labels,
        'community_counts': community_counts,
        'community_gender_stats': community_gender_stats,
        'month_labels': month_labels,
        'month_counts': month_counts,
        'all_communities': catalog,
        'community_risk_labels': [row.name for row in catalog],
        'community_risk_values': [row.vulnerability_index or 0 for row in catalog],
    }
