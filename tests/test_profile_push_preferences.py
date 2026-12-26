"""核对网页资料和小程序推送设置共用账号时的字段归属。"""
import re

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from core.db_models import User
from core.usage import create_api_token


@pytest.fixture
def account(client, db_session):
    owner = User(
        username='profile-settings', password_hash='unused', age=62, gender='女性',
        email='profile@example.invalid', has_chronic_disease=True, chronic_diseases='["测试类别"]',
        wxpusher_uid='UID_BEFORE', push_enabled=True,
    )
    db_session.add(owner)
    db_session.commit()
    with client.session_transaction() as session:
        session['_user_id'] = str(owner.id)
        session['_fresh'] = True
        session['_csrf_token'] = 'profile-settings-csrf'
    return owner, {'Authorization': f'Bearer {create_api_token(owner.id)}'}


def _post(client, **fields):
    return client.post('/profile', data={'csrf_token': 'profile-settings-csrf', **fields})


def _account_details(user):
    return user.age, user.gender, user.email, user.has_chronic_disease, user.chronic_diseases


def _form_owner(html):
    markers = re.findall(r'name="profile_owner_id" value="([^"]+)"', html)
    assert len(markers) == 2 and markers[0] == markers[1]
    return markers[0]


def test_separate_forms_and_stale_basic_save(client, db_session, account):
    owner, headers = account
    html = client.get('/profile').get_data(as_text=True)
    forms = re.findall(r'<form\b[^>]*>.*?</form>', html, re.S)
    basic = next(form for form in forms if 'name="age"' in form)
    push = next(form for form in forms if 'name="wxpusher_uid"' in form)
    assert 'name="push_enabled"' not in basic and 'name="wxpusher_uid"' not in basic
    assert 'name="age"' not in push and 'name="form_id" value="push"' in push
    assert all('name="csrf_token"' in form for form in (basic, push))

    # 网页已打开，先由小程序更新，再从原网页保存年龄。
    changed = {'wxpusher_uid': 'UID_MINI', 'push_enabled': False}
    saved = client.patch('/mp/api/v1/me', json=changed, headers=headers)
    assert saved.status_code == 200 and saved.get_json()['data'] == changed
    assert _post(client, form_id='basic', age='63').status_code == 302
    db_session.expire_all()
    assert owner.age == 63
    current = client.get('/mp/api/v1/me', headers=headers).get_json()['data']
    assert (current['wxpusher_uid'], current['push_enabled']) == ('UID_MINI', False)


@pytest.mark.parametrize('form_id', ['push', 'basic', None])
def test_push_only_preserves_account_details(client, db_session, account, form_id):
    owner, headers = account
    details = _account_details(owner)
    fields = {'form_id': form_id} if form_id else {}
    for _ in range(2):
        assert _post(client, **fields, wxpusher_uid=' UID_WEB ').status_code == 302
    db_session.expire_all()
    assert _account_details(owner) == details
    assert (owner.wxpusher_uid, owner.push_enabled) == ('UID_WEB', False)
    result = client.get('/mp/api/v1/me', headers=headers).get_json()['data']
    assert result['wxpusher_uid'] == 'UID_WEB' and result['push_enabled'] is False


@pytest.mark.parametrize('form_id', ['basic', None])
def test_legacy_combined_form_with_explicit_push_fields(client, db_session, account, form_id):
    owner, _ = account
    fields = {'form_id': form_id} if form_id else {}
    assert _post(client, **fields, age='64', wxpusher_uid='UID_LEGACY', push_enabled='on').status_code == 302
    db_session.expire_all()
    assert (owner.age, owner.wxpusher_uid, owner.push_enabled) == (64, 'UID_LEGACY', True)
    assert _post(client, **fields, age='65').status_code == 302
    db_session.expire_all()
    assert (owner.age, owner.wxpusher_uid, owner.push_enabled) == (65, 'UID_LEGACY', True)


def test_push_form_requires_uid_field_and_preserves_unrelated_fields(client, db_session, account):
    owner, _ = account
    details = _account_details(owner)
    assert _post(client, form_id='push').status_code == 302
    db_session.expire_all()
    assert (owner.wxpusher_uid, owner.push_enabled) == ('UID_BEFORE', True)
    # 空输入与没有发送该控件不同。服务端回显实际关闭结果。
    assert _post(client, form_id='push', wxpusher_uid='', push_enabled='on', age='1').status_code == 302
    db_session.expire_all()
    assert _account_details(owner) == details
    assert (owner.wxpusher_uid, owner.push_enabled) == (None, False)
    assert '已关闭自动推送' in client.get('/profile').get_data(as_text=True)


@pytest.mark.parametrize(('legacy_uid', 'enable'), [(None, True), ('', False), ('   ', True)])
def test_profile_displays_unusable_push_as_off_until_explicit_save(client, db_session, account, legacy_uid, enable):
    owner, _ = account
    owner.wxpusher_uid = legacy_uid
    owner.push_enabled = True
    db_session.commit()

    html = client.get('/profile').get_data(as_text=True)
    toggle = r'<input\b[^>]*\bid="push_enabled"[^>]*>'
    assert 'checked' not in re.search(toggle, html).group()
    assert 'name="wxpusher_uid" value=""' in html
    assert '原设置缺少接收码，自动推送未开启' in html
    db_session.expire_all()
    assert (owner.wxpusher_uid, owner.push_enabled) == (legacy_uid, True)

    fields = {'wxpusher_uid': 'UID_REPAIRED', 'push_enabled': 'on'} if enable else {'wxpusher_uid': ''}
    assert _post(client, form_id='push', profile_owner_id=_form_owner(html), **fields).status_code == 302
    repaired = client.get('/profile').get_data(as_text=True)
    assert ('checked' in re.search(toggle, repaired).group()) is enable
    assert '原设置缺少接收码' not in repaired
    db_session.expire_all()
    assert (owner.wxpusher_uid, owner.push_enabled) == (('UID_REPAIRED' if enable else None), enable)


def test_legacy_combined_save_rolls_back_on_conflict(client, db_session, account):
    owner, _ = account
    details = _account_details(owner)
    db_session.add(User(username='second-fixture', password_hash='unused', email='taken@example.invalid'))
    db_session.commit()
    result = _post(client, form_id='basic', email='taken@example.invalid', age='64',
                   wxpusher_uid='UID_NEW')
    assert result.status_code == 302
    assert '设置保存失败' in client.get('/profile').get_data(as_text=True)
    db_session.expire_all()
    assert _account_details(owner) == details
    assert (owner.wxpusher_uid, owner.push_enabled) == ('UID_BEFORE', True)


def test_limited_mp_write_keeps_last_accepted_web_settings(app, client, db_session, account):
    owner, headers = account
    app.config['RATE_LIMIT_MP_WRITE'] = '1 per minute'
    changed = {'wxpusher_uid': 'UID_MINI', 'push_enabled': False}
    assert client.patch('/mp/api/v1/me', json=changed, headers=headers).status_code == 200
    assert _post(client, form_id='push', wxpusher_uid='UID_WEB', push_enabled='on').status_code == 302
    denied = client.patch('/mp/api/v1/me', json=changed, headers=headers)
    assert denied.status_code == 429
    db_session.expire_all()
    assert (owner.wxpusher_uid, owner.push_enabled) == ('UID_WEB', True)


@pytest.mark.parametrize('last_channel', ['web', 'mp'])
def test_interleaved_requests_commit_the_whole_push_setting(app, client, db_session, account, last_channel):
    owner, headers = account
    owner.push_enabled = False
    db_session.commit()

    def save(channel):
        # 各 HTTP 请求使用不同的会话，即使内层请求在外层事务刷新前完成。
        with app.app_context():
            if channel == 'web':
                assert _post(client, form_id='push', wxpusher_uid='UID_BEFORE', push_enabled='on').status_code == 302
            else:
                result = client.patch('/mp/api/v1/me', json={'wxpusher_uid': None, 'push_enabled': False},
                                      headers=headers)
                assert result.status_code == 200

    connections = []

    def interleave(session, _context, _instances):
        if any(isinstance(row, User) for row in session.dirty):
            connections.append(id(session.connection().connection.driver_connection))
            if len(connections) == 1:
                save('mp' if last_channel == 'web' else 'web')

    event.listen(Session, 'before_flush', interleave)
    try:
        save(last_channel)
    finally:
        event.remove(Session, 'before_flush', interleave)
    assert len(set(connections)) == 2
    db_session.expire_all()
    expected = ('UID_BEFORE', True) if last_channel == 'web' else (None, False)
    assert (owner.wxpusher_uid, owner.push_enabled) == expected


def test_forms_from_previous_account_cannot_edit_current_account(app, client, db_session, account):
    first, _ = account
    second = User(username='new-profile-owner', age=48, wxpusher_uid='UID_SECOND', push_enabled=False)
    second.set_password('Fixture123!')
    db_session.add(second)
    db_session.commit()
    with app.app_context():
        old_html = client.get('/profile').get_data(as_text=True)
    marker = _form_owner(old_html)
    with app.app_context():
        assert client.post('/logout', data={'csrf_token': 'profile-settings-csrf'}).status_code == 302
    with app.app_context():
        login = client.post('/login', data={'username': second.username, 'password': 'Fixture123!',
                                            'csrf_token': 'profile-settings-csrf'})
        assert login.status_code == 302
    for fields in ({'form_id': 'basic', 'age': '90'},
                   {'form_id': 'push', 'wxpusher_uid': 'UID_STALE', 'push_enabled': 'on'}):
        with app.app_context():
            assert _post(client, profile_owner_id=marker, **fields).status_code == 302
        with app.app_context():
            current = client.get('/profile').get_data(as_text=True)
    db_session.expire_all()
    assert (first.age, first.wxpusher_uid, first.push_enabled) == (62, 'UID_BEFORE', True)
    assert (second.age, second.wxpusher_uid, second.push_enabled) == (48, 'UID_SECOND', False)
    assert 'UID_SECOND' not in old_html
    assert '账号已切换' in current and 'UID_BEFORE' not in current


@pytest.mark.parametrize('legacy_timestamp', [False, True], ids=['created-at', 'legacy-null'])
def test_form_owner_survives_reload_but_not_reuse_of_account_id(app, client, db_session, legacy_timestamp):
    def create_user(name):
        user = User(id=420, username=name, password_hash='unused', wxpusher_uid='UID_CURRENT', push_enabled=True)
        db_session.add(user)
        db_session.commit()
        if legacy_timestamp:
            # 历史建号时间允许为空；两条合成账号都按相同的旧库条件读取。
            user.created_at = None
            db_session.commit()
        return user

    original = create_user('original-user')
    with client.session_transaction() as session:
        session['_user_id'] = str(original.id)
        session['_fresh'] = True
        session['_csrf_token'] = 'profile-settings-csrf'
    with app.app_context():
        marker = _form_owner(client.get('/profile').get_data(as_text=True))
    with app.app_context():
        assert _post(client, form_id='push', profile_owner_id=marker, wxpusher_uid='UID_VERIFY').status_code == 302
    db_session.expire_all()
    assert (original.wxpusher_uid, original.push_enabled) == ('UID_VERIFY', False)

    db_session.delete(original)
    db_session.commit()
    replacement = create_user('replacement-user')
    with app.app_context():
        assert _post(client, form_id='push', profile_owner_id=marker, wxpusher_uid='UID_OLD').status_code == 302
    db_session.expire_all()
    assert (replacement.wxpusher_uid, replacement.push_enabled) == ('UID_CURRENT', True)
    with app.app_context():
        html = client.get('/profile').get_data(as_text=True)
    assert _form_owner(html) != marker and '账号已切换' in html
