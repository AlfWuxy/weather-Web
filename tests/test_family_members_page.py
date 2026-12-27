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
    assert '暂时不能判断是否需要提醒' in body
    assert '模拟值不会触发通知' not in body
    assert '今天达到提醒条件的人数' in body
    assert '暂无法判断' in body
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


@pytest.mark.parametrize('page', ['list', 'detail', 'edit'])
def test_family_fields_are_decoded_once_and_private_contacts_stay_on_owned_pages(
    client, db_session, monkeypatch, page,
):
    from collections import Counter
    from flask import template_rendered
    from core.db_models import FamilyMember, FamilyMemberProfile

    owner = _create_user(db_session)
    outsider = _create_user(db_session, username='family_profile_outsider')
    raw = {
        'chronic': '["合成慢病"]', 'metrics': '{"blood_pressure":"140/90","heart_rate":100}',
        'tags': '["合成标签"]', 'thresholds': '{"high_aqi":40,"high_humidity":"70.50","high_temp":"32.00"}',
        'contacts': '{"phone":"SYNTHETIC_PRIVATE_PHONE"}',
    }
    member = FamilyMember(user_id=owner.id, name='合成成员', age=72, gender='女性',
                          relation='家人', chronic_diseases=raw['chronic'])
    db_session.add(member)
    db_session.flush()
    profile = FamilyMemberProfile(member_id=member.id, metrics=raw['metrics'], risk_tags=raw['tags'],
                                  weather_thresholds=raw['thresholds'], contact_prefs=raw['contacts'],
                                  privacy_level='private', share_with_doctor=False, share_with_community=False)
    db_session.add(profile)
    db_session.flush()
    db_session.execute(text('UPDATE family_member_profiles SET alert_enabled=NULL WHERE id=:id'), {'id': profile.id})
    detail_url = f'/family-members/{member.id}'
    paths = {'list': '/family-members', 'detail': detail_url, 'edit': f'{detail_url}/edit'}
    db_session.commit()
    _login_as(client, owner.id)
    monkeypatch.setattr('blueprints.health.ensure_user_location_valid', lambda: '都昌')
    monkeypatch.setattr('blueprints.health.get_weather_with_cache', lambda _: (
        {'data_source': 'QWeather', 'temperature': 32, 'humidity': 75, 'aqi': 40}, False,
    ))
    fields = {value: name for name, value in raw.items()}
    counts = Counter()
    decode = json.loads

    def counted(value, *args, **kwargs):
        if isinstance(value, str) and value in fields:
            counts[fields[value]] += 1
        return decode(value, *args, **kwargs)

    monkeypatch.setattr(json, 'loads', counted)
    captured = {}

    def capture(sender, template, context, **extra):
        captured.update(context)

    with template_rendered.connected_to(capture, client.application):
        response = client.get(paths[page])
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert ('SYNTHETIC_PRIVATE_PHONE' in html) == (page != 'list')
    if page != 'edit':
        assert '高温≥32.00°C' in html
        risk = captured['family_members'][0]['risk'] if page == 'list' else captured['risk']
        assert risk == {'score': 77, 'level': 'high', 'label': '高风险',
                        'reasons': ['老年', '慢性病', '风险标签', '血压偏高', '心率偏快', '高温敏感']}
    if page == 'detail':
        assert captured['completion'] == {'filled': 8, 'total': 10, 'percent': 80}
        assert captured['alerts'] == ['高温≥32.00°C', '高湿度≥70.50%', 'AQI≥40']
    if page == 'list':
        card = captured['family_members'][0]
        assert 'profile' not in card and 'SYNTHETIC_PRIVATE_PHONE' not in repr(card)
        assert 'members' not in captured and 'risk_counts' not in captured
    expected = {name: 1 for name in raw}
    if page == 'detail':
        # 详情模板独立执行大小与深度限制，避免把超界慢病资料呈现到 HTML。
        expected['chronic'] = 2
    assert counts == expected
    if page == 'list':
        # 筛选只影响可见卡片，全家庭的四项概览仍要计入被隐藏的成员。
        for query in ({'q': '不匹配姓名'}, {'risk_level': 'low'}):
            with template_rendered.connected_to(capture, client.application):
                assert client.get(paths[page], query_string=query).status_code == 200
            assert captured['family_members'] == []
            summary = ('total_members', 'high_risk_count', 'alert_trigger_count', 'avg_completion')
            assert tuple(captured[key] for key in summary) == (1, 1, 1, 80)
    else:
        _login_as(client, outsider.id)
        counts.clear()
        with client.application.app_context():
            assert client.get(paths[page]).status_code == 404
        assert not counts


@pytest.mark.parametrize(('diseases', 'warning'), [
    (['SYNTHETIC_BOUND_MARKER' + 'x' * 10240], '模板 JSON 超过字节上限'),
    ([[[[[['SYNTHETIC_BOUND_MARKER']]]]]], '模板 JSON 超过深度上限'),
], ids=['size', 'depth'])
def test_family_detail_hides_oversized_or_deep_diseases_without_changing_assessment(
    client, db_session, monkeypatch, caplog, diseases, warning,
):
    from flask import template_rendered
    from core.db_models import FamilyMember

    owner = _create_user(db_session)
    member = FamilyMember(user_id=owner.id, name='合成成员', age=70, chronic_diseases=json.dumps(diseases))
    db_session.add(member)
    db_session.commit()
    _login_as(client, owner.id)
    monkeypatch.setattr('blueprints.health.get_weather_with_cache', lambda _: ({}, False))

    def check_assessment(sender, template, context, **extra):
        assert context['risk']['score'] == 48 and '慢性病' in context['risk']['reasons']
        assert context['completion'] == {'filled': 2, 'total': 4, 'percent': 50}

    with template_rendered.connected_to(check_assessment, client.application):
        response = client.get(f'/family-members/{member.id}')
    assert response.status_code == 200
    assert 'SYNTHETIC_BOUND_MARKER' not in response.get_data(as_text=True)
    assert warning in caplog.messages and 'SYNTHETIC_BOUND_MARKER' not in caplog.text
