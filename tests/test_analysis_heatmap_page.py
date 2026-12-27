# -*- coding: utf-8 -*-
from datetime import date, datetime, timedelta, timezone

import pytest
from flask import template_rendered
from sqlalchemy import event

from core.db_models import Community, MedicalRecord, WeatherData


def _seed_heatmap_data(db_session):
    community = Community(name='测试社区')
    db_session.add(community)

    start_day = date(2025, 11, 1)
    for idx in range(56):
        day = start_day + timedelta(days=idx)
        temp = -2 + (idx % 12) * 3
        humidity = 35 + (idx % 6) * 10
        db_session.add(WeatherData(
            date=day,
            location='测试社区',
            temperature=float(temp),
            humidity=float(min(98, humidity))
        ))

        visits = 1
        if temp >= 28 and humidity >= 65:
            visits = 4
        elif temp <= 0:
            visits = 0

        for j in range(visits):
            db_session.add(MedicalRecord(
                patient_name=f'患者-{idx}-{j}',
                gender='男' if j % 2 == 0 else '女',
                age=70 if j % 2 == 0 else 42,
                visit_time=datetime(day.year, day.month, day.day, 9, 0, tzinfo=timezone.utc),
                disease_category='呼吸系统',
                community='测试社区'
            ))

    db_session.commit()


def test_heatmap_page_renders_new_controls(admin_client):
    response = admin_client.get('/analysis/heatmap')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert '天气-疾病相关性热力图' in html
    assert 'name="lag_window"' in html
    assert 'name="stratum"' in html
    assert 'name="binning"' in html


def test_heatmap_page_post_with_rr_sections(admin_client, db_session):
    _seed_heatmap_data(db_session)

    report = {}

    def capture(sender, template, context, **extra):
        report.update(context)

    with template_rendered.connected_to(capture, admin_client.application):
        response = admin_client.post(
            '/analysis/heatmap',
            data={
                'start_date': '2025-11-10',
                'end_date': '2025-12-20',
                'community': '测试社区',
                'disease': '呼吸系统',
                'stratum': 'elderly',
                'lag_window': '7',
                'binning': 'quantile',
                'min_days': '3',
                'csrf_token': 'test-csrf-token'
            },
            follow_redirects=True
        )

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert '单元详情（点击热力格）' in html
    assert '高风险格子（Top 5）' in html
    assert '基线日均病例' in html
    assert '温度 × 湿度 复合暴露矩阵（RR）' in html

    summary = report['data_summary']
    assert (summary['valid_exposure_days'], summary['total_visits']) == (41, 45)
    assert summary['baseline_daily_rate'] == pytest.approx(45 / 41)
    assert summary['high_risk_cells'] == 3
    cell = report['top_risk_cells'][0]
    assert (cell['temp_label'], cell['hum_label']) == ('17.5~19°C', '62.5~65%')
    assert (cell['days'], cell['visits'], cell['certainty']) == (4, 8, 'low')
    assert cell['rr'] == pytest.approx(12 / 7)
    assert report['certainty_counts'] == {'high': 0, 'medium': 1, 'low': 10, 'insufficient': 24}


def _range_report(admin_client, db_session, page, **filters):
    report = {}
    queries = []

    def capture(sender, template, context, **extra):
        report.update(context)

    def capture_query(conn, cursor, statement, parameters, context, executemany):
        queries.append((' '.join(statement.lower().split()), parameters))

    engine = db_session.get_bind()
    event.listen(engine, 'before_cursor_execute', capture_query)
    try:
        with template_rendered.connected_to(capture, admin_client.application):
            response = admin_client.get(f'/analysis/{page}', query_string=filters)
    finally:
        event.remove(engine, 'before_cursor_execute', capture_query)
    assert response.status_code == 200
    # 模板另取导航地名和当前社区，只统计分析表单使用的完整社区列表。
    community_queries = [sql for sql, _ in queries if sql.startswith('select communities.id') and ' where ' not in sql]
    assert len(community_queries) == 1
    if page == 'community-compare':
        assert ' order by communities.name asc' in community_queries[0]
    else:
        assert ' order by ' not in community_queries[0]
    assert sum('select distinct medical_records.disease_category' in sql for sql, _ in queries) == 1
    visit_reads = sum('max(medical_records.visit_time)' in sql for sql, _ in queries)
    weather_locations = [params[0] for sql, params in queries if 'max(weather_data.date)' in sql]
    return report, visit_reads, weather_locations


@pytest.mark.parametrize(('page', 'days', 'end_day', 'visits'), [
    ('history', 30, 2, 2), ('heatmap', 90, 2, 1), ('lag', 90, 2, 1), ('community-compare', 90, 4, 2),
])
def test_automatic_range_includes_latest_local_visit_day(admin_client, db_session, monkeypatch,
                                                         page, days, end_day, visits):
    monkeypatch.setitem(admin_client.application.config, 'DEFAULT_CITY', '合成县')
    monkeypatch.setitem(admin_client.application.config, 'APP_TIMEZONE', 'Asia/Shanghai')
    db_session.add_all([Community(name='B社区'), Community(name='A社区')])
    # B 社区最近的目标记录在本地 2 日凌晨。分层只影响计数，社区对比还要读取 A 社区。
    for day, hour, community, disease, gender in [
        (1, 1, 'B社区', 'A类', '女'), (1, 16, 'B社区', 'A类', '男'),
        (3, 16, 'A社区', 'A类', '女'), (5, 16, 'B社区', 'B类', '女'),
        (7, 16, 'B社区', None, '女'), (8, 16, 'A社区', '', '女'),
    ]:
        db_session.add(MedicalRecord(visit_time=datetime(2025, 11, day, hour, tzinfo=timezone.utc),
                                     community=community, disease_category=disease, gender=gender))
    for day, location in [(1, '合成县'), (2, 'B社区'), (3, 'B社区')]:
        db_session.add(WeatherData(date=date(2025, 11, day), location=location, temperature=25, humidity=60))
    db_session.commit()

    report, visit_reads, locations = _range_report(admin_client, db_session, page,
                                                   community='B社区', disease='A类', stratum='female')
    end = date(2025, 11, end_day)
    assert (report['start_date'], report['end_date']) == ((end - timedelta(days=days)).isoformat(), end.isoformat())
    assert '已自动定位到最近有数据的时间区间' in report['data_notes']
    assert report['data_summary']['total_visits'] == visits
    assert report['diseases'] == ['', 'A类', 'B类']
    community_names = [community.name for community in report['communities']]
    assert set(community_names) == {'A社区', 'B社区'}
    if page == 'community-compare':
        assert community_names == ['A社区', 'B社区']
    assert visit_reads == 1
    assert locations == ([] if page == 'community-compare' else ['B社区'])


@pytest.mark.parametrize(('community', 'visit_day', 'county_day', 'end_day'), [
    ('A社区', 4, 3, 3), ('A社区', None, 3, 3), ('A社区', 4, None, 4), ('A社区', None, None, 30),
    ('', None, None, 30),
])
def test_automatic_range_uses_available_dates(admin_client, db_session, monkeypatch,
                                             community, visit_day, county_day, end_day):
    monkeypatch.setitem(admin_client.application.config, 'DEFAULT_CITY', '合成县')
    monkeypatch.setattr('blueprints.analysis_exposure.today_local', lambda: date(2025, 11, 30))
    # 其他站有记录时，县级和指定社区仍各自按地点定位。
    db_session.add(WeatherData(date=date(2025, 11, 9), location='B社区'))
    if visit_day:
        db_session.add(MedicalRecord(visit_time=datetime(2025, 11, visit_day, 1), community='A社区'))
    if county_day:
        db_session.add(WeatherData(date=date(2025, 11, county_day), location='合成县'))
    db_session.commit()

    report, visit_reads, locations = _range_report(admin_client, db_session, 'history',
                                                   community=community, start_date='', end_date='')
    assert report['end_date'] == date(2025, 11, end_day).isoformat()
    assert ('已自动定位到最近有数据的时间区间' in report['data_notes']) == bool(visit_day or county_day)
    if county_day:
        assert '社区无天气数据，已使用合成县（县级）' in report['data_notes']
    assert visit_reads == 1
    assert locations == (['A社区', '合成县'] if community else ['合成县'])


@pytest.mark.parametrize(('page', 'start', 'end', 'expected_start', 'expected_end'), [
    ('history', ' ', '', '2025-03-02', '2025-04-01'),
    ('heatmap', '', '无效', '2025-01-01', '2025-04-01'),
    ('lag', '无效', '2025-04-03', '2025-01-03', '2025-04-03'),
    ('history', '2025-03-15', '', '2025-03-15', '2025-04-01'),
    ('history', '2025-03-06', '2025-03-05', '2025-03-06', '2025-03-05'),
    ('heatmap', '2025-03-06', '2025-03-05', '2025-03-06', '2025-03-05'),
    ('lag', '2025-03-06', '2025-03-05', '2025-03-06', '2025-03-05'),
    ('community-compare', '2025-03-06', '2025-03-05', '2025-03-05', '2025-03-06'),
])
def test_supplied_dates_skip_latest_queries(admin_client, db_session, monkeypatch,
                                           page, start, end, expected_start, expected_end):
    monkeypatch.setattr('blueprints.analysis_exposure.today_local', lambda: date(2025, 4, 1))
    report, visit_reads, locations = _range_report(admin_client, db_session, page, start_date=start, end_date=end)
    assert (report['start_date'], report['end_date']) == (expected_start, expected_end)
    assert '已自动定位到最近有数据的时间区间' not in report['data_notes']
    assert ('开始日期晚于结束日期，系统已自动交换' in report['data_notes']) == (page == 'community-compare')
    assert (visit_reads, locations) == (0, [])
