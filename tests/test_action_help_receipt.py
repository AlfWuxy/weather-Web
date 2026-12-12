"""求助只承诺已经提交的记录，不能等待天气、替代安全确认或暗示已经通知。"""

from datetime import timedelta
import json

import pytest
import requests

from core.db_models import (
    AlertDelivery, CommunityDaily, DailyStatus, Notification, Pair, PairActionToken, PairLink,
    UsageEvent, User,
)
from core.security import hash_pair_token, hash_short_code
from core.time_utils import ensure_utc_aware, today_local, utcnow
from services import public_service as public


CODE = '70504122'
TOKEN = 'sample-help-only'
FORM = dict(short_code=CODE, csrf_token='sample-csrf')
ACTION_CONTEXT = public._build_action_context
RECENT_SERIES = public._build_recent_series


@pytest.fixture
def family(app, client, db_session, monkeypatch):
    app.config['FEATURE_NOTIFICATIONS'] = True
    user = User(username='receipt_fixture', role='caregiver')
    user.set_password('sample-only')
    db_session.add(user)
    db_session.flush()
    pair = Pair(
        caregiver_id=user.id, community_code='测试街道', elder_code='sample-elder',
        short_code=CODE, short_code_hash=hash_short_code(CODE), status='active',
        short_code_expires_at=utcnow() + timedelta(days=1),
    )
    db_session.add(pair)
    db_session.flush()
    db_session.add(PairActionToken(
        pair_id=pair.id, token_hash=hash_pair_token(TOKEN), expires_at=utcnow() + timedelta(hours=1),
    ))
    db_session.commit()
    with client.session_transaction() as session:
        session['_csrf_token'] = FORM['csrf_token']

    def forbid(*args, **kwargs):
        pytest.fail('求助不应使用网络或既有天气、评分和个人记录。')

    monkeypatch.setattr(requests.Session, 'request', forbid)
    monkeypatch.setattr(public, '_build_action_context', forbid)
    monkeypatch.setattr(public, 'get_weather_with_cache', forbid)
    monkeypatch.setattr(public, '_build_recent_series', forbid)
    yield pair
    assert Notification.query.count() == AlertDelivery.query.count() == 0


def receipt(response, expected):
    assert response.status_code == expected
    assert response.cache_control.private and response.cache_control.no_store
    assert response.headers['Referrer-Policy'] == 'no-referrer'
    page = response.get_data(as_text=True)
    assert ('已记录求助' in page) == (expected == 200)
    assert '请立即联系家人' in page and 'href="tel:120"' in page
    assert '网页没有代你打电话' in page
    for fragment in [CODE, TOKEN, '测试街道', '将收到提醒', '我很安全', '高风险', '<script', '<form']:
        assert fragment not in page
    return page


@pytest.mark.parametrize('path', ['/action/help', f'/e/{TOKEN}/help', '/action', '/elder/enter'])
def test_help_without_waiting_for_weather(family, client, path):
    data = FORM if path.endswith('/help') else dict(FORM, intent='help')
    page = receipt(client.post(path, data=data), 200)
    assert '还不能确认家人已经看到' in page
    row = DailyStatus.query.one()
    assert row.pair_id == family.id and row.status_date == today_local()
    assert row.help_flag and row.relay_stage == 'caregiver' and row.confirmed_at is None
    assert row.risk_level is None and row.actions_done_count == 0
    assert CommunityDaily.query.one().confirm_rate == 0
    event = UsageEvent.query.filter_by(event_type='help_flagged').one()
    assert event.pair_id == family.id and json.loads(event.meta_json) == {'relay_stage': 'caregiver'}


def test_daily_page_handles_timeout_and_preserves_help(family, client, db_session, monkeypatch):
    family.location_query = '仅供本人查看的合成地址'
    db_session.commit()
    receipt(client.post('/action/help', data=FORM), 200)
    points = []

    def timeout(point):
        points.append(point)
        raise TimeoutError('模拟天气超时')

    monkeypatch.setattr(public, '_build_action_context', ACTION_CONTEXT)
    monkeypatch.setattr(public, '_build_recent_series', RECENT_SERIES)
    monkeypatch.setattr(public, 'get_weather_with_cache', timeout)
    response = client.post('/action', data=FORM)
    assert response.status_code == 200 and points == ['都昌县']
    page = response.get_data(as_text=True)
    assert '天气更新中' in page and '今天已登记过求助' in page
    assert '我需要帮助' in page and '仅供本人查看的合成地址' not in page
    assert RECENT_SERIES(family.id)[-1]['risk_value'] is None
    assert DailyStatus.query.one().confirmed_at is None


def test_repeat_preserves_existing_confirmation_and_relay(family, client, db_session):
    confirmed = utcnow() - timedelta(minutes=1)
    db_session.add(DailyStatus(
        pair_id=family.id, status_date=today_local(), community_code=family.community_code,
        confirmed_at=confirmed, actions_done_count=2, risk_level='高风险', relay_stage='backup',
    ))
    db_session.commit()
    for _ in range(2):
        receipt(client.post('/action/help', data=FORM), 200)
    row = DailyStatus.query.one()
    assert row.help_flag and row.relay_stage == 'backup'
    assert ensure_utc_aware(row.confirmed_at) == confirmed
    assert row.risk_level == '高风险' and row.actions_done_count == 2


def test_existing_confirmation_wins_insert_race(family, client, db_session, monkeypatch):
    # 在查不到日记录之后、插入之前，模拟另一入口已经写入同日确认。
    original = db_session.begin_nested

    def first_writer():
        db_session.add(DailyStatus(
            pair_id=family.id, status_date=today_local(), community_code=family.community_code,
            confirmed_at=utcnow(), relay_stage='community', actions_done_count=1,
        ))
        db_session.flush()
        return original()

    monkeypatch.setattr(db_session, 'begin_nested', first_writer)
    receipt(client.post('/action/help', data=FORM), 200)
    row = DailyStatus.query.one()
    assert row.help_flag and row.relay_stage == 'community'
    assert row.confirmed_at is not None and row.actions_done_count == 1


def test_first_use_of_private_link_validates_before_help(family, client, db_session):
    code = '40991542'
    link = PairLink(
        caregiver_id=family.caregiver_id, community_code='测试街道', short_code=code,
        short_code_hash=hash_short_code(code), token_hash=hash_pair_token('sample-invitation'),
        status='active', expires_at=utcnow() + timedelta(hours=1),
    )
    db_session.add(link)
    db_session.commit()
    entry = client.get('/e/sample-invitation')
    assert 'name="intent" value="help"' in entry.get_data(as_text=True)
    data = dict(FORM, short_code=code, intent='help')
    receipt(client.post('/elder/enter', data=data), 200)
    db_session.refresh(link)
    assert link.status == 'redeemed' and link.pair_id and link.pair_id != family.id
    assert DailyStatus.query.one().pair_id == link.pair_id


def test_early_help_cannot_bypass_code_lockout(family, client, monkeypatch):
    monkeypatch.setattr(public, '_short_code_is_locked', lambda: True)
    response = client.post('/action', data=dict(FORM, intent='help'))
    page = response.get_data(as_text=True)
    assert '尝试次数过多' in page and 'href="tel:120"' in page
    assert '已记录求助' not in page
    assert DailyStatus.query.count() == UsageEvent.query.count() == 0


def test_renewed_token_allows_help_after_short_code_expiry(family, client, db_session):
    family.short_code_expires_at = utcnow() - timedelta(minutes=1)
    db_session.commit()
    receipt(client.post(f'/e/{TOKEN}/help', data=FORM), 200)
    assert PairActionToken.query.one().used_at is not None
    assert DailyStatus.query.one().help_flag


@pytest.mark.parametrize('case', ['expired', 'wrong', 'inactive', 'revoked', 'conflict', 'session'])
def test_invalid_help_not_recorded(case, family, client, db_session):
    path, data = '/action/help', dict(FORM)
    if case == 'expired':
        family.short_code_expires_at = utcnow() - timedelta(minutes=1)
    elif case == 'wrong':
        path = '/e/other/help'
    elif case == 'inactive':
        family.status = 'inactive'
    elif case == 'revoked':
        PairActionToken.query.one().revoked_at = utcnow()
        path = f'/e/{TOKEN}/help'
    elif case == 'conflict':
        path, data['token'] = '/e/other/help', TOKEN
    elif case == 'session':
        with client.session_transaction() as session:
            session['pair_session_id'] = family.id
            session['pair_session_code'] = '00000000'
    db_session.commit()
    receipt(client.post(path, data=data), 403)
    assert DailyStatus.query.count() == UsageEvent.query.count() == 0


def test_help_write_failure_does_not_claim_confirmation(family, client, db_session, monkeypatch):
    def timeout():
        db_session.flush()
        raise TimeoutError('模拟提交超时')
    monkeypatch.setattr(db_session, 'commit', timeout)
    assert '暂时无法确认' in receipt(client.post(f'/e/{TOKEN}/help', data=FORM), 503)
    assert DailyStatus.query.count() == UsageEvent.query.count() == CommunityDaily.query.count() == 0
    assert PairActionToken.query.one().used_at is None


@pytest.mark.parametrize('hook', ['_refresh_community_daily', 'log_usage_event'])
def test_help_kept_if_statistics_fail(hook, family, client, db_session, monkeypatch):
    def timeout(*args, **kwargs):
        db_session.rollback()
        assert DailyStatus.query.one().help_flag
        raise TimeoutError('辅助统计超时')
    monkeypatch.setattr(public, hook, timeout)
    receipt(client.post('/action/help', data=FORM), 200)
    assert DailyStatus.query.one().help_flag
    assert CommunityDaily.query.count() == int(hook != '_refresh_community_daily')
    assert UsageEvent.query.count() == int(hook != 'log_usage_event')
