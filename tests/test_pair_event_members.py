"""已授权业务操作派生埋点时，成员须属于配对的照护人。"""
import json

import pytest

from core.db_models import DailyStatus, Debrief, FamilyMember, Pair, UsageEvent, User
from core.security import hash_short_code
from core.usage import create_api_token


@pytest.fixture
def accounts(client, db_session, monkeypatch):
    owner = User(username='event-owner', role='caregiver', password_hash='unused')
    admin = User(username='event-admin', role='admin', password_hash='unused')
    db_session.add_all([owner, admin])
    db_session.flush()
    own = FamilyMember(user_id=owner.id, name='配对成员', chronic_diseases='["原分类"]')
    foreign = FamilyMember(user_id=admin.id, name='其他成员', chronic_diseases='["原分类"]')
    pair = Pair(caregiver_id=owner.id, community_code='测试社区', elder_code='test-member-event',
                short_code='78524613', short_code_hash=hash_short_code('78524613'), status='active')
    db_session.add_all([own, foreign, pair])
    db_session.commit()
    monkeypatch.setattr('services.public_actions.get_weather_with_cache', lambda _: (None, False))
    monkeypatch.setattr('services.user.caregiver_service.load_heat_risk', lambda _: (None, None, None))
    with client.session_transaction() as state:
        state['_csrf_token'] = 'pair-event'
    return owner, admin, own, foreign, pair


def login(client, user):
    with client.session_transaction() as state:
        state['_user_id'] = str(user.id)
        state['_fresh'] = True


@pytest.mark.parametrize('binding', ['own', 'foreign', 'none'])
@pytest.mark.parametrize('route,event_type', [
    ('mp-location', 'elder_profile_updated'), ('mp-chronic', 'elder_profile_updated'),
    ('caregiver', 'feedback_submitted'), ('admin', 'feedback_submitted'),
    ('confirm', 'checkin_confirmed'), ('help', 'help_flagged'), ('debrief', 'feedback_submitted'),
])
def test_pair_event_links_only_members_owned_by_pair_caregiver(client, db_session, accounts,
                                                               binding, route, event_type):
    owner, admin, own, foreign, pair = accounts
    pair.member_id = {'own': own.id, 'foreign': foreign.id, 'none': None}[binding]
    db_session.commit()
    form = {'csrf_token': 'pair-event', 'short_code': pair.short_code}
    actor = admin if route == 'admin' else owner
    if route.startswith('mp-'):
        token = create_api_token(owner.id)
        payload = {'location_query': '更新地点'}
        if route == 'mp-chronic':
            payload['chronic_diseases'] = ['新分类']
        response = client.patch(f'/mp/api/v1/elders/{pair.id}', json=payload,
                                headers={'Authorization': f'Bearer {token}'})
        assert response.status_code == 200 and response.get_json() == {'success': True}
        assert pair.location_query == '更新地点'
        expected_chronic = ['新分类'] if route == 'mp-chronic' and binding == 'own' else ['原分类']
        assert json.loads(own.chronic_diseases) == expected_chronic
        assert json.loads(foreign.chronic_diseases) == ['原分类']
        source = 'miniprogram'
    elif route in ('caregiver', 'admin'):
        login(client, actor)
        response = client.post(f'/caregiver/pair/{pair.id}/action-log', data={**form, 'caregiver_actions': 'remind'})
        assert response.status_code == 302
        assert json.loads(DailyStatus.query.filter_by(pair_id=pair.id).one().caregiver_actions) == ['remind']
        source = 'web'
    else:
        if route == 'debrief':
            form.update(debrief_optin='0', question_1='部分完成')
        response = client.post(f'/action/{route}', data=form)
        assert response.status_code == 200
        status = DailyStatus.query.filter_by(pair_id=pair.id).one()
        if route == 'confirm':
            assert status.confirmed_at is not None
        elif route == 'help':
            assert status.help_flag
        else:
            assert Debrief.query.one().pair_id is None
        source = 'web'
    event = UsageEvent.query.one()
    assert (event.event_type, event.source, event.user_id, event.pair_id) == (event_type, source, actor.id, pair.id)
    assert event.member_id == (own.id if binding == 'own' else None)


@pytest.mark.parametrize('route', ['confirm', 'help', 'debrief', 'foreign-mp', 'owner-mp', 'caregiver'])
def test_inactive_and_foreign_pairs_preserve_route_access(client, db_session, accounts, route):
    owner, admin, own, _, pair = accounts
    pair.status = 'inactive'
    pair.member_id = own.id
    db_session.commit()
    form = {'csrf_token': 'pair-event', 'short_code': pair.short_code}
    if route in ('confirm', 'help', 'debrief'):
        assert client.post(f'/action/{route}', data=form).location == '/action'
        assert UsageEvent.query.count() == 0
        return
    if route == 'caregiver':
        login(client, owner)
        assert client.post(f'/caregiver/pair/{pair.id}/action-log', data=form).location == f'/caregiver/pair/{pair.id}'
        event_type = 'feedback_submitted'
    else:
        token = create_api_token(admin.id if route == 'foreign-mp' else owner.id)
        response = client.patch(f'/mp/api/v1/elders/{pair.id}', headers={'Authorization': f'Bearer {token}'}, json={})
        if route == 'foreign-mp':
            assert response.status_code == 404 and UsageEvent.query.count() == 0
            return
        assert response.status_code == 200
        event_type = 'elder_profile_updated'
    event = UsageEvent.query.one()
    assert (event.event_type, event.user_id, event.member_id) == (event_type, owner.id, own.id)


@pytest.mark.parametrize('route', ['mp', 'public'])
def test_rebound_pair_does_not_move_previous_event_to_new_member(client, db_session, accounts, monkeypatch, route):
    from sqlalchemy import update
    from core.extensions import db

    owner, admin, own, replacement, pair = accounts
    pair.member_id = own.id
    db_session.commit()
    token = create_api_token(owner.id)
    pair_id, owner_id, new_owner, new_member, code = pair.id, owner.id, admin.id, replacement.id, pair.short_code
    original_commit = db_session.commit
    switched = []

    def commit_then_rebind():
        # 在业务写入已提交、事件尚未写入的间隙，用独立连接模拟另一笔换绑事务。
        acted = any(isinstance(row, Pair) and row.id == pair_id for row in db_session.dirty)
        original_commit()
        if acted and not switched:
            with db.engine.begin() as connection:
                connection.execute(update(Pair).where(Pair.id == pair_id)
                                   .values(caregiver_id=new_owner, member_id=new_member))
            switched.append(True)

    monkeypatch.setattr(db_session, 'commit', commit_then_rebind)
    if route == 'mp':
        response = client.patch(f'/mp/api/v1/elders/{pair_id}', headers={'Authorization': f'Bearer {token}'},
                                json={'location_query': '更新地点'})
    else:
        response = client.post('/action/confirm', data={'csrf_token': 'pair-event', 'short_code': code})
    assert response.status_code == 200 and switched
    db_session.expire_all()
    assert (pair.caregiver_id, pair.member_id) == (new_owner, new_member)
    logged = UsageEvent.query.one()
    assert (logged.user_id, logged.pair_id, logged.member_id) == (owner_id, pair_id, None)
