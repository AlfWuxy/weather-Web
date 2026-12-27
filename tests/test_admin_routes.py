# -*- coding: utf-8 -*-
"""Smoke tests for admin routes.

These routes are easy to accidentally break due to DB dialect detection or
Flask-SQLAlchemy/SQLAlchemy version differences.
"""
import logging
from datetime import datetime

import pytest


def _login_as(client, user_id: int):
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True


def test_admin_dashboard_renders(client, db_session):
    from core.db_models import MedicalRecord, User

    admin = User(username='admin_test', role='admin')
    admin.set_password('testpass')
    db_session.add(admin)
    db_session.add_all([
        MedicalRecord(
            patient_name='甲',
            visit_time=datetime(2024, 1, 15, 8, 0),
            disease_category='呼吸系统疾病',
        ),
        MedicalRecord(
            patient_name='乙',
            visit_time=datetime(2024, 3, 20, 8, 0),
            disease_category='心血管疾病',
        ),
    ])
    db_session.commit()

    _login_as(client, admin.id)
    resp = client.get('/admin')
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert '管理后台仪表板' in body
    assert '数据时间范围：2024-01 至 2024-03（2 个有记录月份）' in body
    assert '当前展示病例数最多的 2 个分类' in body
    assert '2023-12 至 2025-01（共13个月）' not in body
    assert '共48种疾病分类' not in body


def test_admin_statistics_renders(client, db_session):
    from core.db_models import User

    admin = User(username='admin_stats', role='admin')
    admin.set_password('testpass')
    db_session.add(admin)
    db_session.commit()

    _login_as(client, admin.id)
    resp = client.get('/admin/statistics')
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert '统计分析' in body
    assert '暂无可计算数据' in body
    assert '本页尚未接入按同一日期对齐的天气与病例序列' in body
    assert '相关系数分析（基于历史数据）' not in body
    assert 'data: [35, 75, 65, 85, 70]' not in body
    assert 'min="2023-12-01"' not in body


@pytest.mark.parametrize(('invalid_field', 'valid_field', 'included', 'excluded', 'action'), [
    ('start_date', 'end_date', 'synthetic-earlier', 'synthetic-later', '开始日期解析失败'),
    ('end_date', 'start_date', 'synthetic-later', 'synthetic-earlier', '结束日期解析失败'),
])
def test_admin_statistics_invalid_date_keeps_other_filters_and_private_value_out_of_logs(
        invalid_field, valid_field, included, excluded, action, client, db_session, caplog):
    from core.db_models import MedicalRecord, User

    admin = User(username='stats_filter_admin', role='admin')
    admin.set_password('testpass')
    db_session.add_all([
        admin,
        MedicalRecord(patient_name='合成甲', community='合成社区', visit_time=datetime(2024, 1, 10),
                      disease_category='synthetic-earlier'),
        MedicalRecord(patient_name='合成乙', community='合成社区', visit_time=datetime(2024, 1, 20),
                      disease_category='synthetic-later'),
    ])
    db_session.commit()
    _login_as(client, admin.id)
    private = 'synthetic-private-date-input-47cac'
    response = client.get('/admin/statistics', query_string={
        invalid_field: private, valid_field: '2024-01-15', 'community': '合成社区',
    })

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert private in body and included in body and excluded not in body
    assert '共 <strong>1</strong> 条匹配记录' in body
    record, = (row for row in caplog.records if row.name == 'blueprints.admin')
    assert record.levelno == logging.WARNING and action in record.getMessage()
    assert private not in caplog.text
    assert not record.exc_info and not record.exc_text
    assert 'ValueError' in record.getMessage()


def test_pilot_dashboard_renders_for_admin(client, db_session):
    from core.db_models import User

    admin = User(username='admin_pilot', role='admin')
    admin.set_password('testpass')
    db_session.add(admin)
    db_session.commit()

    _login_as(client, admin.id)
    response = client.get('/analysis/pilot?days=30')

    assert response.status_code == 200
    assert '试点数据看板' in response.get_data(as_text=True)


def test_pilot_export_csv_returns_empty_export_for_admin(client, db_session):
    from core.db_models import User

    admin = User(username='admin_pilot_export', role='admin')
    admin.set_password('testpass')
    db_session.add(admin)
    db_session.commit()

    _login_as(client, admin.id)
    response = client.get('/analysis/pilot/export.csv?days=30')

    assert response.status_code == 200
    assert response.mimetype == 'text/csv'
    assert 'pilot_events_last_30d.csv' in response.headers['Content-Disposition']
    assert response.get_data(as_text=True).startswith(
        '\ufeffcreated_at,event_type,user_id,pair_id,member_id,source,meta_json'
    )


def _admin_page_rules(app):
    return [rule for rule in app.url_map.iter_rules()
            if rule.endpoint.startswith(('admin.', 'analysis.')) and rule.endpoint != 'analysis.annual_report']


def _request_page(client, rule):
    from flask import url_for

    with client.application.test_request_context():
        path = url_for(rule.endpoint, **{key: 1 for key in rule.arguments})
    if 'GET' in rule.methods:
        return client.get(path)
    csrf = 'test-csrf-token'
    with client.session_transaction() as session:
        session['_csrf_token'] = csrf
    return client.post(path, data={'csrf_token': csrf})


def test_anonymous_admin_pages_redirect_to_login(client):
    from urllib.parse import urlsplit

    for rule in _admin_page_rules(client.application):
        response = _request_page(client, rule)
        assert response.status_code == 302, rule.endpoint
        assert urlsplit(response.location).path == '/login', rule.endpoint


def test_regular_account_cannot_open_admin_pages(authenticated_client):
    from flask import url_for

    with authenticated_client.application.test_request_context():
        dashboard = url_for('user.user_dashboard')
    for rule in _admin_page_rules(authenticated_client.application):
        response = _request_page(authenticated_client, rule)
        assert response.status_code == 302 and response.location == dashboard, rule.endpoint
        with authenticated_client.session_transaction() as session:
            assert ('error', '权限不足') in session.pop('_flashes'), rule.endpoint
    assert authenticated_client.get('/annual-report').status_code == 200
