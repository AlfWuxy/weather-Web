"""从家庭与社区真实路由验证跨夜求助。仅用合成事件和 pytest 隔离库，禁止网络与推送。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import re
from threading import Barrier, local
from types import SimpleNamespace

import pytest

from config import DEFAULT_LOCATION
from core.db_models import (
    ActionEvent, Community, CommunityDaily, DailyStatus, FamilyMember, Notification, Pair, PairActionToken, User,
)
from core.extensions import db
from core.heat_inputs import LOCAL
from core.time_utils import ensure_utc_aware
from core.weather_evidence import point_hash
from services.action_events import help_round_ref, pair_hash, record_event, record_page_help
from services.user import _helpers as helpers, caregiver_service as care, community_service as community
from services.warning_service import FAMILY_NO_REFERENCE


DAY = datetime(2026, 8, 27, 0, 0, tzinfo=LOCAL)
TODAY = DAY.date()
BEFORE = DAY - timedelta(minutes=20)
YESTERDAY = BEFORE.date()
CSRF = 'inbox-test-only'


def _as(client, identity):
    with client.session_transaction() as session:
        session.update(_user_id=identity, _fresh=True, _csrf_token=CSRF)


def _pair(user, i, **overrides):
    fields = dict(caregiver_id=user.id, community_code='都昌', location_query='都昌',
                  short_code=f'8{i:07d}', elder_code=f'inbox-{i}', status='active',
                  created_at=(DAY + timedelta(minutes=1)).astimezone(timezone.utc))
    pair = Pair(**{**fields, **overrides})
    db.session.add(pair)
    db.session.commit()
    return pair


def _ask(pair, at=BEFORE):
    return record_page_help(pair, 'web_shortcode', now=at)


def _status(pair, day=YESTERDAY):
    return DailyStatus.query.filter_by(pair_id=pair.id, status_date=day).one()


def _receive(pair, day, at, *, close=False):
    ref = help_round_ref(pair, day)
    for stage in (('help_acknowledged', 'closed') if close else ('help_acknowledged',)):
        record_event(pair, stage, 'caregiver', 'manual', now=at, help_ref=ref, expected_day=day)


def _submit(client, detail, stage, day):
    page = client.get(detail)
    forms = re.findall(r'<form\b[^>]*>(.*?)</form>', page.text, re.S)
    fields = [dict(re.findall(r'name="([a-z_]+)" value="([^"]*)"', form)) for form in forms]
    values, = [f for f in fields if f.get('event') == stage and f.get('business_day') == day.isoformat()]
    assert values['help_ref']
    assert client.post(detail + '/action-log', data=values).status_code == 302


@pytest.fixture
def scene(app, db_session, monkeypatch):
    state = SimpleNamespace(now=DAY + timedelta(hours=1, minutes=45), weather={})
    app.config.update(DEMO_MODE=False, FEATURE_NOTIFICATIONS=True, QWEATHER_CANONICAL_LOCATION=DEFAULT_LOCATION)

    def fail(*args, **kwargs):
        pytest.fail('合成用例不得访问外部服务')

    monkeypatch.setattr('requests.sessions.Session.request', fail)
    monkeypatch.setattr('services.push.wxpusher.send', fail)
    monkeypatch.setattr('services.location_resolver.resolve_location', fail)
    monkeypatch.setattr('core.time_utils.now_local', lambda: state.now.replace(tzinfo=None))
    for module in ('services.action_events', 'services.user.caregiver_service', 'services.user.community_service',
                   'services.user._helpers', 'core.weather', 'core.heat_inputs', 'services.heat_action_service'):
        monkeypatch.setattr(module + '.utcnow', lambda: state.now.astimezone(timezone.utc))
    for module in (care, community):
        monkeypatch.setattr(module, 'get_weather_with_cache', lambda _: (dict(state.weather), False))
        monkeypatch.setattr(module, 'get_consecutive_hot_days', lambda *a, **kw: 0)
    state.owner = User(username='family-a', password_hash='unused', role='user')
    state.other = User(username='family-b', password_hash='unused', role='caregiver')
    state.operator = User(username='scope-a', password_hash='unused', role='community', authorized_community='都昌')
    state.outside = User(username='scope-b', password_hash='unused', role='community', authorized_community='乙')
    db_session.add_all([state.owner, state.other, state.operator, state.outside, Community(name='都昌'),
                        Community(name='乙')])
    db_session.commit()
    state.pair = _pair(state.owner, 1)
    state.detail = f'/caregiver/pair/{state.pair.id}'
    return state


@pytest.mark.parametrize('role', ['user', 'caregiver', 'admin'])
def test_actual_inbox_links_only_own_active_pairs_and_preserves_default_forms(scene, client, role):
    scene.owner.role = role
    wrong_member = FamilyMember(user_id=scene.other.id, name='合成档案')
    db.session.add(wrong_member)
    db.session.commit()
    foreign = _pair(scene.other, 2)
    bad = _pair(scene.owner, 3, member_id=wrong_member.id)
    inactive = _pair(scene.owner, 4, status='inactive')
    _as(client, scene.owner.get_id())
    with client.session_transaction() as session:
        session['created_pair_id'] = bad.id
    page = client.get(f'/pairs?created={bad.id}')
    assert page.status_code == 200 and 'no-store' in page.headers['Cache-Control']
    assert re.findall(r'href="(/caregiver/pair/\d+)"', page.text) == [scene.detail]
    assert 'action="/pairs"' in page.text
    assert all(f'action="/pairs/{scene.pair.id}/{name}"' in page.text for name in ('backup', 'escalate'))
    assert all(p.short_code not in page.text for p in (foreign, inactive, bad))
    assert {r.pair_id for r in PairActionToken.query.all()} == {scene.pair.id}
    assert client.get(scene.detail).status_code == 200
    for pair in [bad, inactive] + ([foreign] if role != 'admin' else []):
        assert client.get(f'/caregiver/pair/{pair.id}').status_code == 404


def test_list_to_detail_to_original_receipt_with_parallel_today_and_local_clocks(scene, client):
    pair = scene.pair
    _ask(pair)
    _ask(pair, DAY + timedelta(minutes=4))
    record_event(pair, 'self_reported', 'elder', 'web_shortcode', now=DAY + timedelta(minutes=8))
    _as(client, scene.owner.get_id())
    page = client.get('/caregiver', follow_redirects=True)
    assert page.request.path == '/pairs'
    assert '求助待确认收到' in page.text and '2026-08-26、2026-08-27' in page.text
    assert '老人已回应' in page.text and '2026-08-27 00:08' in page.text
    assert '16:08' not in page.text and '查看详情并处理求助' in page.text
    assert help_round_ref(pair, YESTERDAY) not in page.text
    detail, = re.findall(r'href="(/caregiver/pair/\d+)"', page.text)
    _submit(client, detail, 'help_acknowledged', YESTERDAY)
    page = client.get('/pairs')
    assert '求助待确认收到</span> 2026-08-27' in page.text
    assert '家属已收到，待处理</span> 2026-08-26' in page.text
    page = client.get(detail)
    assert '本人自报：</span>2026-08-27 00:08' in page.text
    assert '创建时间：</span>2026-08-27 00:01' in page.text
    assert '最近活跃：</span>2026-08-27 01:45' in page.text
    assert '家属确认收到' in page.text and '<td>2026-08-27 01:45</td>' in page.text
    assert '2026-08-26 17:45' not in page.text
    event = ActionEvent.query.filter_by(stage='help_acknowledged').one()
    assert event.local_date == YESTERDAY and ensure_utc_aware(event.created_at) == scene.now
    assert not _status(pair, TODAY).help_acknowledged_at
    _submit(client, detail, 'closed', YESTERDAY)
    assert '家属已收到，待处理' not in client.get('/pairs').text
    _submit(client, detail, 'help_acknowledged', TODAY)
    _submit(client, detail, 'closed', TODAY)
    page = client.get('/pairs')
    assert all(x not in page.text for x in ('求助待确认收到', '家属已收到，待处理', '今日升级链', '查看详情并处理求助'))
    assert '照护详情' in page.text and _status(pair, TODAY).help_flag
    _ask(pair, scene.now)
    assert '求助待确认收到</span> 2026-08-27' in client.get('/pairs').text


@pytest.mark.parametrize('path', ['/pairs', '/community', '/community/都昌'])
def test_overnight_timeout_routes_use_request_day_once_without_creating_today(scene, client, path):
    pair = scene.pair
    _ask(pair)
    # 日报可以很早创建，超时必须看实际发起求助的时间。
    _status(pair).created_at = (BEFORE - timedelta(hours=9)).astimezone(timezone.utc)
    db.session.commit()
    _as(client, (scene.owner if path == '/pairs' else scene.operator).get_id())
    scene.now = BEFORE + timedelta(hours=2)
    page = client.get(path)
    assert page.status_code == 200 and _status(pair).relay_stage == 'caregiver'
    assert not Notification.query.count()
    if path == '/pairs':
        assert '求助待确认收到</span> 2026-08-26' in page.text
        assert f'data-deadline-ms="{int((DAY + timedelta(hours=20)).timestamp() * 1000)}"' in page.text
    scene.now += timedelta(seconds=1)
    assert client.get(path).status_code == 200
    assert _status(pair).relay_stage == 'backup'
    assert client.get(path).status_code == 200
    assert DailyStatus.query.one().status_date == YESTERDAY
    summary = CommunityDaily.query.one()
    assert summary.date == YESTERDAY and summary.open_help_count == 1 and summary.escalation_rate == 1
    note = Notification.query.one()
    assert note.user_id == scene.operator.id and note.category == 'community_escalation'
    meta = json.loads(note.meta)
    assert meta['status_date'] == YESTERDAY.isoformat() and meta['pair_hash'] == pair_hash(pair.id)
    assert pair.short_code not in note.message + note.meta and help_round_ref(pair, YESTERDAY) not in note.meta


def test_only_verified_unclosed_in_scope_old_requests_can_escalate(scene, client):
    _as(client, scene.owner.get_id())
    _ask(scene.pair)
    _receive(scene.pair, YESTERDAY, BEFORE + timedelta(minutes=3), close=True)
    legacy = _pair(scene.owner, 2)
    db.session.add(DailyStatus(pair_id=legacy.id, community_code='都昌', status_date=YESTERDAY, help_flag=True,
                               relay_stage='caregiver', created_at=BEFORE.astimezone(timezone.utc)))
    reassigned = _pair(scene.owner, 3)
    _ask(reassigned)
    reassigned.community_code = '乙'
    tested = _pair(scene.owner, 4, is_test=True)
    _ask(tested)
    marked = _pair(scene.owner, 5, elder_code='qa_inbox')
    _ask(marked)
    moved = _pair(scene.owner, 6)
    _ask(moved)
    member = FamilyMember(user_id=scene.other.id, name='合成档案')
    db.session.add(member)
    db.session.flush()
    moved.member_id = member.id
    ordinary = _pair(scene.owner, 7)
    db.session.add(DailyStatus(pair_id=ordinary.id, community_code='都昌', status_date=YESTERDAY, help_flag=False,
                               relay_stage='caregiver', created_at=BEFORE.astimezone(timezone.utc)))
    db.session.commit()
    inbox = client.get('/pairs')
    assert '求助记录待核实' in inbox.text and '求助待确认收到' in inbox.text
    assert '社区归属待核对' in client.get(f'/caregiver/pair/{reassigned.id}').text
    identity = scene.operator.get_id()
    # 另开应用上下文，避免测试夹具持有上一个请求的登录用户。
    with client.application.app_context():
        _as(client, identity)
        assert client.get('/community').status_code == 200
        assert client.get('/community/都昌').status_code == 200
    assert all(r.relay_stage == 'caregiver' for r in DailyStatus.query.all())
    assert Notification.query.count() == 0 and CommunityDaily.query.count() == 0


def test_family_refresh_does_not_notify_other_households_on_original_day(scene, client):
    _ask(scene.pair)
    other = _pair(scene.other, 2)
    _ask(other)
    _status(other).relay_stage = 'backup'
    db.session.commit()
    _as(client, scene.owner.get_id())
    assert client.get('/pairs').status_code == 200
    assert json.loads(Notification.query.one().meta)['pair_hash'] == pair_hash(scene.pair.id)


def test_concurrent_community_and_family_refresh_cannot_duplicate_notice(scene, app, monkeypatch):
    _ask(scene.pair)
    ids = [scene.owner.get_id(), scene.operator.get_id(), scene.operator.get_id()]
    gate = Barrier(len(ids))
    state = local()
    original = helpers._locked_relay_statuses

    def pause(keys, **kwargs):
        if not getattr(state, 'arrived', False):
            state.arrived = True
            gate.wait(timeout=10)
        return original(keys, **kwargs)

    def visit(args):
        identity, path = args
        with app.test_client() as client:
            _as(client, identity)
            return client.get(path).status_code

    monkeypatch.setattr(helpers, '_locked_relay_statuses', pause)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(visit, zip(ids, ['/pairs', '/community', '/community/都昌'])))
    assert results == [200, 200, 200]
    db.session.expire_all()
    assert DailyStatus.query.one().relay_stage == 'backup'
    assert CommunityDaily.query.one().date == YESTERDAY
    assert Notification.query.one().user_id == scene.operator.id


def test_two_families_refresh_one_community_report_without_lost_update(scene, app, monkeypatch):
    _ask(scene.pair)
    other = _pair(scene.other, 2)
    _ask(other)
    identities = [scene.owner.get_id(), scene.other.get_id()]
    expected = {pair_hash(scene.pair.id), pair_hash(other.id)}
    gate = Barrier(2)
    refresh = helpers._refresh_community_daily

    def simultaneous(*args, **kwargs):
        gate.wait(timeout=10)
        return refresh(*args, **kwargs)

    def visit(identity):
        with app.test_client() as client:
            _as(client, identity)
            return client.get('/pairs').status_code

    monkeypatch.setattr(helpers, '_refresh_community_daily', simultaneous)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(visit, identities)) == [200, 200]
    summary = CommunityDaily.query.one()
    assert (summary.date, summary.open_help_count, summary.escalation_rate) == (YESTERDAY, 2, 1)
    notes = Notification.query.all()
    assert len(notes) == 2 and {json.loads(note.meta)['pair_hash'] for note in notes} == expected


@pytest.mark.parametrize('change', ['closed', 'moved', 'inactive'])
def test_community_does_not_render_stale_pending_help_after_wait(scene, app, client, monkeypatch, change):
    _ask(scene.pair)
    ident = scene.pair.id
    original = helpers._locked_relay_statuses

    def intervene(keys, **kwargs):
        with app.app_context():
            pair = db.session.get(Pair, ident)
            if change == 'closed':
                _receive(pair, YESTERDAY, scene.now, close=True)
            elif change == 'moved':
                pair.community_code = '乙'
            else:
                pair.status = 'inactive'
            db.session.commit()
        return original(keys, **kwargs)

    monkeypatch.setattr(helpers, '_locked_relay_statuses', intervene)
    _as(client, scene.operator.get_id())
    page = client.get('/community/都昌')
    assert page.status_code == 200
    assert pair_hash(ident) not in page.text and '跨夜未闭环求助' not in page.text
    assert not Notification.query.count()


@pytest.mark.parametrize('change', ['recipient', 'closed', 'disabled'])
def test_notice_rechecks_recipient_round_and_flag(scene, app, client, monkeypatch, change):
    _ask(scene.pair)
    ident, recipient = scene.pair.id, scene.operator.id
    original = helpers._locked_relay_statuses

    def intervene(keys, **kwargs):
        if not kwargs.get('caregiver_id'):
            with app.app_context():
                if change == 'recipient':
                    db.session.get(User, recipient).authorized_community = '乙'
                elif change == 'closed':
                    _receive(db.session.get(Pair, ident), YESTERDAY, scene.now, close=True)
                db.session.commit()
        return original(keys, **kwargs)

    if change == 'disabled':
        monkeypatch.setitem(app.config, 'FEATURE_NOTIFICATIONS', False)
    monkeypatch.setattr(helpers, '_locked_relay_statuses', intervene)
    _as(client, scene.owner.get_id())
    assert client.get('/pairs').status_code == 200
    assert DailyStatus.query.one().relay_stage == 'backup'
    assert not Notification.query.count()


@pytest.mark.parametrize('change', ['closed', 'moved', 'inactive', 'rebound', 'reopened'])
def test_recheck_authority_and_closure_after_waiting_on_lock(scene, client, app, monkeypatch, change):
    _ask(scene.pair)
    ident, other = scene.pair.id, scene.other.id
    original = helpers._locked_relay_statuses

    def intervene(keys, **kwargs):
        with app.app_context():
            pair = db.session.get(Pair, ident)
            if change == 'closed':
                _receive(pair, YESTERDAY, scene.now, close=True)
            elif change == 'moved':
                pair.community_code = '乙'
            elif change == 'inactive':
                pair.status = 'inactive'
            elif change == 'reopened':
                # 首轮已超过两小时，但这次发起在 23:59，应从新一轮重新计时。
                _receive(pair, YESTERDAY, BEFORE + timedelta(minutes=3), close=True)
                _ask(pair, DAY - timedelta(minutes=1))
            else:
                pair.caregiver_id = other
            db.session.commit()
        return original(keys, **kwargs)

    monkeypatch.setattr(helpers, '_locked_relay_statuses', intervene)
    _as(client, scene.owner.get_id())
    page = client.get('/pairs')
    assert page.status_code == 200
    db.session.expire_all()
    assert DailyStatus.query.one().relay_stage == 'caregiver'
    assert not Notification.query.count()
    if change in ('inactive', 'rebound'):
        assert scene.detail not in page.text and not PairActionToken.query.count()
    elif change == 'closed':
        assert '求助待确认收到' not in page.text
    elif change == 'reopened':
        assert '求助待确认收到</span> 2026-08-26' in page.text


@pytest.mark.parametrize('temperature, low, high, expected', [
    (30, 29, 32, '热风险：极高'), (-7, -8, 2, '低温风险：'),
])
def test_actual_weather_card_follows_scored_driver_and_daily_low(scene, client, temperature, low, high, expected):
    scene.weather.update(
        data_source='QWeather', weather_point_hash=point_hash(DEFAULT_LOCATION), is_mock=False,
        observed_at=scene.now.isoformat(), temperature=temperature, temperature_unit='°C',
        wind_speed=2, wind_speed_unit='m/s', humidity=45, pressure=1000, weather_condition='晴',
        temperature_range_source='daily', temperature_estimated=False,
        temperature_range_updated_at=scene.now.isoformat(), temperature_range_date=TODAY.isoformat(),
        temperature_min=low, temperature_max=high,
    )
    _as(client, scene.owner.get_id())
    page = client.get('/pairs')
    assert page.status_code == 200
    assert expected in page.text and '今天预报最高' in page.text
    assert '夜间最低温' not in page.text and '温度未触发行动阈值' not in page.text
    if low == 29:
        assert '今日预报最低温偏高' in page.text
    else:
        assert '热风险：' not in page.text


def test_history_is_dated_and_stops_when_county_scope_changes(scene, client):
    _ask(scene.pair)
    _status(scene.pair).risk_level = '极高'
    _ask(scene.pair, DAY + timedelta(minutes=5))
    _status(scene.pair, TODAY).risk_level = '高风险'
    db.session.commit()
    _as(client, scene.owner.get_id())
    html = client.get(scene.detail).text
    assert '历史分级仅为当日记录' in html and '<td>极高</td>' in html and '<td>高风险</td>' in html
    assert '风险等级：</span>高风险' not in html
    for location in ('都昌县', FAMILY_NO_REFERENCE):
        scene.pair.community_code = scene.pair.location_query = location
        db.session.commit()
        html = client.get(scene.detail).text
        assert '极高' not in html and '高风险' not in html
        series = json.loads(re.search(r'const series = (.*?);', html)[1])
        assert len(series) == 7 and all(row['risk_value'] is None and row['risk_label'] is None for row in series)
        assert '以前未结的求助' in html and '今日求助' in html
