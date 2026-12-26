"""通过真实小程序表单路由验证正文解析和业务写入边界。"""
from unittest.mock import Mock

import pytest

from core.db_models import FamilyMember, FamilyMemberProfile, Pair, UsageEvent, User
from core.usage import create_api_token


FORMS = [('PATCH', '/me'), ('POST', '/elders'), ('PATCH', '/elders/{pair_id}')]


@pytest.fixture
def form_account(db_session):
    owner = User(username='form-payload', password_hash='unused',
                 wxpusher_uid='UID_EXISTING', push_enabled=True)
    db_session.add(owner)
    db_session.flush()
    member = FamilyMember(user_id=owner.id, name='测试成员', chronic_diseases='["测试项"]')
    db_session.add(member)
    db_session.flush()
    pair = Pair(caregiver_id=owner.id, member_id=member.id, community_code='原社区',
                location_query='原地点', elder_code='form-elder', short_code='form01')
    db_session.add(pair)
    db_session.commit()
    return owner, member, pair, {'Authorization': f'Bearer {create_api_token(owner.id)}'}


@pytest.mark.parametrize('method,path', FORMS)
def test_non_object_and_unreadable_forms_leave_records_intact(client, db_session, form_account, method, path):
    owner, member, pair, headers = form_account
    url = '/mp/api/v1' + path.format(pair_id=pair.id)
    for body, mime in (
        (b'null', 'application/json'), (b'[]', 'application/json'), (b'["item"]', 'application/json'),
        (b'false', 'application/json'), (b'1', 'application/json'), (b'"text"', 'application/json'),
        (b'{"broken":', 'application/json'), (b'\xff', 'application/json'), (b'', 'application/json'),
        (b'{}', 'text/plain'), (b'{"extra": NaN}', 'application/json'),
    ):
        response = client.open(url, method=method, headers=headers, data=body, content_type=mime)
        assert (response.status_code, response.get_json()) == (400, {'success': False, 'error': 'invalid_payload'})
        db_session.expire_all()
        assert (owner.wxpusher_uid, owner.push_enabled) == ('UID_EXISTING', True)
        assert (member.name, member.chronic_diseases) == ('测试成员', '["测试项"]')
        assert (pair.location_query, pair.community_code) == ('原地点', '原社区')
        assert (FamilyMember.query.count(), FamilyMemberProfile.query.count(), Pair.query.count()) == (1, 0, 1)
        assert UsageEvent.query.count() == 0


@pytest.mark.parametrize('failure', ['short-read', 'decoder-limit'])
def test_stream_or_decoder_failure_preserves_settings(app, client, db_session, form_account, monkeypatch, failure):
    owner, _, _, headers = form_account
    overrides = {'CONTENT_LENGTH': '5'} if failure == 'short-read' else {}
    # 不同 Python 版本可解析的嵌套深度不同，直接模拟底层解码器报告无法解析。
    with monkeypatch.context() as patch:
        if failure == 'decoder-limit':
            from flask.json.provider import DefaultJSONProvider
            patch.setattr(DefaultJSONProvider, 'loads', Mock(side_effect=RecursionError))
        result = client.patch('/mp/api/v1/me', headers=headers, content_type='application/json',
                              data=b'{}', environ_overrides=overrides)
    assert (result.status_code, result.get_json()) == (400, {'success': False, 'error': 'invalid_payload'})
    db_session.expire_all()
    assert (owner.wxpusher_uid, owner.push_enabled) == ('UID_EXISTING', True)
    assert UsageEvent.query.count() == 0


def test_explicit_empty_form_retains_each_response_and_event(client, db_session, form_account):
    owner, member, pair, headers = form_account
    settings = client.patch('/mp/api/v1/me', json={}, headers=headers)
    assert (settings.status_code, settings.get_json()) == (
        200, {'success': True, 'data': {'wxpusher_uid': None, 'push_enabled': False}})
    create = client.post('/mp/api/v1/elders', json={}, headers=headers)
    assert (create.status_code, create.get_json()) == (400, {'success': False, 'error': 'missing_fields'})
    edit = client.patch(f'/mp/api/v1/elders/{pair.id}', data='{}',
                        content_type='application/merge-patch+json', headers=headers)
    assert (edit.status_code, edit.get_json()) == (200, {'success': True})
    db_session.expire_all()
    assert (owner.wxpusher_uid, owner.push_enabled) == (None, False)
    assert (pair.location_query, member.chronic_diseases) == ('原地点', '["测试项"]')
    assert [event.event_type for event in UsageEvent.query.order_by(UsageEvent.id)] == [
        'settings_updated', 'elder_profile_updated']


def test_normal_forms_still_save_through_all_three_endpoints(client, db_session, form_account):
    owner, _, _, headers = form_account
    changed = {'wxpusher_uid': 'UID_CHANGED', 'push_enabled': True}
    settings = client.patch('/mp/api/v1/me', json=changed, headers=headers)
    assert settings.status_code == 200 and settings.get_json()['data'] == changed
    created = client.post('/mp/api/v1/elders', json={'name': '新成员', 'location_query': '新地点'}, headers=headers)
    assert created.status_code == 200 and created.get_json()['success'] is True
    ids = created.get_json()['data']
    written = client.patch(f'/mp/api/v1/elders/{ids["pair_id"]}', headers=headers,
                           json={'location_query': '更新地点', 'chronic_diseases': ['测试分类']})
    assert (written.status_code, written.get_json()) == (200, {'success': True})
    db_session.expire_all()
    assert owner.wxpusher_uid == 'UID_CHANGED'
    assert db_session.get(Pair, ids['pair_id']).location_query == '更新地点'
    assert db_session.get(FamilyMember, ids['member_id']).chronic_diseases == '["测试分类"]'


@pytest.mark.parametrize('method,path', FORMS)
def test_form_authentication_and_limits_run_before_parsing(app, client, form_account, method, path):
    _, _, pair, headers = form_account
    url = '/mp/api/v1' + path.format(pair_id=pair.id)
    app.config['RATE_LIMIT_MP_WRITE'] = '1 per minute'
    invalid = {'method': method, 'data': 'null', 'content_type': 'application/json'}
    first = client.open(url, **invalid)
    assert (first.status_code, first.get_json()) == (401, {'success': False, 'error': 'unauthorized'})
    assert client.open(url, headers=headers, **invalid).status_code == 429
    assert UsageEvent.query.count() == 0


def test_missing_pair_is_checked_before_edit_body(client, form_account):
    _, _, pair, headers = form_account
    missing = client.patch(f'/mp/api/v1/elders/{pair.id + 1}', data='null',
                           content_type='application/json', headers=headers)
    assert (missing.status_code, missing.get_json()) == (404, {'success': False, 'error': 'not_found'})
