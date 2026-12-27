"""用临时 SQLite 的真实后台页面核对统计口径、顺序与读取字段。"""
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import pytest
from flask import template_rendered
from sqlalchemy import event, select, text
from sqlalchemy.dialects import mysql, postgresql, sqlite

from core.db_models import Community, MedicalRecord, User, WeatherAlert


def _page(client, path, **filters):
    reports = []

    def capture(sender, template, context, **extra):
        reports.append((template.name, context.copy()))

    with template_rendered.connected_to(capture, client.application):
        response = client.get(path, query_string=filters)
    assert response.status_code == 200
    # 后台页面应直接使用聚合值绘图，不应在控制台重复打印它们。
    assert not re.search(r'\bconsole\.(?:log|info|debug|table)\s*\(', response.get_data(as_text=True))
    (template, report), = reports
    assert template == ('admin_dashboard.html' if path == '/admin' else 'admin_statistics.html')
    return report


@contextmanager
def _reads(session):
    reads = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        sql = ' '.join(statement.lower().split())
        if sql.startswith('select '):
            reads.append(sql)

    engine = session.get_bind()
    event.listen(engine, 'before_cursor_execute', capture)
    try:
        yield reads
    finally:
        event.remove(engine, 'before_cursor_execute', capture)


@pytest.fixture
def visits(db_session):
    first = datetime(2025, 1, 31)
    last = datetime(2025, 2, 1, 23, 59, 59)
    rows = [
        (first, 'Z村', '甲类', 18, '男'),
        (first, 'Z村', '甲类', 19, '女'),
        (first, 'Z村', '甲类', 35, 'male'),
        (first, 'Z村', '乙类', 36, '男 '),
        (last, 'Z村', '乙类', 50, None),
        (last, 'Z村', '', 51, '女'),
        (last, 'Z村', None, 65, ''),
        (last, 'Z村', None, 66, '男'),
        (last, 'Z村', None, None, '未知'),
        (first, 'A村', '其他村病例', None, '女'),
        (first, '未登记村', None, None, '男'),
        (first, '', None, None, '男士'),
        (first, None, '无村病例', None, '女'),
        (first - timedelta(microseconds=1), 'Z村', '窗口之前', 70, '女'),
        (last + timedelta(microseconds=1), 'Z村', '窗口之后', 70, '女'),
        (None, 'Z村', '时间缺失', 70, '女'),
    ]
    db_session.add_all([
        Community(name='Z村', vulnerability_index=0.75),
        Community(name='A村'),
        Community(name='M村', vulnerability_index=0.25),
    ])
    db_session.add_all([
        MedicalRecord(visit_time=at, community=community, disease_category=disease, age=age, gender=gender)
        for at, community, disease, age, gender in rows
    ])
    db_session.execute(text('CREATE INDEX ix_test_visit ON medical_records (visit_time, community, disease_category)'))
    db_session.execute(text('CREATE INDEX ix_test_catalog ON communities (name, vulnerability_index)'))
    db_session.commit()


def test_statistics_keeps_each_charts_population_and_catalog_order(admin_client, visits):
    report = _page(admin_client, '/admin/statistics', start_date='2025-01-31', end_date='2025-02-01',
                   community=' Z村 ')
    assert (report['start_date_str'], report['end_date_str'], report['community_filter']) == (
        '2025-01-31', '2025-02-01', 'Z村')
    assert (report['disease_labels'], report['disease_counts'], report['total_filtered']) == (
        ['甲类', '乙类', ''], [3, 2, 1], 6)
    assert report['age_labels'] == ['0-18岁', '19-35岁', '36-50岁', '51-65岁', '65岁以上']
    assert report['age_counts'] == [1, 2, 2, 2, 1]
    assert dict(report['gender_stats']) == {'男': 2, '女': 2, 'male': 1, '男 ': 1, '': 1, '未知': 1}
    assert (report['month_labels'], report['month_counts']) == (['2025-01', '2025-02'], [4, 5])
    assert (report['community_labels'], report['community_counts']) == (['', 'A村', 'Z村', '未登记村'], [1, 1, 9, 1])
    assert report['community_gender_stats'] == {
        '': {'male': 0, 'female': 0}, 'A村': {'male': 0, 'female': 1},
        'Z村': {'male': 2, 'female': 2}, '未登记村': {'male': 1, 'female': 0},
    }
    assert [c.name for c in report['all_communities']] == report['community_risk_labels'] == ['Z村', 'A村', 'M村']
    assert report['community_risk_values'] == [0.75, 0, 0.25]


def test_statistics_without_dates_and_with_an_empty_date_window(admin_client, visits):
    all_dates = _page(admin_client, '/admin/statistics', community='Z村')
    assert all_dates['total_filtered'] == 9
    assert all_dates['month_counts'] == [5, 6]
    assert {'时间缺失', '窗口之前', '窗口之后'} <= set(all_dates['disease_labels'])

    empty = _page(admin_client, '/admin/statistics', start_date='2025-02-02', end_date='2025-01-31')
    assert empty['disease_labels'] == empty['month_labels'] == empty['gender_stats'] == empty['community_labels'] == []
    assert empty['age_counts'] == [0] * 5
    assert empty['total_filtered'] == 0 and empty['community_gender_stats'] == {}
    assert empty['community_risk_labels'] == ['Z村', 'A村', 'M村']


def test_dashboard_top_ten_and_statistics_full_ranking_with_ties(admin_client, db_session, monkeypatch):
    now = datetime(2025, 3, 1, 12, tzinfo=timezone.utc)
    monkeypatch.setattr('blueprints.admin.utcnow', lambda: now)
    # 同一时刻出现 9 个频次不同的分类，以及在第十名并列的 3 个分类。
    names = [f'分组-{n}' for n in range(2, 11) for _ in range(n)] + ['并列-Z', '并列-A', '并列-M']
    db_session.add_all([MedicalRecord(visit_time=now, disease_category=name) for name in names])
    db_session.add(MedicalRecord())
    db_session.add(Community(name='合成村'))
    cutoff = now - timedelta(days=1)
    db_session.add_all([WeatherAlert(alert_date=at) for at in (cutoff - timedelta(microseconds=1), cutoff, now)])
    db_session.execute(text('CREATE INDEX ix_test_category ON medical_records (disease_category, visit_time)'))
    db_session.commit()
    # 两个页面原来各自在数据库排序；同频次时有无限额可影响 SQLite 的输出顺序。
    ranking = ('SELECT disease_category, count(id) FROM medical_records WHERE disease_category IS NOT NULL '
               'GROUP BY disease_category ORDER BY count(id) DESC')
    expected_top = db_session.execute(text(ranking + ' LIMIT 10')).all()
    expected_all = db_session.execute(text(ranking)).all()

    dashboard = _page(admin_client, '/admin')
    assert dashboard['total_users'] == db_session.scalar(text('SELECT count(*) FROM users'))
    assert (dashboard['total_records'], dashboard['total_communities'], dashboard['active_alerts']) == (58, 1, 2)
    assert (dashboard['month_labels'], dashboard['month_trend']) == (['2025-03'], [57])
    assert list(zip(dashboard['disease_labels'], dashboard['disease_counts'])) == expected_top
    stats = _page(admin_client, '/admin/statistics')
    assert list(zip(stats['disease_labels'], stats['disease_counts'])) == expected_all
    assert stats['total_filtered'] == 57 and len(stats['disease_labels']) == 12


@pytest.mark.parametrize('role', [None, 'user', 'caregiver', 'community'])
def test_admin_reports_reject_other_roles_before_reading_records(client, db_session, role):
    if role:
        actor = User(username='synthetic-role', role=role, password_hash='unused')
        db_session.add(actor)
        db_session.commit()
        with client.session_transaction() as session:
            session['_user_id'] = str(actor.id)
            session['_fresh'] = True
    for path in ('/admin', '/admin/statistics'):
        with _reads(db_session) as reads:
            response = client.get(path)
        assert response.status_code == 302
        assert urlsplit(response.location).path == ('/dashboard' if role else '/login')
        assert all('from medical_records' not in sql for sql in reads)


@pytest.mark.parametrize(('path', 'max_record_queries'), [('/admin', 3), ('/admin/statistics', 6)])
def test_admin_statistics_selects_only_aggregate_inputs(admin_client, db_session, visits, path, max_record_queries):
    with _reads(db_session) as reads:
        _page(admin_client, path)
    records = [sql for sql in reads if 'from medical_records' in sql]
    assert 0 < len(records) <= max_record_queries
    fields = {'id', 'visit_time', 'disease_category'}
    if path == '/admin/statistics':
        fields.update({'age', 'gender', 'community'})
    for sql in records:
        assert 'count(' in sql
        assert set(re.findall(r'medical_records\.([a-z_]+)', sql)) <= fields
    # 公共导航另取一次 name；统计页的下拉与脆弱性图共用同一份社区目录。
    catalogs = [sql for sql in reads if 'from communities' in sql and 'communities.vulnerability_index' in sql]
    assert len(catalogs) == (1 if path == '/admin/statistics' else 0)
    for sql in catalogs:
        projection = sql.split(' from ', 1)[0]
        assert set(re.findall(r'communities\.([a-z_]+)', projection)) == {'name', 'vulnerability_index'}
    for sql in reads:
        if 'count(' in sql and 'from users' in sql:
            assert set(re.findall(r'users\.([a-z_]+)', sql)) <= {'id'}
        if 'count(' in sql and 'from weather_alerts' in sql:
            assert set(re.findall(r'weather_alerts\.([a-z_]+)', sql)) <= {'id', 'alert_date'}


@pytest.mark.parametrize(('dialect', 'expression'), [
    (sqlite.dialect(), "strftime('%Y-%m', medical_records.visit_time)"),
    (postgresql.dialect(paramstyle='named'), "to_char(medical_records.visit_time, 'YYYY-MM')"),
    (mysql.dialect(paramstyle='named'), "date_format(medical_records.visit_time, '%Y-%m')"),
])
def test_month_expression_compiles_for_project_dialects(dialect, expression):
    from services.admin_statistics import _visit_month

    month = _visit_month(dialect.name)
    grouped = select(month).group_by(month).order_by(month)
    sql = str(grouped.compile(dialect=dialect, compile_kwargs={'literal_binds': True}))
    assert f'SELECT {expression}' in sql
    assert f'GROUP BY {expression} ORDER BY {expression}' in sql
