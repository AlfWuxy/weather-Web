"""离线核对家庭提醒的授权、短码、时间和隐私边界。"""
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from flask import template_rendered
import pytest

from core.db_models import FamilyMember, Pair, PairActionToken, User
from core.security import hash_short_code, verify_pair_token
from core.time_utils import utcnow
from services.user import caregiver_service


@pytest.fixture
def reminder_owner(app, client, db_session, monkeypatch):
    monkeypatch.setitem(app.config, 'PUBLIC_BASE_URL', 'https://safe.example')
    monkeypatch.setitem(app.config, 'WECHAT_FORMAL_RUNTIME', False)
    owner = User(username='reminder-owner', role='caregiver', password_hash='unused')
    stranger = User(username='unrelated-owner', role='caregiver', password_hash='unused')
    db_session.add_all([owner, stranger])
    db_session.flush()
    member = FamilyMember(user_id=owner.id, name='不应外发的姓名', relation='母亲',
                          chronic_diseases='["不应外发的健康记录"]')
    db_session.add(member)
    db_session.flush()

    def add_pair(user, code):
        pair = Pair(caregiver_id=user.id, status='active', short_code=code,
                    short_code_hash=hash_short_code(code), elder_code=f'fixture-{code}',
                    member_id=member.id if user is owner else None,
                    location_query='不应外发的住址', community_code='本地合成地点')
        db_session.add(pair)
        return pair

    pair = add_pair(owner, '01234567')
    foreign = add_pair(stranger, '12345678')
    db_session.commit()
    with client.session_transaction() as session:
        session.update(_user_id=owner.get_id(), _fresh=True)
    monkeypatch.setattr(caregiver_service, 'resolve_location',
                        lambda *args, **kwargs: {'location_code': '', 'provider': 'fallback'})
    return pair, foreign


def _template(client, **args):
    captured = {}

    def capture(sender, template, context, **kwargs):
        if template.name == 'caregiver_wechat_template.html':
            captured.update(context)
    with template_rendered.connected_to(capture, client.application):
        response = client.get('/caregiver/wechat_template', query_string=args)
    assert response.status_code == 200
    return captured, response.get_data(as_text=True)


def test_template_rebuilds_own_entry_without_copying_query_or_private_fields(client, reminder_owner):
    pair, _ = reminder_owner
    short_code = pair.short_code
    view, body = _template(client, pair_id=pair.id, token='unsafe-url-token',
                           community_code='未经核对的地点', short_code='12345678')
    message = view['reminder_message']
    assert '妈，今天要出门吗？' in message
    assert '做到了或者需要帮忙，点这里告诉我：https://safe.example/e/' in message
    assert f'短码：{short_code}' in message
    assert '要我帮忙就给我打电话' in message
    assert '复制链接和短码' in body
    for private in ('unsafe-url-token', '12345678', '未经核对的地点', '不应外发的'):
        assert private not in message
    link = urlsplit(view['reminder_entry']['link'])
    assert parse_qs(link.query) == {'short_code': [short_code]}
    token = PairActionToken.query.filter_by(pair_id=pair.id).one()
    assert verify_pair_token(link.path.removeprefix('/e/'), token.token_hash)
    assert token.used_at is None
    old, _ = _template(client, short_code=short_code)
    assert old['reminder_message'] == message


def test_template_refuses_foreign_missing_and_inactive_pairs(client, db_session, reminder_owner):
    pair, foreign = reminder_owner
    pair.status = 'inactive'
    db_session.commit()
    for params in ({'pair_id': foreign.id}, {'short_code': foreign.short_code}, {'pair_id': pair.id},
                   {'pair_id': 2 ** 64}, {'token': 'only'}, {}, {'pair_id': -1}):
        response = client.get('/caregiver/wechat_template', query_string=params)
        assert response.status_code == 404
        assert 'id="copyMessage"' not in response.get_data(as_text=True)
    assert not PairActionToken.query.count()


def test_template_no_public_origin_shares_only_valid_code(app, client, db_session, reminder_owner, monkeypatch):
    pair, _ = reminder_owner
    monkeypatch.setitem(app.config, 'PUBLIC_BASE_URL', '')
    view, body = _template(client, pair_id=pair.id)
    message = view['reminder_message']
    assert '打开宜老天气通，点“确认和求助”' in message
    assert '复制短码和说明' in body
    assert '/e/' not in message and '点这里' not in message
    pair.short_code_expires_at = utcnow() - timedelta(seconds=1)
    db_session.commit()
    view, body = _template(client, pair_id=pair.id)
    assert not view['reminder_message']
    assert '暂时不能复制' in body and 'id="copyMessage"' not in body
    monkeypatch.setitem(app.config, 'PUBLIC_BASE_URL', 'https://safe.example')
    view, body = _template(client, pair_id=pair.id)
    assert 'https://safe.example/e/' in view['reminder_message']
    assert '短码：' not in view['reminder_message']
    assert '复制链接和短码' not in body


def test_formal_template_does_not_issue_web_tokens(app, client, reminder_owner, monkeypatch):
    pair, _ = reminder_owner
    monkeypatch.setitem(app.config, 'WECHAT_FORMAL_RUNTIME', True)
    monkeypatch.setitem(app.config, 'WEB_PRIVATE_FEATURES_ENABLED', False)
    blocked = client.get('/caregiver/wechat_template', query_string={'pair_id': pair.id})
    assert blocked.status_code == 303 and urlsplit(blocked.location).path == '/action'
    assert not PairActionToken.query.count()
    monkeypatch.setitem(app.config, 'WEB_PRIVATE_FEATURES_ENABLED', True)
    view, body = _template(client, pair_id=pair.id)
    message = view['reminder_message']
    assert '宜老平安' in message and '照护' in message and '确认和求助' in message
    assert '复制小程序操作说明' in body
    assert '/e/' not in message and '短码' not in message and pair.short_code not in message
    assert not PairActionToken.query.count()


def test_expired_code_only_identifies_pair_with_live_token(app, client, db_session, reminder_owner, monkeypatch):
    """签发链接保留表单必需的定位参数，单独输入过期短码仍然不能进入。"""
    pair, _ = reminder_owner
    pair.short_code_expires_at = utcnow() - timedelta(hours=1)
    db_session.commit()
    view, body = _template(client, pair_id=pair.id)
    code = pair.short_code
    entry = view['reminder_entry']
    assert entry['code'] == '' and entry['label'] == '复制链接'
    assert code not in view['reminder_message'].replace(entry['link'], '')
    assert '复制链接和短码' not in body
    route = urlsplit(entry['link'])
    assert parse_qs(route.query) == {'short_code': [code]}
    monkeypatch.setattr('services.public_service.get_bootstrap_payload', lambda: {})
    recipient = app.test_client()
    with recipient.session_transaction() as state:
        state['_csrf_token'] = 'synthetic-csrf'
    form = {'short_code': code, 'csrf_token': 'synthetic-csrf'}
    denied = recipient.post('/elder/enter', data=form)
    assert '过期' in denied.get_data(as_text=True)
    assert PairActionToken.query.one().used_at is None

    page = recipient.get(f'{route.path}?{route.query}')
    assert page.status_code == 200 and f'value="{code}"' in page.get_data(as_text=True)
    accepted = recipient.post('/elder/enter', data=form)
    assert accepted.status_code == 200
    assert f'action="{route.path}/checkin"' in accepted.get_data(as_text=True)
    with recipient.session_transaction() as state:
        assert state['pair_session_id'] == pair.id
        assert state['pair_session_code'] == code
