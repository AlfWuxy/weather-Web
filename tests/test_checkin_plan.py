"""在合成天气和绑定上跑公开页、短码页及实际的行动事件提交，不发送任何通知。"""
from datetime import datetime, timedelta, timezone
import json
import re
from types import SimpleNamespace

import pytest

from core.db_models import ActionEvent, DailyStatus, Pair, User
from core.heat_inputs import LOCAL
from core.security import hash_short_code
from core.weather_evidence import point_hash
from services import action_events as events, public_service as public
from services.warning_service import FAMILY_NO_REFERENCE

POINT = '116.20,29.27'
START = datetime(2026, 7, 18, 6, 30, tzinfo=LOCAL).astimezone(timezone.utc)
DAY = START.astimezone(LOCAL).date()


def _day(now, low, high, temp, *, rh=45, wind=0, provider='QWeather', **other):
    return {
        'location': '都昌县', 'weather_point_hash': point_hash(POINT),
        'data_source': provider, 'is_mock': False, 'observed_at': now.isoformat(),
        'temperature_min': low, 'temperature_max': high, 'temperature': temp, 'temperature_unit': '°C',
        'humidity': rh, 'wind_speed': wind, 'wind_speed_unit': 'km/h', 'temperature_range_source': 'daily',
        'temperature_range_date': now.astimezone(LOCAL).date().isoformat(),
        'temperature_estimated': False, 'temperature_range_updated_at': now.isoformat(),
        'temperature_range_time_kind': 'retrieved' if provider == 'Open-Meteo' else 'provider',
        **other,
    }


@pytest.fixture
def clock(app, db_session, client, monkeypatch):
    app.config.update(QWEATHER_CANONICAL_LOCATION=POINT, DEMO_MODE=False, APP_TIMEZONE='Asia/Shanghai')
    monkeypatch.setattr('requests.sessions.Session.request', lambda *a, **k: pytest.fail('不得联网'))
    ctx = SimpleNamespace(now=START, raw=_day(START, 21, 26, 25), calls=[])
    user = User(username='clock-fixture', role='caregiver', password_hash='unused')
    db_session.add(user)
    db_session.flush()
    code = '50278103'
    ctx.pair = Pair(caregiver_id=user.id, elder_code='time-fixture', short_code=code, status='active',
                    community_code='都昌', location_query='家庭测试备注', short_code_hash=hash_short_code(code),
                    short_code_expires_at=START + timedelta(days=3), is_test=False)
    db_session.add(ctx.pair)
    db_session.commit()
    ctx.post_data = {'short_code': code, 'csrf_token': 'clock-fixture'}
    with client.session_transaction() as session:
        session['_csrf_token'] = 'clock-fixture'

    def fetch(place):
        ctx.calls.append(place)
        assert place == '都昌县'
        return ctx.raw, True

    def submit(**values):
        return client.post('/action/confirm', json={**ctx.post_data, **values},
                           headers={'X-CSRF-Token': 'clock-fixture'}, follow_redirects=False)

    def load():
        page = client.post('/action', data=ctx.post_data)
        assert page.status_code == 200
        refs = re.findall(r'name="plan_ref" value="([^"]+)"', page.text)
        assert len(refs) == 2 and refs[0] == refs[1]
        assert 'data-plan-ref="' + refs[0] + '"' in page.text
        return page.text, refs[0]

    ctx.load, ctx.submit = load, submit
    for module in ('services.public_service', 'services.heat_action_service', 'core.heat_inputs',
                   'core.weather', 'services.action_events'):
        monkeypatch.setattr(module + '.utcnow', lambda: ctx.now)
    for module in ('services.public_service', 'services.action_events', 'services.elder_actions'):
        monkeypatch.setattr(module + '.today_local', lambda: ctx.now.astimezone(LOCAL).date())
    monkeypatch.setattr(public, 'get_weather_with_cache', fetch)
    monkeypatch.setattr(public, 'get_consecutive_hot_days', lambda *a, **k: None)
    monkeypatch.setattr(public, '_notify_help_requested', lambda pair: None)
    monkeypatch.setattr('services.family_revision.cached_week', lambda *a: None)
    return ctx


def _reports():
    return sorted(e.action_id or '' for e in ActionEvent.query.filter_by(stage='self_reported'))


@pytest.mark.parametrize('form', [True, False])
def test_same_day_warmer_checklist_records_each_visible_item_once(client, clock, form):
    original, _ = clock.load()
    assert 'id="done-water"' in original
    assert '以下天气来自都昌县参考点' in original and '天气请在都昌时间' in original
    clock.now += timedelta(minutes=1)
    clock.raw = _day(clock.now, 29, 32, 30)
    updated, ref = clock.load()
    assert 'id="done-stay_cool"' in updated and 'id="done-water"' not in updated
    payload = dict(plan_ref=ref, actions_done=['stay_cool', 'contact_now', 'stay_cool'])
    # 即使查询时天气又有变化，仍可明确记录刚刚按有效清单勾选的两项。
    clock.raw = _day(clock.now, 21, 26, 25)
    response = (client.post('/action/confirm', data={**clock.post_data, **payload}) if form
                else clock.submit(**payload))
    assert response.status_code == 200
    if not form:
        assert response.json['actions_done_count'] == 2 and response.json['state']['self_reported']
    assert _reports() == ['contact_now', 'stay_cool']
    status = DailyStatus.query.one()
    assert status.risk_level == '低风险' and status.actions_done_count == 2 and status.confirmed_at
    assert clock.submit(**payload).status_code == 200
    assert _reports() == ['contact_now', 'stay_cool']


@pytest.mark.parametrize('which', [
    'wrong_code', 'mixed', 'empty', 'absent', 'drop_ref', 'bad_ref', 'other_day', 'expired',
    'rolled_back', 'point', 'binding', 'withdraw', 'malformed', 'unstructured', 'duplicate_fields',
])
def test_invalid_or_abandoned_checklist_never_becomes_an_empty_confirmation(clock, db_session, which):
    page, ref = clock.load()
    payload = dict(plan_ref=ref, actions_done=['water'])
    if which == 'wrong_code':
        payload['actions_done'] = ['stay_cool']
    elif which == 'mixed':
        payload['actions_done'] = ['water', '不接收的内容']
    elif which == 'empty':
        payload['actions_done'] = []
    elif which == 'absent':
        del payload['actions_done']
    elif which == 'drop_ref':
        del payload['plan_ref']
    elif which == 'bad_ref':
        payload['plan_ref'] = ref + 'x'
    elif which == 'other_day':
        clock.now += timedelta(days=1)
    elif which == 'expired':
        clock.now += timedelta(hours=2)
    elif which == 'rolled_back':
        clock.now -= timedelta(seconds=1)
    elif which == 'point':
        from flask import current_app
        current_app.config['QWEATHER_CANONICAL_LOCATION'] = '116.30,29.31'
    elif which in ('binding', 'withdraw'):
        clock.pair.community_code = FAMILY_NO_REFERENCE if which == 'withdraw' else '徐家湾'
        db_session.commit()
    elif which == 'malformed':
        payload['actions_done'] = None
    elif which == 'unstructured':
        payload['actions_done'] = [True]
    else:
        payload['action_id'] = 'water'
    response = clock.submit(**payload)
    assert response.status_code == 409 and response.json['error'] == 'plan_changed'
    assert DailyStatus.query.one().confirmed_at is None and not _reports()


def test_unavailable_can_accept_explicit_self_report_without_inventing_action_or_grade(clock):
    clock.raw = {}
    page, ref = clock.load()
    assert '没有清单项' in page and '风险等级暂不显示' in page
    assert clock.submit(plan_ref=ref).status_code == 409
    result = clock.submit(plan_ref=ref, actions_done=[])
    assert result.status_code == 200 and result.json['actions_done_count'] == 0
    assert _reports() == [''] and DailyStatus.query.one().risk_level is None


def test_expired_selection_never_impedes_a_separate_request_for_help(clock, client):
    _, ref = clock.load()
    clock.now += timedelta(hours=2)
    stale = client.post('/action/select', json={**clock.post_data, 'plan_ref': ref, 'action_id': 'water'},
                        headers={'X-CSRF-Token': 'clock-fixture'})
    assert stale.status_code == 409 and not ActionEvent.query.filter_by(stage='action_selected').count()
    help_result = client.post('/action/help', json=clock.post_data, headers={'X-CSRF-Token': 'clock-fixture'})
    assert help_result.status_code == 200 and help_result.json['state']['help_requested']
    assert not _reports()


def test_second_failure_rolls_back_all_checkins_and_first_confirmation(clock, monkeypatch):
    _, ref = clock.load()
    original = events.record_event

    def fail_on_second(pair, stage, role, channel, **kw):
        if kw.get('action_id') == 'shade':
            raise events.InvalidTransition(None, stage)
        return original(pair, stage, role, channel, **kw)

    monkeypatch.setattr(events, 'record_event', fail_on_second)
    result = clock.submit(plan_ref=ref, actions_done=['water', 'shade'])
    assert result.status_code == 400 and not _reports()
    assert not DailyStatus.query.one().confirmed_at


@pytest.mark.parametrize('bad', [[], [None], True, ['not_allowed'], {}, None])
def test_legacy_checklist_does_not_turn_garbage_into_confirmation(clock, client, bad):
    # 仅模拟收到过旧表单的会话。
    with client.session_transaction() as session:
        session['pair_session_id'] = clock.pair.id
        session['pair_session_code'] = clock.pair.short_code
    result = clock.submit(actions_done=bad)
    assert result.status_code == 409 and not _reports()
    assert DailyStatus.query.filter(DailyStatus.confirmed_at.isnot(None)).count() == 0


@pytest.mark.parametrize('location', ['都昌', '都昌县', '徐家湾', '周溪镇', None])
def test_public_page_uses_one_checked_county_point_and_clock(client, clock, location):
    clock.raw = _day(clock.now, 22, 31, 31, rh=74, wind=8)
    result = client.get('/risk', query_string={'location': location} if location else None)
    assert result.status_code == 200 and result.cache_control.no_store
    assert clock.calls == ['都昌县'] and '今日天气行动参考 · 低风险' in result.text
    assert '原分略低于 35' in result.text and '预览 低风险' in result.text
    assert 'data-family-clock' in result.text and 'js/forecast_expiry.js' in result.text
    assert 'js/heat_preview.js' in result.text
    assert 'data-deadline-ms="' + str(int((clock.now + timedelta(hours=2)).timestamp()*1000)) in result.text
    levels = json.loads(re.search(r"data-heat-preview='([^']+)'", result.text).group(1))
    assert levels == {'0': 'low', '0.1': 'low', '-0.1': 'medium'}


@pytest.mark.parametrize('place', ['九江', '其他村庄', '未知地点不回显', '119.50,31.30', '101010100'])
def test_public_outside_or_ambiguous_location_not_forwarded_or_replaced_with_county(place, clock, client):
    result = client.get('/risk', query_string={'location': place})
    assert not clock.calls and '地点无法核实' in result.text and '今日天气行动参考 ·' not in result.text
    assert '未知地点不回显' not in result.text


@pytest.mark.parametrize('bad', [{'is_stale': True}, {'weather_point_hash': point_hash('other')},
                                 {'data_tier': 'demo'}, {'is_mock': True}, {'available': False}])
def test_wrong_weather_cannot_produce_a_public_grade_or_signal(bad, clock, client):
    clock.raw = _day(clock.now, 29, 39, 36, **bad)
    text = client.get('/risk?location=都昌').text
    assert '风险等级暂不显示' in text and '达到站内高温参考线' not in text
    assert 'data-family-clock' not in text


def test_grid_model_not_marked_as_observed_heat_cold_or_wind(clock, client):
    for lo, hi, temp in ((29, 38, 36), (-8, 1, -4)):
        clock.raw = _day(clock.now, lo, hi, temp, wind=48, provider='Open-Meteo',
                         grid_longitude=116.20, grid_latitude=29.27)
        for text in (client.get('/risk').text, clock.load()[0]):
            assert '格点模型热指数' in text and '格点模型风速' in text
            for wrong in ('实况热指数', '实况 07月18日', '实况气温', '实况体感温度', '实况风寒体感', '实况风速'):
                assert wrong not in text


@pytest.mark.parametrize('step', [-1, 7200, 86500])
def test_public_page_rechecks_after_slow_history_read(client, clock, monkeypatch, step):
    def delayed(*a, **kw):
        clock.now += timedelta(seconds=step)
        return 1

    monkeypatch.setattr(public, 'get_consecutive_hot_days', delayed)
    result = client.get('/risk')
    assert '风险等级暂不显示' in result.text and 'data-family-clock' not in result.text
    assert '输入行动短码' in result.text


def _series(text):
    return json.loads(re.search(r"const recentSeries = (.*?);", text).group(1))


@pytest.mark.parametrize('disposition', ['opt_out', 'moved', 'elsewhere'])
def test_week_chart_keeps_self_report_and_hides_previous_weather_after_move(clock, db_session, disposition):
    text, ref = clock.load()
    assert _series(text)[-1]['risk_value'] == 1
    assert clock.submit(plan_ref=ref, actions_done=['water']).status_code == 200
    selected = {'opt_out': FAMILY_NO_REFERENCE, 'moved': '都昌县', 'elsewhere': '外地'}[disposition]
    clock.pair.community_code = clock.pair.location_query = selected
    db_session.commit()
    text, _ = clock.load()
    assert '本人自报' in text and '当天记录分级' in text
    assert _series(text)[-1] == dict(date='07-18', risk_value=None, risk_label=None, confirmed=1)
    assert DailyStatus.query.one().community_code == '都昌'
    assert clock.submit(plan_ref=ref, actions_done=['shade']).status_code == 409
    assert _reports() == ['water']


@pytest.mark.parametrize('moment', ['forecast', 'history', 'seen'])
def test_reference_withdrawn_while_opening_checklist(clock, db_session, monkeypatch, moment):
    clock.raw = _day(clock.now, 29, 32, 30)
    name = dict(forecast='get_weather_with_cache', history='get_consecutive_hot_days', seen='record_seen')[moment]
    original = getattr(public, name)

    def withdraw(*args, **kwargs):
        value = original(*args, **kwargs)
        clock.pair.location_query = FAMILY_NO_REFERENCE
        db_session.commit()
        return value

    monkeypatch.setattr(public, name, withdraw)
    text, ref = clock.load()
    assert 'id="done-stay_cool"' not in text and '风险等级暂不显示' in text
    assert not any(r['risk_label'] for r in _series(text))
    if moment != 'seen':
        assert DailyStatus.query.one().risk_level is None
    assert clock.submit(plan_ref=ref, actions_done=['stay_cool']).status_code == 409
    assert not _reports() and '做不到，需要帮助' in text


@pytest.mark.parametrize('change', ['expire', 'rotate'])
@pytest.mark.parametrize('route', ['select', 'confirm'])
def test_pair_rechecked_after_waiting_for_writer_lock(clock, client, db_session, monkeypatch, change, route):
    _, ref = clock.load()
    lock = public.lock_checkin_pair

    def delayed(pair):
        if change == 'expire':
            pair.short_code_expires_at = clock.now
        else:
            pair.short_code = '24680246'
            pair.short_code_hash = hash_short_code(pair.short_code)
        db_session.commit()
        lock(pair)

    monkeypatch.setattr(public, 'lock_checkin_pair', delayed)
    data = dict(plan_ref=ref, action_id='water', **clock.post_data)
    reply = client.post('/action/' + route, json=data, headers={'X-CSRF-Token': 'clock-fixture'})
    assert reply.status_code == 409
    assert not _reports() and not ActionEvent.query.filter_by(stage='action_selected').count()


def test_help_page_does_not_enable_missing_checklist_receipt(clock, client):
    _, ref = clock.load()
    reply = client.post('/action/help', data=clock.post_data)
    assert reply.status_code == 200 and '已记录求助' in reply.text
    assert clock.submit(actions_done=['water']).status_code == 409
    assert not _reports()
    assert clock.submit(plan_ref=ref, actions_done=['water']).status_code == 200
    assert _reports() == ['water']


@pytest.mark.parametrize('case', ['withdraw', 'no_weather', 'help_only'])
def test_no_weather_card_has_no_weather_deadline_but_self_report_keeps_business_day(clock, db_session, client, case):
    if case == 'withdraw':
        clock.pair.location_query = FAMILY_NO_REFERENCE
        db_session.commit()
    elif case == 'no_weather':
        clock.raw = {}
    text, _ = clock.load()
    if case == 'help_only':
        text = client.post('/action/help', data=clock.post_data).text
    assert '天气请在都昌时间' not in text and '以下天气来自都昌县参考点' not in text
    assert 'data-family-current' not in text and 'id="btnHelp"' in text
    assert 'data-family-clock' in text and '今天没有清单项' in text
    assert '请重新打开行动页再记录今天的行动。仍可求助。' in text


def test_help_ack_and_marked_closed_remain_distinct_without_javascript(clock, client):
    clock.load()
    reply = client.post('/action/help', json=clock.post_data, headers={'X-CSRF-Token': 'clock-fixture'})
    ref = reply.json['help_ref']
    assert reply.json['state']['closed'] is False
    for stage, closed in [('help_acknowledged', False), ('closed', True)]:
        events.record_event(clock.pair, stage, 'caregiver', 'manual', help_ref=ref)
        text, _ = clock.load()
        assert '照护人已确认收到' in text
        assert ('将这次求助标为已处理' in text) == closed
        if closed:
            assert '仍需帮助时请直接打电话，也可以再次求助' in text
    later = client.post('/action/help', data=clock.post_data)
    assert later.status_code == 200 and events.help_round_ref(clock.pair) != ref
    assert not events.today_state(clock.pair)['closed']
    text = later.text
    assert '尚未收到确认' in text and '将这次求助标为已处理' not in text
