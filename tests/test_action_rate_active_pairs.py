# -*- coding: utf-8 -*-
"""社区行动率只统计 active Pair 的回归测试。"""

import json
import re
from datetime import timedelta

from core.db_models import Community, CommunityDaily, DailyStatus, Pair, User
from core.security import hash_short_code
from core.time_utils import today_local, utcnow


def _create_pair(db_session, caregiver_id, code, status):
    pair = Pair(
        caregiver_id=caregiver_id,
        community_code='行动率测试社区',
        elder_code=f'elder-{code}',
        short_code=code,
        short_code_hash=hash_short_code(code),
        status=status,
        created_at=utcnow(),
        last_active_at=utcnow(),
    )
    db_session.add(pair)
    db_session.flush()
    return pair


def _seed_active_and_inactive_statuses(db_session):
    user = User(username='action-rate-owner', role='caregiver')
    user.set_password('test-password')
    db_session.add(user)
    db_session.flush()

    active_pair = _create_pair(db_session, user.id, '82000001', 'active')
    inactive_pair = _create_pair(db_session, user.id, '82000002', 'inactive')
    status_date = today_local()
    db_session.add_all([
        DailyStatus(
            pair_id=active_pair.id,
            status_date=status_date,
            community_code='行动率测试社区',
            risk_level='低风险',
            confirmed_at=None,
            help_flag=False,
            relay_stage='none',
        ),
        DailyStatus(
            pair_id=inactive_pair.id,
            status_date=status_date,
            community_code='行动率测试社区',
            risk_level='极高',
            confirmed_at=utcnow(),
            help_flag=True,
            relay_stage='backup',
        ),
    ])
    db_session.commit()
    return status_date


def test_snapshot_excludes_inactive_pair_from_all_action_rate_numerators(db_session):
    from services.care_activity import community_snapshot

    status_date = _seed_active_and_inactive_statuses(db_session)
    stale_record = CommunityDaily(
        community_code='行动率测试社区',
        date=status_date,
        total_people=2,
        confirm_rate=1.0,
        escalation_rate=1.0,
        risk_distribution=json.dumps({'低风险': 1, '中风险': 0, '高风险': 0, '极高': 1}),
        outreach_summary='旧聚合记录',
    )
    db_session.add(stale_record)
    db_session.commit()

    snapshot = community_snapshot('行动率测试社区', status_date)

    assert snapshot['total_people'] == 1
    assert snapshot['confirm_rate'] == 0
    assert snapshot['escalation_rate'] == 0
    assert snapshot['help_rate'] == 0
    assert snapshot['flag_count'] == 0
    assert snapshot['outreach_summary'] == '旧聚合记录'
    assert snapshot['contact_summary'] == '还有 1 组没有提交确认。'
    assert snapshot['risk_distribution']['极高'] == 1


def test_refresh_persists_active_pair_denominator_and_numerators(db_session):
    from services.care_activity import refresh_community_daily

    status_date = _seed_active_and_inactive_statuses(db_session)

    refresh_community_daily('行动率测试社区', status_date)
    record = CommunityDaily.query.filter_by(
        community_code='行动率测试社区',
        date=status_date,
    ).one()

    assert record.total_people == 1
    assert record.confirm_rate == 0
    assert record.escalation_rate == 0
    risk_distribution = json.loads(record.risk_distribution)
    assert risk_distribution == {'低风险': 1, '中风险': 0, '高风险': 0, '极高': 0}


def test_refresh_reflects_escalation_after_an_active_pair_changes(db_session):
    from services.care_activity import refresh_community_daily

    status_date = _seed_active_and_inactive_statuses(db_session)

    refresh_community_daily('行动率测试社区', status_date)
    record = CommunityDaily.query.filter_by(
        community_code='行动率测试社区',
        date=status_date,
    ).one()

    assert record.total_people == 1
    assert record.confirm_rate == 0
    assert record.escalation_rate == 0
    assert record.confirm_rate <= 1
    assert json.loads(record.risk_distribution) == {
        '低风险': 1,
        '中风险': 0,
        '高风险': 0,
        '极高': 0,
    }

    active_status = DailyStatus.query.join(Pair).filter(
        Pair.status == 'active',
        DailyStatus.status_date == status_date,
    ).one()
    active_status.relay_stage = 'backup'
    db_session.commit()

    refresh_community_daily('行动率测试社区', status_date)
    assert record.escalation_rate == 1


def test_snapshot_queries_handle_more_people_than_sql_parameters(db_session):
    from sqlalchemy import event
    from services.care_activity import community_snapshot

    day = _seed_active_and_inactive_statuses(db_session)
    owner = User.query.filter_by(username='action-rate-owner').one()
    for number in range(24):
        _create_pair(db_session, owner.id, str(85000000 + number), 'active')
    db_session.commit()
    # 直接观察交给驱动的绑定数量，兼容不能调整 SQLite 连接上限的解释器。
    counts = []

    def count_parameters(conn, cursor, statement, parameters, context, executemany):
        for row in parameters if executemany else (parameters,):
            counts.append(len(row))

    connection = db_session.connection()
    event.listen(connection, 'before_cursor_execute', count_parameters)
    try:
        assert community_snapshot('行动率测试社区', day)['total_people'] == 25
    finally:
        event.remove(connection, 'before_cursor_execute', count_parameters)
    assert counts and max(counts) <= 16


def test_caregiver_can_read_pair_detail_and_community_snapshot(client, db_session):
    _seed_active_and_inactive_statuses(db_session)
    pair = Pair.query.filter_by(status='active').one()
    with client.session_transaction() as session:
        session['_user_id'] = str(pair.caregiver_id)
        session['_fresh'] = True
    response = client.get(f'/caregiver/pair/{pair.id}')
    assert response.status_code == 200
    assert '行动率测试社区' in response.get_data(as_text=True)


def test_dashboard_batches_current_members_but_keeps_status_community(admin_client, db_session, monkeypatch):
    from flask import template_rendered
    from sqlalchemy import event

    from core.extensions import db

    day = _seed_active_and_inactive_statuses(db_session)
    old, new, empty = '行动率测试社区', '转入社区', '无成员社区'
    db_session.add_all([Community(name=name) for name in (old, new, empty)])
    active = Pair.query.filter_by(status='active').one()
    moved = _create_pair(db_session, active.caregiver_id, '82000003', 'active')
    moved.community_code = new
    db_session.add(DailyStatus(
        pair_id=moved.id, status_date=day, community_code=old, confirmed_at=utcnow(),
        risk_level='高风险', help_flag=True, relay_stage='backup',
    ))
    db_session.commit()
    monkeypatch.setattr('services.user.community_service.load_heat_risk', lambda location: (None, None, None))
    rows = {}
    queries = []

    def capture(sender, template, context, **extra):
        rows.update({row['community'].name: row for row in context['snapshots']})

    def record_select(conn, cursor, statement, parameters, context, executemany):
        sql = ' '.join(statement.lower().split())
        if ' from pairs ' in sql and 'pairs.community_code' in sql:
            queries.append(sql)

    event.listen(db.engine, 'before_cursor_execute', record_select)
    try:
        with template_rendered.connected_to(capture, admin_client.application):
            response = admin_client.get('/community')
    finally:
        event.remove(db.engine, 'before_cursor_execute', record_select)

    assert response.status_code == 200
    assert {name: row['total_people'] for name, row in rows.items()} == {old: 1, new: 1, empty: 0}
    # 当日记录按登记社区展示，确认与升级率只取该社区当前活跃成员。
    assert rows[old]['confirmed_total'] == rows[old]['help_count'] == rows[old]['escalation_count'] == 1
    assert rows[old]['confirm_rate'] == rows[old]['escalation_rate'] == 0
    assert rows[new]['confirmed_total'] == rows[empty]['help_count'] == 0
    assert len(queries) == 1
    assert rows[old]['help_rate'] == 1

    detail = {}

    def capture_detail(sender, template, context, **extra):
        detail.update(context['snapshot'])

    with template_rendered.connected_to(capture_detail, admin_client.application):
        detail_page = admin_client.get(f'/community/{old}')
    assert detail_page.status_code == 200
    assert detail['help_rate'] == 0

    def contexts(page, metric):
        pattern = rf"""data-metric-info="action_{metric}_rate"\s+data-metric-context='([^']+)'"""
        return [json.loads(value) for value in re.findall(pattern, page.get_data(as_text=True))]

    for metric in ('confirmation', 'escalation', 'help'):
        # 列表的求助分子按登记社区计算。其余各项均要求当前归属。
        counts = [row['本项计入记录数'] for row in contexts(response, metric)]
        assert sorted(counts) == ([0, 0, 1] if metric == 'help' else [0, 0, 0])
        assert contexts(detail_page, metric) == [{'当前有效绑定数': 1, '本项计入记录数': 0}]


def test_dashboard_only_escalates_authorized_active_statuses(client, db_session, monkeypatch):
    day = _seed_active_and_inactive_statuses(db_session)
    allowed, outside = '行动率测试社区', '未授权社区'
    staff = User(username='dashboard-staff', role='community', community=outside,
                 authorized_community=allowed, password_hash='unused')
    db_session.add_all([staff, Community(name=allowed), Community(name=outside)])
    active = Pair.query.filter_by(status='active').one()
    other = _create_pair(db_session, active.caregiver_id, '82000004', 'active')
    other.community_code = outside
    overdue = utcnow() - timedelta(hours=3)
    for row in DailyStatus.query.all():
        row.created_at = overdue
        row.relay_stage = 'none'
        row.confirmed_at = None
    db_session.add(DailyStatus(pair_id=other.id, status_date=day, community_code=outside,
                               created_at=overdue, relay_stage='none'))
    db_session.commit()
    with client.session_transaction() as session:
        session['_user_id'] = str(staff.id)
        session['_fresh'] = True
    monkeypatch.setattr('services.user.community_service.load_heat_risk', lambda location: (None, None, None))
    response = client.get('/community')
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert allowed in body
    assert DailyStatus.query.filter_by(relay_stage='backup').one().pair_id == active.id
    assert DailyStatus.query.filter_by(relay_stage='none').count() == 2
    assert CommunityDaily.query.one().community_code == allowed
