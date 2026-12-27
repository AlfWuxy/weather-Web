"""家庭成员两个网页新增入口的提交与回显契约。"""
import json
from urllib.parse import urlsplit

import pytest

from core.db_models import FamilyMember, FamilyMemberProfile, UsageEvent, User


CREATE_ROUTES = [
    ('/family-members', 'family_members'),
    ('/family-members/new', 'family_member_new'),
]


@pytest.fixture
def owner(client, db_session, monkeypatch):
    user = User(username='test_family_owner', password_hash='unused')
    db_session.add(user)
    db_session.commit()
    with client.session_transaction() as session:
        session.update(_user_id=str(user.id), _fresh=True, _csrf_token='test-csrf')
    monkeypatch.setattr('blueprints.health.get_weather_with_cache', lambda _: ({}, False))
    return user


@pytest.mark.parametrize(('path', 'via'), CREATE_ROUTES)
def test_create_links_member_profile_and_event_to_owner(client, owner, path, via):
    page = client.get(path)
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    if via == 'family_member_new':
        assert '添加家庭成员' in body and '创建成员' in body
        assert 'action="/family-members/new"' in body
    else:
        assert '你正在关注的家人' in body and 'href="/family-members/new"' in body

    response = client.post(path, data={
        'csrf_token': 'test-csrf', 'name': '合成成员', 'relation': '家人', 'age': '73',
        'gender': '女', 'chronic_diseases': ['高血压', '糖尿病'], 'chronic_disease_other': '高血压',
        'bp_sys': '125', 'bp_dia': '80', 'alert_enabled': 'on', 'share_with_doctor': 'on',
        'threshold_high_temp': '30.5', 'threshold_low_temp': 'NaN',
        'notify_channels': ['站内通知', '邮件'],
    }, follow_redirects=True)
    assert [item.status_code for item in response.history] == [302]
    assert response.request.path == '/family-members' and response.status_code == 200
    assert '家庭成员已添加' in response.get_data(as_text=True)

    member = FamilyMember.query.one()
    assert (member.user_id, member.name, member.relation, member.age, member.gender) == (
        owner.id, '合成成员', '家人', 73, '女性'
    )
    assert json.loads(member.chronic_diseases) == ['高血压', '糖尿病']
    profile = FamilyMemberProfile.query.one()
    assert profile.member_id == member.id and profile.alert_enabled and profile.share_with_doctor
    assert json.loads(profile.metrics) == {'blood_pressure': '125/80'}
    assert json.loads(profile.weather_thresholds) == {'high_temp': 30.5}
    assert json.loads(profile.contact_prefs)['channels'] == ['站内通知', '邮件']
    event = UsageEvent.query.filter_by(event_type='elder_profile_created').one()
    assert (event.user_id, event.member_id, event.source) == (owner.id, member.id, 'web')
    assert json.loads(event.meta_json) == {'via': via}


@pytest.mark.parametrize(('path', 'via'), CREATE_ROUTES)
def test_invalid_form_keeps_each_routes_error_response(client, owner, path, via):
    response = client.post(path, data={
        'csrf_token': 'test-csrf', 'name': '待校正成员', 'relation': '家人', 'gender': '无效选项',
    })
    if via == 'family_member_new':
        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert '添加家庭成员' in body and 'name="name" value="待校正成员"' in body
    else:
        assert response.status_code == 302 and response.headers['Location'] == '/family-members'
        body = client.get('/family-members').get_data(as_text=True)
    assert '性别选择不正确' in body
    assert FamilyMember.query.count() == FamilyMemberProfile.query.count() == 0
    assert UsageEvent.query.filter_by(event_type='elder_profile_created').count() == 0


@pytest.mark.parametrize('guest', [False, True], ids=['anonymous', 'guest'])
def test_create_requires_formal_login_for_both_routes(client, db_session, guest):
    if guest:
        assert client.get('/guest').status_code == 302
    with client.session_transaction() as session:
        session['_csrf_token'] = 'test-csrf'
    for path, _ in CREATE_ROUTES:
        response = client.post(path, data={'csrf_token': 'test-csrf', 'name': '合成成员'})
        assert response.status_code == 302
        assert urlsplit(response.headers['Location']).path == ('/dashboard' if guest else '/login')
    assert FamilyMember.query.count() == FamilyMemberProfile.query.count() == 0
    assert UsageEvent.query.filter_by(event_type='elder_profile_created').count() == 0
