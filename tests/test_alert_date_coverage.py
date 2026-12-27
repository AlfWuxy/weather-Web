"""后台预警报表的日期窗口、数据覆盖和查询次数。"""
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from urllib.parse import urlsplit

import pytest
from flask import template_rendered
from sqlalchemy import event

from core.db_models import MedicalRecord, WeatherAlert


PAGES = [('/alerts/history', 60, 30), ('/alerts/accuracy', 90, 90)]
AUTO_NOTE = '已自动定位到最近有预警记录的时间区间'
SWAPPED_NOTE = '开始日期晚于结束日期，系统已自动交换'


@contextmanager
def _report_queries(session):
    queries = []
    engine = session.get_bind()

    def capture(conn, cursor, statement, parameters, context, executemany):
        sql = ' '.join(statement.lower().split())
        if sql.startswith('select') and ('from weather_alerts' in sql or 'from medical_records' in sql):
            queries.append(sql)

    event.listen(engine, 'before_cursor_execute', capture)
    try:
        yield queries
    finally:
        event.remove(engine, 'before_cursor_execute', capture)


def _open_report(client, path, query=None):
    report = {}

    def capture(sender, template, context, **extra):
        report.update(context)

    with template_rendered.connected_to(capture, client.application):
        response = client.get(path, query_string=query)
    assert response.status_code == 200
    return report


def _overlap(page, report):
    if page == '/alerts/accuracy':
        data = report['overlap_meta']
        exists = data['has_overlap']
    else:
        data = report['data_summary']
        exists = data['ground_truth_overlap']
    return data['overlap_start'], data['overlap_end'], exists


@pytest.mark.parametrize(('page', 'auto_days', 'default_days'), PAGES)
@pytest.mark.parametrize('automatic', [True, False])
def test_page_reads_both_global_extremes_once_and_uses_local_dates(
    admin_client, db_session, page, auto_days, default_days, automatic
):
    admin_client.application.config['APP_TIMEZONE'] = 'America/Los_Angeles'
    db_session.add_all([
        WeatherAlert(alert_date=datetime(2026, 1, 2, 1), location='甲'),
        WeatherAlert(alert_date=datetime(2026, 1, 5, 1), location='乙'),
        MedicalRecord(visit_time=datetime(2026, 1, 5, 7), community='甲'),
        MedicalRecord(visit_time=datetime(2026, 1, 8, 1), community='乙'),
        MedicalRecord(visit_time=None),
    ])
    db_session.commit()
    query = {'location': '无匹配社区'}
    if not automatic:
        query['end_date'] = '2026-01-04'
    with _report_queries(db_session) as queries:
        report = _open_report(admin_client, page, query)
    end = date(2026, 1, 4)
    assert report['end_date'] == end.isoformat()
    assert report['start_date'] == (end - timedelta(days=auto_days if automatic else default_days)).isoformat()
    assert (AUTO_NOTE in report['data_notes']) == automatic
    # 最晚预警与最早就诊的 UTC 时刻相差六小时，却在同一个本地日。
    assert _overlap(page, report) == (end, end, True)
    if page == '/alerts/accuracy':
        assert report['overlap_meta'] == {
            'alert_min': date(2026, 1, 1), 'alert_max': end, 'record_min': end, 'record_max': date(2026, 1, 7),
            'has_overlap': True, 'overlap_start': end, 'overlap_end': end,
        }
    aggregate_queries = [sql for sql in queries if 'min(' in sql or 'max(' in sql]
    assert len(aggregate_queries) == 2, aggregate_queries
    detail, = [sql for sql in queries if 'weather_alerts.description' in sql]
    for field in ('affected_communities', 'disease_correlation'):
        assert (f'weather_alerts.{field}' in detail) == (page == '/alerts/history')
    for column in ('weather_alerts.alert_date', 'medical_records.visit_time'):
        assert any(f'min({column})' in sql and f'max({column})' in sql for sql in aggregate_queries)


@pytest.mark.parametrize(('page', 'auto_days', 'default_days'), PAGES)
def test_missing_tables_and_missing_invalid_or_reversed_window(
    admin_client, db_session, monkeypatch, page, auto_days, default_days
):
    today = date(2026, 2, 8)
    monkeypatch.setattr('core.time_utils.now_local', lambda: datetime(2026, 2, 8, 12))
    for records_only in (False, True):
        if records_only:
            db_session.add(MedicalRecord(visit_time=datetime(2026, 1, 1, 8)))
            db_session.commit()
        report = _open_report(admin_client, page)
        assert report['start_date'] == (today - timedelta(days=default_days)).isoformat()
        assert report['end_date'] == today.isoformat()
        assert _overlap(page, report) == (None, None, False)
        assert AUTO_NOTE not in report['data_notes']
        assert all('无重叠' not in note for note in report['data_notes'])

    db_session.add(WeatherAlert(alert_date=datetime(2026, 1, 6, 8), location='样本社区'))
    db_session.commit()
    cases = [
        ({'start_date': '无效'}, today - timedelta(days=default_days), today, False),
        ({'start_date': '2026-02-01'}, date(2026, 2, 1), today, False),
        ({'start_date': '2026-02-03', 'end_date': '2026-02-01'}, date(2026, 2, 1), date(2026, 2, 3), True),
    ]
    for query, start, end, swapped in cases:
        report = _open_report(admin_client, page, query)
        assert (report['start_date'], report['end_date']) == (start.isoformat(), end.isoformat())
        assert (SWAPPED_NOTE in report['data_notes']) == swapped
        assert AUTO_NOTE not in report['data_notes']
        assert _overlap(page, report) == (date(2026, 1, 6), date(2026, 1, 1), False)
        assert any('无重叠' in note for note in report['data_notes'])


@pytest.mark.parametrize(('page', 'auto_days', 'default_days'), PAGES)
def test_alert_only_auto_window_keeps_unknown_visit_coverage(admin_client, db_session, page, auto_days, default_days):
    db_session.add(WeatherAlert(alert_date=datetime(2026, 1, 6, 8), location='样本社区'))
    db_session.commit()
    end = date(2026, 1, 6)
    report = _open_report(admin_client, page, {'start_date': '', 'end_date': ''})
    assert (report['start_date'], report['end_date']) == ((end - timedelta(days=auto_days)).isoformat(), end.isoformat())
    assert AUTO_NOTE in report['data_notes']
    assert _overlap(page, report) == (None, None, False)


@pytest.mark.parametrize('page', ['/alerts/history', '/alerts/accuracy'])
def test_non_admin_requests_do_not_query_report_data(authenticated_client, db_session, page):
    anonymous = authenticated_client.application.test_client()
    with _report_queries(db_session) as queries:
        # 两个客户端分别建立应用上下文，隔离 Flask-Login 在 g 中保留的用户。
        with authenticated_client.application.app_context():
            anonymous_response = anonymous.get(page)
        with authenticated_client.application.app_context():
            user_response = authenticated_client.get(page)
    assert anonymous_response.status_code == user_response.status_code == 302
    assert urlsplit(anonymous_response.headers['Location']).path == '/login'
    assert urlsplit(user_response.headers['Location']).path == '/dashboard'
    assert queries == []


def test_duplicate_alerts_and_follow_up_days_use_different_alert_and_calendar_totals(admin_client, db_session):
    first = datetime(2026, 1, 1, 4)
    for offset in (0, 0, 10):
        db_session.add(WeatherAlert(alert_date=first + timedelta(days=offset), location='甲'))
    for offset, count in [(0, 2), (5, 4), (11, 6)]:
        for _ in range(count):
            db_session.add(MedicalRecord(visit_time=first + timedelta(days=offset), community='甲'))
    db_session.commit()
    query = {'start_date': '2026-01-01', 'end_date': '2026-01-11', 'follow_days': 1, 'min_days': 3}
    accuracy = _open_report(admin_client, '/alerts/accuracy', {**query, 'threshold_q': '0.80'})
    # 含两侧随访日的十三天里仅三天有记录。P75 阈值为零，不能进入核验。
    assert [r['evaluable_alerts'] for r in accuracy['sensitivity_rows']] == [0, 3, 3, 3, 3]
    assert accuracy['data_summary']['hit_alerts'] == 3
    # 同日两条合为一个预警日。最后一条依靠第十二天命中，该日不在日级矩阵里。
    assert accuracy['contingency'] == {
        'hit': 1, 'false_alarm': 2, 'miss': 1, 'correct_negative': 7, 'total': 11,
    }
    assert accuracy['chart_payload']['trend']['alerts'] == [2] + [0] * 9 + [1]
    assert [r['date'] for r in accuracy['miss_rows']] == [date(2026, 1, 6)]
    high = _open_report(admin_client, '/alerts/accuracy', {**query, 'threshold_q': '0.95'})
    assert high['data_summary']['hit_alerts'] == 1
    assert high['data_summary']['event_total'] == 0
    assert high['sensitivity_rows'] == accuracy['sensitivity_rows']
    history = _open_report(admin_client, '/alerts/history', {**query, 'threshold_q': '0.75'})
    assert history['data_summary']['evaluable_count'] == 0
    assert history['chart_payload']['trend']['alerts'] == [2] + [0] * 9 + [1]
