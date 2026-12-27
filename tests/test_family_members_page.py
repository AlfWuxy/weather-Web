# -*- coding: utf-8 -*-
"""家庭成员页面回归测试。"""

import json
from datetime import datetime

import pytest
from sqlalchemy import event, text


def _login_as(client, user_id: int, csrf_token='test-csrf-token'):
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['_csrf_token'] = csrf_token


def _create_user(db_session, username='family_user', role='user'):
    from core.db_models import User

    user = User(username=username, role=role)
    user.set_password('testpass')
    db_session.add(user)
    db_session.commit()
    return user


@pytest.mark.parametrize(('route', 'empty_message', 'expected_order'), [
    ('/family-members', '还没有添加家人', ['同刻成员甲', '同刻成员乙', '较早无画像成员']),
    ('/dashboard', '暂无家庭成员健康指标', ['同刻成员甲 · 当前登记', '81 bpm']),
], ids=['family-members', 'dashboard'])
def test_pages_read_only_the_owners_family_with_one_query(
    client, db_session, monkeypatch, route, empty_message, expected_order,
):
    from core.db_models import FamilyMember, FamilyMemberProfile

    owner = _create_user(db_session)
    other = _create_user(db_session, username='other_family')
    owner_id = owner.id
    foreign_member = FamilyMember(user_id=other.id, name='其他账户成员', created_at=datetime(2026, 1, 3))
    db_session.add(foreign_member)
    db_session.flush()
    db_session.add(FamilyMemberProfile(member_id=foreign_member.id, metrics='{"heart_rate":99}'))
    db_session.commit()
    _login_as(client, owner_id)

    def resolve_location():
        # 定位修正可能提交事务，随后展示的家庭资料应只读取一次。
        db_session.commit()
        return '都昌'

    for module in ('blueprints.health', 'services.user.dashboard_service'):
        monkeypatch.setattr(f'{module}.ensure_user_location_valid', resolve_location)
        monkeypatch.setattr(f'{module}.get_weather_with_cache', lambda _: ({}, False))
    monkeypatch.setattr(
        'services.user.dashboard_service.get_qweather_forecast_with_cache',
        lambda _, days: ([], False, {}),
    )

    engine = db_session.get_bind()

    def load_page():
        reads = []

        def record_family_read(conn, cursor, statement, parameters, context, executemany):
            sql = ' '.join(statement.lower().split())
            if sql.startswith('select ') and (' from family_members ' in sql or ' from family_member_profiles ' in sql):
                reads.append((sql, parameters))

        event.listen(engine, 'before_cursor_execute', record_family_read)
        try:
            response = client.get(route)
        finally:
            event.remove(engine, 'before_cursor_execute', record_family_read)
        assert response.status_code == 200
        assert len(reads) == 1
        sql, parameters = reads[0]
        assert ' from family_members left outer join family_member_profiles ' in sql
        assert ' where family_members.user_id = ' in sql
        assert parameters == (owner_id,)
        body = response.get_data(as_text=True)
        assert '其他账户成员' not in body
        return body

    assert empty_message in load_page()

    earlier = FamilyMember(user_id=owner_id, name='较早无画像成员', created_at=datetime(2026, 1, 1))
    shared_time = datetime(2026, 1, 2)
    first = FamilyMember(user_id=owner_id, name='同刻成员甲', created_at=shared_time)
    second = FamilyMember(user_id=owner_id, name='同刻成员乙', created_at=shared_time)
    db_session.add_all([earlier, first, second])
    db_session.flush()
    # 画像登记顺序与成员登记顺序相反。
    db_session.add_all([
        FamilyMemberProfile(member_id=second.id, metrics='{"heart_rate":82}'),
        FamilyMemberProfile(member_id=first.id, metrics='{"heart_rate":81}'),
    ])
    # 即使 SQLite 选用同刻成员按 ID 倒序的索引，显示顺序和指标来源也要稳定。
    db_session.execute(text(
        'CREATE INDEX fixture_family_reverse_ties ON family_members (user_id, created_at DESC, id DESC)'
    ))
    db_session.commit()

    html = load_page()
    assert empty_message not in html
    positions = [html.index(label) for label in expected_order]
    assert positions == sorted(positions)


def test_family_members_page_uses_new_route_and_renders_member_alerts(client, db_session, monkeypatch):
    from core.db_models import FamilyMember, FamilyMemberProfile

    user = _create_user(db_session, username='family_list_user')
    member = FamilyMember(
        user_id=user.id,
        name='母亲',
        relation='母亲',
        age=76,
        gender='女性',
        chronic_diseases=json.dumps(['高血压'], ensure_ascii=False),
    )
    db_session.add(member)
    db_session.flush()
    db_session.add(FamilyMemberProfile(
        member_id=member.id,
        weather_thresholds=json.dumps({'high_temp': 32}, ensure_ascii=False),
        alert_enabled=True,
    ))
    db_session.commit()
    _login_as(client, user.id)

    monkeypatch.setattr('blueprints.health.ensure_user_location_valid', lambda: '都昌')
    monkeypatch.setattr(
        'blueprints.health.get_weather_with_cache',
        lambda location: ({'temperature': 36, 'humidity': 72, 'aqi': 88, 'data_source': 'QWeather', 'is_mock': False}, None),
    )

    response = client.get('/family-members')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '/family-members/new' in body
    assert '母亲' in body
    assert '高血压' in body
    assert '都昌' in body
    assert '高温≥32' in body


def test_family_members_page_does_not_trigger_alerts_from_mock_weather(client, db_session, monkeypatch):
    from core.db_models import FamilyMember, FamilyMemberProfile

    user = _create_user(db_session, username='family_mock_weather_user')
    member = FamilyMember(user_id=user.id, name='父亲', relation='父亲', age=75, gender='男性')
    db_session.add(member)
    db_session.flush()
    db_session.add(FamilyMemberProfile(
        member_id=member.id,
        weather_thresholds=json.dumps({'high_temp': 32}, ensure_ascii=False),
        alert_enabled=True,
    ))
    db_session.commit()
    _login_as(client, user.id)

    monkeypatch.setattr('blueprints.health.ensure_user_location_valid', lambda: '都昌')
    monkeypatch.setattr(
        'blueprints.health.get_weather_with_cache',
        lambda _location: ({'temperature': 37, 'humidity': 70, 'data_source': 'Demo', 'is_mock': True}, False),
    )

    response = client.get('/family-members')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '天气正在更新' in body
    assert '家庭成员的阈值提醒稍后恢复' in body
    assert '模拟值不会触发通知' not in body
    assert '今日触发' in body
    assert '触发：高温' not in body


def test_family_member_new_page_supports_post_create(client, db_session):
    from core.db_models import FamilyMember, FamilyMemberProfile

    user = _create_user(db_session, username='family_create_user')
    _login_as(client, user.id)

    response = client.post(
        '/family-members/new',
        data={
            'name': '父亲',
            'relation': '父亲',
            'age': '73',
            'gender': '男性',
            'chronic_diseases': ['糖尿病'],
            'csrf_token': 'test-csrf-token',
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    member = FamilyMember.query.filter_by(user_id=user.id, name='父亲').first()
    assert member is not None
    assert FamilyMemberProfile.query.filter_by(member_id=member.id).first() is not None
    assert '家庭成员已添加' in response.get_data(as_text=True)


def test_family_member_edit_zero_redirects_to_new_page(client, db_session):
    user = _create_user(db_session, username='family_redirect_user')
    _login_as(client, user.id)

    response = client.get('/family-members/0/edit', follow_redirects=False)

    assert response.status_code == 302
    assert response.headers['Location'].endswith('/family-members/new')


def test_family_member_edit_prefills_existing_chronic_diseases(client, db_session):
    from core.db_models import FamilyMember

    user = _create_user(db_session, username='family_edit_user')
    member = FamilyMember(
        user_id=user.id,
        name='外婆',
        relation='外婆',
        age=82,
        gender='女性',
        chronic_diseases=json.dumps(['高血压'], ensure_ascii=False),
    )
    db_session.add(member)
    db_session.commit()
    _login_as(client, user.id)

    response = client.get(f'/family-members/{member.id}/edit')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '编辑家庭成员' in body
    marker = 'value="高血压"'
    assert marker in body
    snippet_start = body.index(marker)
    snippet = body[max(0, snippet_start - 80): snippet_start + 120]
    assert 'checked' in snippet


def test_member_history_is_loaded_only_on_the_owners_detail(client, db_session, monkeypatch):
    from core.db_models import FamilyMember, HealthDiary, MedicationReminder
    from core.extensions import db

    owner = _create_user(db_session)
    visitor = _create_user(db_session, username='other_family')
    member = FamilyMember(user_id=owner.id, name='家庭成员', relation='家人')
    db_session.add(member)
    db_session.flush()
    db_session.add_all([
        HealthDiary(user_id=owner.id, member_id=member.id, symptoms='合成日记'),
        MedicationReminder(user_id=owner.id, member_id=member.id, medicine_name='合成提醒'),
    ])
    db_session.commit()
    detail_url = f'/family-members/{member.id}'
    _login_as(client, owner.id)
    monkeypatch.setattr('blueprints.health.ensure_user_location_valid', lambda: '都昌')
    monkeypatch.setattr('blueprints.health.get_weather_with_cache', lambda _: ({}, False))
    history_queries = []

    def record_history(connection, cursor, statement, parameters, context, executemany):
        for table in (HealthDiary.__tablename__, MedicationReminder.__tablename__):
            if f'from {table}' in statement.lower():
                history_queries.append(table)

    event.listen(db.engine, 'before_cursor_execute', record_history)
    try:
        response = client.get('/family-members')
        assert response.status_code == 200
        assert not history_queries
        response = client.get(detail_url)
        assert response.status_code == 200
        assert set(history_queries) == {HealthDiary.__tablename__, MedicationReminder.__tablename__}
        assert all(label in response.get_data(as_text=True) for label in ('合成日记', '合成提醒'))
        _login_as(client, visitor.id)
        history_queries.clear()
        with client.application.app_context():
            assert client.get(detail_url).status_code == 404
        assert not history_queries
    finally:
        event.remove(db.engine, 'before_cursor_execute', record_history)
