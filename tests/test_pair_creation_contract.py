"""照护绑定的两个网页表单入口共用创建契约。"""
from unittest.mock import Mock

import pytest

from core.db_models import FamilyMember, Pair, UsageEvent, User
from services.user import caregiver_service


CSRF = 'pair-form-test'


@pytest.fixture(params=[('/pairs', '/pairs'), ('/caregiver/pair/create', '/caregiver')], ids=['pairs', 'caregiver'])
def form_route(request):
    return request.param


@pytest.fixture
def owner(client, db_session):
    user = User(username='form-owner', role='caregiver', password_hash='unused')
    db_session.add(user)
    db_session.commit()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
        session['_csrf_token'] = CSRF
    return user


def test_new_pair_shows_once_and_records_web_source(client, db_session, owner, form_route):
    path, landing = form_route
    member = FamilyMember(user_id=owner.id, name='测试成员')
    db_session.add(member)
    db_session.commit()
    response = client.post(path, data={
        'csrf_token': CSRF, 'location_query': ' 101240215 ', 'community_code': '旧地点', 'member_id': member.id,
    })
    assert response.status_code == 302
    pair = Pair.query.one()
    assert (pair.caregiver_id, pair.member_id, pair.location_query) == (owner.id, member.id, '101240215')
    assert response.location == f'{landing}?created={pair.id}'
    with client.session_transaction() as session:
        assert session['created_pair_id'] == pair.id
    assert '已添加老人' in client.get(response.location).get_data(as_text=True)
    assert '已添加老人' not in client.get(response.location).get_data(as_text=True)
    assert Pair.query.count() == 1
    event = UsageEvent.query.filter_by(event_type='pair_created').one()
    assert (event.source, event.user_id, event.pair_id, event.member_id) == ('web', owner.id, pair.id, member.id)


def test_off_page_banner_link_survives_member_read_failure(app, client, db_session, owner, form_route,
                                                           monkeypatch, caplog):
    from urllib.parse import parse_qs, urlsplit

    from flask import template_rendered
    from markupsafe import escape

    from core.db_models import DailyStatus, PairActionToken
    from core.security import verify_pair_token

    app.config['PAIR_LIST_PAGE_SIZE'] = 1
    monkeypatch.setitem(app.config, 'PUBLIC_BASE_URL', 'https://safe.example')
    member = FamilyMember(user_id=owner.id, name='测试专用成员')
    db_session.add(member)
    db_session.commit()
    post_url, landing = form_route
    for label in ('较早地点', '新建地点'):
        created = client.post(post_url, data={'csrf_token': CSRF, 'location_query': label, 'member_id': member.id})
        assert created.status_code == 302
    older, banner = Pair.query.order_by(Pair.id).all()
    banner_id, short_code = banner.id, banner.short_code
    assert created.location == f'{landing}?created={banner_id}'
    monkeypatch.setattr(caregiver_service, 'resolve_location', lambda label: {'location_code': ''})
    marker = '仅供合成回归的错误详情'
    monkeypatch.setattr(caregiver_service, 'members_for_caregiver_pairs', Mock(side_effect=RuntimeError(marker)))
    view = {}

    def capture(sender, template, context, **extra):
        view['link'] = context['created_action_link']
        view['cards'] = [(card['pair'].id, card['elder_name'], card['member_id']) for card in context['pair_cards']]

    with template_rendered.connected_to(capture, app):
        response = client.get(created.location + '&page=2')
    assert response.status_code == 200
    assert view['cards'] == [(older.id, None, None)]
    assert f'value="{escape(view["link"])}"' in response.get_data(as_text=True)
    link = urlsplit(view['link'])
    assert parse_qs(link.query) == {'short_code': [short_code]}
    token = link.path.removeprefix('/e/')
    assert '加载成员映射失败，已降级为空映射，异常类型=RuntimeError' in caplog.text
    assert marker not in caplog.text and member.name not in caplog.text and token not in caplog.text
    # 用独立会话回读页面结束后的持久记录，再走横幅所指配对的实际确认入口。
    with app.app_context():
        record = PairActionToken.query.filter_by(pair_id=banner_id).one_or_none()
        assert record is not None and record.is_active and verify_pair_token(token, record.token_hash)
    monkeypatch.setattr('services.public_actions.get_weather_with_cache', lambda _: ({}, False))
    confirmation = client.post(link.path + '/checkin', data={'csrf_token': CSRF, 'short_code': short_code})
    assert confirmation.status_code == 200
    with app.app_context():
        assert DailyStatus.query.filter_by(pair_id=banner_id).one().confirmed_at is not None


@pytest.mark.parametrize('foreign_member', [True, False], ids=['other-owner', 'invalid-id'])
def test_legacy_field_and_unmatched_member(client, db_session, owner, form_route, foreign_member):
    path, landing = form_route
    owner.role = 'user'
    other = User(username='other-owner', role='user', password_hash='unused')
    db_session.add(other)
    db_session.flush()
    member = FamilyMember(user_id=other.id, name='其他成员')
    db_session.add(member)
    db_session.commit()
    response = client.post(path, data={
        'csrf_token': CSRF, 'location_query': ' ', 'community_code': '旧' * 105,
        'member_id': member.id if foreign_member else '无效编号',
    })
    assert response.status_code == 302
    pair = Pair.query.one()
    assert (pair.caregiver_id, pair.member_id, pair.location_query) == (owner.id, None, '旧' * 100)
    assert response.location == f'{landing}?created={pair.id}'
    event = UsageEvent.query.filter_by(event_type='pair_created').one()
    assert event.member_id is None


@pytest.mark.parametrize('failure,notice', [
    ('missing', '请填写老人所在的县、市或乡镇。'),
    ('quota', '照护绑定数量已达到上限'),
    ('unexpected', '创建失败，请检查输入后重试。'),
])
def test_creation_failure_returns_to_origin(app, client, owner, form_route, monkeypatch, failure, notice):
    path, landing = form_route
    if failure == 'quota':
        app.config['PAIR_MAX_PER_USER'] = 0
    elif failure == 'unexpected':
        monkeypatch.setattr(caregiver_service, 'create_pair_record', Mock(side_effect=RuntimeError('模拟写入失败')))
    location = ' ' if failure == 'missing' else '测试地点'
    response = client.post(path, data={'csrf_token': CSRF, 'location_query': location})
    assert response.status_code == 302
    assert response.location == landing
    with client.session_transaction() as session:
        assert session['_flashes'][-1] == ('error', notice)
        assert 'created_pair_id' not in session
    assert Pair.query.count() == 0
    assert UsageEvent.query.filter_by(event_type='pair_created').count() == 0


@pytest.mark.parametrize('path,landing,notice', [
    ('/pairs', '/dashboard', '游客模式只能先看看。注册或登录家庭账号后，就能添加老人。'),
    ('/caregiver/pair/create', '/caregiver', '游客模式不能添加老人。'),
])
def test_guest_keeps_each_entry_message_and_redirect(client, db_session, path, landing, notice):
    assert client.get('/guest').status_code == 302
    with client.session_transaction() as session:
        session['_csrf_token'] = CSRF
    response = client.post(path, data={'csrf_token': CSRF, 'location_query': '测试地点'})
    assert response.status_code == 302
    assert response.location == landing
    with client.session_transaction() as session:
        assert session['_flashes'][-1] == ('error', notice)
    assert Pair.query.count() == 0
