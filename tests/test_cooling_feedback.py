"""实际渲染、表单权限和不同反馈对公开清单的影响。"""
import re
from datetime import timedelta

import pytest
from werkzeug.datastructures import MultiDict

from core.db_models import CoolingFeedback, CoolingResource, Pair, User
from core.security import hash_short_code
from core.time_utils import utcnow
from services import cooling_service


def _pair(db_session, owner, index):
    code = f'81{index:06d}'
    pair = Pair(caregiver_id=owner.id, community_code='都昌', elder_code=f'cool-{index}',
                short_code=code, short_code_hash=hash_short_code(code),
                short_code_expires_at=utcnow() + timedelta(hours=1), status='active')
    db_session.add(pair)
    db_session.commit()
    return pair


@pytest.fixture
def scene(app, db_session, monkeypatch):
    app.config['WECHAT_FORMAL_RUNTIME'] = False
    monkeypatch.setattr('services.public_service.get_weather_with_cache', lambda _: ({}, False))
    monkeypatch.setattr('blueprints.public._public_cooling_candidates', lambda: [])
    owner = User(username='cooling-caregiver', role='caregiver', password_hash='unused')
    resource = CoolingResource(
        community_code='都昌', name='测试图书馆', is_active=True, verify_method='phone',
        last_verified_at=utcnow() - timedelta(hours=1), open_during_alert='conditional',
        latitude=29.27, longitude=116.2, coordinate_system='GCJ-02',
        coordinate_verified_at=utcnow(), coordinate_source='manual',
    )
    db_session.add_all([resource, owner])
    db_session.flush()
    return owner, _pair(db_session, owner, 1), resource


def _bind(client, pair):
    with client.session_transaction() as state:
        state['pair_session_id'] = pair.id
        state['pair_session_code'] = pair.short_code


def _login(client, owner):
    with client.session_transaction() as state:
        state['_user_id'] = owner.get_id()
        state['_fresh'] = True


def _form(client, resource, code='closed'):
    response = client.get('/cooling')
    assert response.status_code == 200
    assert 'no-store' in response.headers['Cache-Control']
    action = f'/cooling/{resource.id}/feedback'
    form = re.search(rf'<form method="post" action="{action}".*?</form>',
                     response.get_data(as_text=True), re.S).group()
    fields = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]+)"', form))
    assert set(fields) == {'csrf_token', 'context'}
    assert 'pair_id' not in form and 'short_code' not in form
    assert '没找到这个地方' in form and '去时没开门' in form
    assert '已关闭 / 找不到' not in form
    assert form.index('我们会记下你的反馈，但不提供接送。') < form.index('value="need_ride"')
    assert dict(re.findall(r'name="code" value="(\w+)">([^<]+)</button>', form)) == {
        'closed': '去时没开门', 'not_found': '没找到这个地方',
        'need_ride': '需要接送', 'reachable': '能到达',
    }
    return action, dict(fields, code=code)


def test_independent_not_found_reports_never_count_as_closed(scene, client, db_session):
    owner, first, resource = scene
    second = _pair(db_session, owner, 2)
    for pair in (first, second):
        _bind(client, pair)
        action, form = _form(client, resource, 'not_found')
        response = client.post(action, data=form)
        assert response.status_code == 303
        assert response.location.endswith('/cooling')
    assert cooling_service.compute_verify_status(resource) == 'verified'
    reports = CoolingFeedback.query.order_by(CoolingFeedback.id).all()
    assert [(r.code, r.channel, r.pair_id) for r in reports] == [
        ('not_found', 'web_shortcode', first.id),
        ('not_found', 'web_shortcode', second.id),
    ]
    for pair, expected in ((first, 'verified'), (first, 'verified'), (second, 'closed_reported')):
        _bind(client, pair)
        action, form = _form(client, resource)
        assert client.post(action, data=form).status_code == 303
        assert cooling_service.compute_verify_status(resource) == expected
    body = client.get('/cooling').get_data(as_text=True)
    assert '有人反馈去时没开门，还需要核实。' in body
    assert 'data-cooling-resource-id=' not in body
    assert '/feedback' not in body
    assert 'id="coolingMapData" type="application/json">[]</script>' in body


def test_signed_in_caregiver_can_record_a_need_but_is_not_promised_transport(scene, client):
    owner, pair, resource = scene
    _login(client, owner)
    action, form = _form(client, resource, 'need_ride')
    response = client.post(action, data=form, follow_redirects=True)
    assert response.status_code == 200
    assert '已记下你的接送需求。这里只做记录，不安排接送。' in response.get_data(as_text=True)
    report = CoolingFeedback.query.one()
    assert (report.code, report.pair_id, report.channel) == ('need_ride', pair.id, 'web_caregiver')


def test_caregiver_with_multiple_pairs_chooses_before_reporting(scene, client, db_session):
    owner, _, resource = scene
    _login(client, owner)
    action, old_form = _form(client, resource)
    other = _pair(db_session, owner, 2)
    body = client.get('/cooling').get_data(as_text=True)
    assert '你照护了多位家人' in body
    assert '/feedback' not in body
    assert client.post(action, data=old_form).status_code == 403
    _bind(client, other)
    assert client.post(action, data=old_form).status_code == 403
    action, form = _form(client, resource, 'reachable')
    assert client.post(action, data=form).status_code == 303
    assert CoolingFeedback.query.one().pair_id == other.id


@pytest.mark.parametrize('state', [
    'read_only', 'read_only_with_login', 'guest', 'anonymous', 'revoked_pair',
    'deleted_owner', 'role_changed', 'expired', 'no_expiry', 'wrong_hash',
    'rotated', 'qa_pair', 'qa_owner', 'other_owner', 'missing_code',
])
def test_denied_actor_has_no_controls_and_cannot_reuse_form(state, app, scene, client, db_session):
    owner, pair, resource = scene
    _bind(client, pair)
    action, form = _form(client, resource)
    if state.startswith('read_only'):
        app.config['WECHAT_FORMAL_RUNTIME'] = True
        app.config['WEB_PRIVATE_FEATURES_ENABLED'] = state == 'read_only_with_login'
    elif state == 'revoked_pair':
        pair.status = 'inactive'
    elif state == 'deleted_owner':
        owner.deleted_at = utcnow()
    elif state == 'role_changed':
        owner.role = 'community'
    elif state == 'expired':
        pair.short_code_expires_at = utcnow() - timedelta(minutes=1)
    elif state == 'no_expiry':
        pair.short_code_expires_at = None
    elif state == 'wrong_hash':
        pair.short_code_hash = hash_short_code('81111111')
    elif state == 'rotated':
        pair.short_code = '81111111'
        pair.short_code_hash = hash_short_code(pair.short_code)
    elif state == 'qa_pair':
        pair.elder_code = 'qa_cooling'
    elif state == 'qa_owner':
        owner.username = 'qa_cooling_owner'
    elif state == 'other_owner':
        other = User(username='other-caregiver', role='caregiver', password_hash='unused')
        db_session.add(other)
        db_session.flush()
        _login(client, other)
    else:
        with client.session_transaction() as data:
            if state == 'guest':
                data['guest_id'] = 'guest_cooling'
            elif state == 'anonymous':
                data.pop('pair_session_id')
                data.pop('pair_session_code')
            elif state == 'missing_code':
                data.pop('pair_session_code')
    db_session.commit()
    assert '/feedback' not in client.get('/cooling').get_data(as_text=True)
    assert client.post(action, data=form).status_code == 403
    assert CoolingFeedback.query.count() == 0


def test_invalid_csrf_extra_fields_duplicate_codes_and_free_text_are_rejected(scene, client):
    _, pair, resource = scene
    _bind(client, pair)
    action, form = _form(client, resource)
    for invalid in (dict(form, csrf_token='bad'), dict(form, code='other'),
                    dict(form, code=' closed '), dict(form, code='无法找到'),
                    dict(form, pair_id=pair.id), dict(form, note='不要保存自由文本'),
                    dict(form, channel='web_caregiver'), dict(form, context='非法内容')):
        assert client.post(action, data=invalid).status_code == 400
    repeated = MultiDict(form)
    repeated.add('code', 'not_found')
    assert client.post(action, data=repeated).status_code == 400
    assert client.post(action, json=form).status_code == 400
    assert client.post(action + '?code=closed', data=form).status_code == 400
    assert client.post(action, data=dict(form, context='0' * 64)).status_code == 403
    assert CoolingFeedback.query.count() == 0


@pytest.mark.parametrize('change,response_code', [
    ('reverified', 403), ('inactive', 404), ('stale', 404), ('unknown', 404),
])
def test_old_form_fails_after_resource_changes(change, response_code, scene, client, db_session):
    _, pair, resource = scene
    _bind(client, pair)
    action, data = _form(client, resource)
    if change == 'reverified':
        resource.last_verified_at = utcnow()
    elif change == 'inactive':
        resource.is_active = False
    elif change == 'stale':
        resource.last_verified_at = utcnow() - timedelta(days=31)
    else:
        resource.last_verified_at = None
    db_session.commit()
    assert client.post(action, data=data).status_code == response_code
    assert CoolingFeedback.query.count() == 0


def test_failed_feedback_does_not_claim_success(scene, client, monkeypatch):
    _, pair, resource = scene
    _bind(client, pair)
    action, data = _form(client, resource)

    def fail(*args, **kwargs):
        raise RuntimeError('离线模拟写入失败')

    monkeypatch.setattr('blueprints.public.record_feedback', fail)
    response = client.post(action, data=data, follow_redirects=True)
    body = response.get_data(as_text=True)
    assert '暂时没能确认反馈是否记下' in body
    assert '已记下你的反馈' not in body
    assert CoolingFeedback.query.count() == 0


def test_latest_closure_by_pair_excludes_qa_and_pre_verification_records(scene, db_session):
    owner, first, resource = scene
    second = _pair(db_session, owner, 2)
    qa = _pair(db_session, owner, 3)
    qa.elder_code = 'QA_ignored'
    for pair, minutes in ((first, 63), (first, 4), (first, 3), (second, 61), (qa, 2)):
        db_session.add(CoolingFeedback(
            resource_id=resource.id, pair_id=pair.id, code='closed', channel='web',
            created_at=utcnow() - timedelta(minutes=minutes),
        ))
    db_session.commit()
    assert cooling_service._closed_pair_ids_after_verification(resource) == {first.id}
    assert cooling_service.compute_verify_status(resource) == 'verified'
    assert cooling_service.present_cooling_cards([resource])[0].verify_status == 'verified'


def test_admin_sees_plain_verification_status_with_one_feedback_query(scene, admin_client, db_session):
    from sqlalchemy import event
    from core.extensions import db

    _, _, resource = scene
    resource.transport_need = 'ride_needed'
    db_session.add_all([
        CoolingResource(community_code='都昌', name='过期地点', is_active=True,
                        last_verified_at=utcnow() - timedelta(days=31), verify_method='phone'),
        CoolingResource(community_code='都昌', name='未核实地点', is_active=True),
    ])
    db_session.commit()
    feedback_reads = []

    def count_feedback_reads(conn, cursor, statement, params, context, executemany):
        if 'FROM cooling_feedback' in statement:
            feedback_reads.append(statement)

    event.listen(db.engine, 'before_cursor_execute', count_feedback_reads)
    try:
        response = admin_client.get('/admin/cooling')
    finally:
        event.remove(db.engine, 'before_cursor_execute', count_feedback_reads)
    assert len(feedback_reads) == 1
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    for label in ('近期已核实', '电话', '高温预警时看情况开放', '需接送', '上次核实已超过 30 天', '还没核实'):
        assert label in body
    for code in ('>unverified<', '>conditional<', '>ride_needed<', '>stale<', '>phone<'):
        assert code not in body


def test_feedback_cannot_be_reassigned_to_another_verified_location(scene, client, db_session):
    _, pair, resource = scene
    other = CoolingResource(
        community_code='都昌', name='另一个地点', is_active=True, verify_method='phone',
        last_verified_at=resource.last_verified_at,
    )
    db_session.add(other)
    db_session.commit()
    _bind(client, pair)
    _, data = _form(client, resource)
    assert client.post(f'/cooling/{other.id}/feedback', data=data).status_code == 403
    assert CoolingFeedback.query.count() == 0


@pytest.mark.parametrize('code, channel', [
    ('closed ', 'web'), ('not_found', 'free_text'), ('地址', 'web'), (['closed'], 'web'),
])
def test_storage_rejects_non_codes(scene, code, channel):
    _, pair, resource = scene
    with pytest.raises(ValueError):
        cooling_service.record_feedback(resource, code, pair, channel)
    assert CoolingFeedback.query.count() == 0
