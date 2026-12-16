# -*- coding: utf-8 -*-
from datetime import date, datetime, timedelta, timezone

import pytest
from flask import template_rendered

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


@pytest.mark.parametrize('page', ['history', 'heatmap', 'lag', 'community-compare'])
def test_automatic_range_includes_latest_local_visit_day(admin_client, db_session, page):
    db_session.add(Community(name='测试社区'))
    db_session.add(MedicalRecord(
        patient_name='测试记录', gender='女', age=70, community='测试社区',
        visit_time=datetime(2025, 11, 1, 16, 5, tzinfo=timezone.utc),
        disease_category='呼吸系统',
    ))
    db_session.add(WeatherData(date=date(2025, 11, 2), location='测试社区', temperature=25, humidity=60))
    db_session.commit()
    report = {}

    def capture(sender, template, context, **extra):
        report.update(context)

    with template_rendered.connected_to(capture, admin_client.application):
        response = admin_client.get(f'/analysis/{page}', query_string={'community': '测试社区'})
    assert response.status_code == 200
    assert report['end_date'] == '2025-11-02'
    assert report['data_summary']['total_visits'] == 1
