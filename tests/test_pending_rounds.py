"""只在临时库验证家属网页和小程序对同一天、同一轮求助的理解。"""
from datetime import datetime, timedelta
from re import findall, fullmatch, search, S
from types import SimpleNamespace

import pytest

from core.db_models import ActionEvent, CommunityDaily, DailyStatus, Debrief, FamilyMember, Pair, User
from core.time_utils import date_to_utc_start, ensure_utc_aware
from core.usage import create_api_token
from services.action_events import record_event, today_state
from services.user import caregiver_service as care


PENDING = '/mp/api/v1/pending'
CSRF = 'pending-synthetic-only'


def _web_actor(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = user.get_id()
        session['_fresh'] = True
        session['_csrf_token'] = CSRF


def _user(session, idx):
    user = User(username=f'pending-round-{idx}', role='caregiver')
    user.set_password('synthetic')
    session.add(user)
    session.flush()
    return user


def _pair(session, user, idx, member=None):
    pair = Pair(
        caregiver_id=user.id, member_id=member.id if member else None,
        short_code=f'6{idx:07d}', community_code='待办核对点', location_query='其他村庄',
        elder_code=f'pending-round-{idx}', status='active',
    )
    session.add(pair)
    session.commit()
    return pair


@pytest.fixture
def family(client, db_session, monkeypatch):
    # 将北京时间固定在零点后，避免某个开发时区改变测试日期。
    current = datetime(2026, 9, 7, 0, 10)
    day = current.date()
    now = date_to_utc_start(day) + timedelta(minutes=10)
    monkeypatch.setattr('core.time_utils.now_local', lambda: current)
    monkeypatch.setattr('services.action_events.utcnow', lambda: now)

    def unexpected(*args, **kwargs):
        pytest.fail('待办确认不能发消息或查询天气')

    monkeypatch.setattr('services.user._helpers._notify_community_escalation', unexpected)
    monkeypatch.setattr(care, 'get_weather_with_cache', unexpected)
    user = _user(db_session, 1)
    member = FamilyMember(user_id=user.id, name='模拟不可回显姓名', relation='母亲')
    db_session.add(member)
    db_session.flush()
    pair = _pair(db_session, user, 1, member)
    token = create_api_token(user.id, name='pending-round')
    _web_actor(client, user)
    return SimpleNamespace(
        pair=pair, user=user, member=member, session=db_session, day=day, now=now,
        previous=day - timedelta(days=1), headers={'Authorization': 'Bearer ' + token},
        detail=f'/caregiver/pair/{pair.id}', mp=f'/mp/api/v1/pairs/{pair.id}/events',
        web=f'/caregiver/pair/{pair.id}/action-log',
    )


def _ask(family, offset, pair=None):
    when = family.now + timedelta(minutes=offset)
    pair = pair or family.pair
    record_event(pair, 'seen', 'system', 'web_shortcode', now=when)
    return record_event(pair, 'help_requested', 'elder', 'web_shortcode', now=when)


def _read(client, family):
    res = client.get(PENDING, headers=family.headers)
    assert res.status_code == 200 and 'no-store' in res.headers['Cache-Control']
    packet = res.get_json()
    assert packet['data']['business_day'] == family.day.isoformat()
    assert packet['pairs'] == packet['data']['pairs']
    return next(item for item in packet['pairs'] if item['pair_id'] == family.pair.id)


def _post(client, family, transport, stage, item=None, **extra):
    fields = {'business_day': item['date'], 'help_ref': item['ref']} if item else {}
    if transport == 'web':
        res = client.post(family.web, json={'event': stage, **fields, **extra},
                          headers={'X-CSRF-Token': CSRF, 'Accept': 'application/json'})
    else:
        res = client.post(family.mp, json={'stage': stage, **fields, **extra}, headers=family.headers)
    return res


def _success(response, day, stage):
    assert response.status_code == 200
    packet = response.get_json()
    result = packet['data'] if 'data' in packet else packet
    assert result['state'][stage] is True
    assert result['business_day'] == day.isoformat()
    assert result['summary_updated'] is True


def _forms(html, stage):
    forms = findall(r'<form\b[^>]*>(.*?)</form>', html, S)
    fields = [dict(findall(r'name="([a-z_]+)" value="([^"]*)"', form)) for form in forms]
    return [item for item in fields if item.get('event') == stage]


@pytest.mark.parametrize('ack,close', [('web', 'mp'), ('mp', 'web')])
def test_yesterday_is_distinct_from_todays_open_help(client, family, ack, close):
    _ask(family, -11)
    _ask(family, -9)
    row = _read(client, family)
    assert row['today']['help_requested'] and not row['today']['help_acknowledged']
    before, current = row['pending_help']
    assert [before['date'], current['date']] == [family.previous.isoformat(), family.day.isoformat()]
    assert before['ref'] != current['ref'] and fullmatch('[0-9a-f]{32}', before['ref'])
    page = client.get(family.detail)
    assert 'no-store' in page.headers['Cache-Control']
    assert '以前未结的求助' in page.text and '今日求助' in page.text
    forms = _forms(page.text, 'help_acknowledged')
    assert [f['help_ref'] for f in forms] == [before['ref'], current['ref']]
    assert not _forms(page.text, 'closed')
    _success(_post(client, family, ack, 'help_acknowledged', before),
             family.previous, 'help_acknowledged')
    assert not today_state(family.pair, family.day)['help_acknowledged']
    event = ActionEvent.query.filter_by(stage='help_acknowledged').one()
    assert ensure_utc_aware(event.created_at) == family.now
    assert event.local_date == family.previous
    page = client.get(family.detail)
    assert _forms(page.text, 'closed')[0]['help_ref'] == before['ref']
    assert _forms(page.text, 'help_acknowledged')[0]['help_ref'] == current['ref']
    _success(_post(client, family, close, 'closed', before), family.previous, 'closed')
    assert _read(client, family)['pending_help'] == [current]
    assert CommunityDaily.query.filter_by(date=family.previous).one().open_help_count == 0
    assert CommunityDaily.query.filter_by(date=family.day).one().open_help_count == 1


def test_web_forms_cannot_confirm_the_next_request(client, family):
    _ask(family, -1)
    form = _forms(client.get(family.detail).text, 'help_acknowledged')[0]
    assert client.post(family.web, data=form).status_code == 302
    close_form = _forms(client.get(family.detail).text, 'closed')[0]
    assert client.post(family.web, data=close_form).status_code == 302
    assert not _read(client, family)['pending_help']
    # 全部在一个时刻发生，顺序由服务端写入先后决定。
    _ask(family, 0)
    new_item = _read(client, family)['pending_help'][0]
    assert new_item['ref'] != form['help_ref']
    before = ActionEvent.query.count()
    for stale in (form, close_form):
        response = client.post(family.web, data=stale, follow_redirects=True)
        assert '这次没有写入' in response.text and new_item['ref'] in response.text
    for channel in ('web', 'mp'):
        assert _post(client, family, channel, 'help_acknowledged').status_code == 400
        assert _post(client, family, channel, 'closed', new_item).status_code == 400
    assert ActionEvent.query.count() == before
    _success(_post(client, family, 'mp', 'help_acknowledged', new_item), family.day, 'help_acknowledged')
    _success(_post(client, family, 'web', 'closed', new_item), family.day, 'closed')
    assert not _read(client, family)['pending_help']


@pytest.mark.parametrize('channel', ['web', 'mp'])
def test_legacy_clients_cannot_close_an_unacknowledged_request(client, family, channel):
    _ask(family, -12)
    assert _post(client, family, channel, 'help_acknowledged').status_code == 400
    _ask(family, -6)
    _success(_post(client, family, channel, 'caregiver_verified'), family.day, 'caregiver_verified')
    assert _post(client, family, channel, 'closed').status_code == 400
    assert not _forms(client.get(family.detail).text, 'closed')
    _success(_post(client, family, channel, 'help_acknowledged'), family.day, 'help_acknowledged')
    _success(_post(client, family, channel, 'closed'), family.day, 'closed')
    assert [item['date'] for item in _read(client, family)['pending_help']] == [family.previous.isoformat()]


@pytest.mark.parametrize('channel', ['web', 'mp'])
def test_ordinary_tasks_remain_scoped_to_the_day_and_no_help(client, family, channel):
    record_event(family.pair, 'seen', 'system', 'web_shortcode', now=family.now)
    item = {'ref': '', 'date': family.day.isoformat()}
    stale = {'ref': '', 'date': family.previous.isoformat()}
    assert _post(client, family, channel, 'caregiver_verified', stale).status_code == 400
    _success(_post(client, family, channel, 'caregiver_verified', item), family.day, 'caregiver_verified')
    _ask(family, 0)
    assert _post(client, family, channel, 'closed', item).status_code == 400
    assert not today_state(family.pair, family.day)['closed']


@pytest.mark.parametrize('channel', ['web', 'mp'])
def test_reject_wrong_scope_and_uncontrolled_fields(client, family, channel):
    other = _pair(family.session, family.user, 2)
    _ask(family, -7, other)
    _ask(family, -5)
    current = _read(client, family)['pending_help'][0]
    items = client.get(PENDING, headers=family.headers).get_json()['pairs']
    another = next(item for item in items if item['pair_id'] == other.id)['pending_help'][0]
    before = ActionEvent.query.count()
    for extra in [
        {'help_ref': another['ref']}, {'help_ref': None}, {'help_ref': []}, {'help_ref': 'x' * 32},
        {'business_day': family.previous.isoformat()}, {'business_day': family.day.strftime('%Y%m%d')},
        {'business_day': False}, {'comment': '任意内容'}, {'messenger_role': '随手写'},
    ]:
        assert _post(client, family, channel, 'help_acknowledged', current, **extra).status_code == 400
    assert ActionEvent.query.count() == before
    assert _post(client, family, channel, 'delivered', messenger_role='随手写',
                 channel='phone_call').status_code == 400


def test_care_form_codes_only_and_debrief_consent(client, family):
    _ask(family, -1)
    status = DailyStatus.query.filter_by(pair_id=family.pair.id, status_date=family.day).one()
    status.caregiver_note = '旧备注不可显示'
    status.caregiver_actions = '["历史自由文字"]'
    family.session.add(Debrief(date=family.day, pair_id=family.pair.id, community_code='核对点',
                               question_1='完成', question_2='家人', question_3='旧称呼不可显示',
                               difficulty='旧困难不可显示'))
    family.session.commit()
    page = client.get(family.detail).text
    assert '旧备注不可显示' not in page and '历史自由文字' not in page
    assert '未提交或未选择关联' in page and '<textarea' not in page
    status.debrief_optin = True
    family.session.commit()
    page = client.get(family.detail).text
    assert '事后记录（如已关联）' in page and search('支持来源.*家人', page)
    assert '旧称呼不可显示' not in page and '旧困难不可显示' not in page
    fields = dict(csrf_token=CSRF, caregiver_actions='remind')
    for value in ('自行添加内容', '已电话确认 更多文字'):
        res = client.post(family.web, data={**fields, 'caregiver_note': value}, follow_redirects=True)
        assert '没有保存' in res.text and value not in res.text
        assert status.caregiver_note == '旧备注不可显示'
    assert client.post(family.web, data={**fields, 'caregiver_note': '已电话确认'}).status_code == 302
    assert status.caregiver_note == '已电话确认'


def test_no_cross_family_or_free_labels(client, family):
    _ask(family, -1)
    family.member.relation = '模拟旧自由文本'
    family.session.commit()
    packet = client.get(PENDING, headers=family.headers)
    assert '模拟旧自由文本' not in packet.text and '模拟不可回显姓名' not in packet.text
    other = _user(family.session, 2)
    family.member.user_id = other.id
    family.session.commit()
    assert client.get(family.detail).status_code == 404
    assert _post(client, family, 'web', 'help_acknowledged').status_code == 404
    assert _post(client, family, 'mp', 'help_acknowledged').status_code == 404
    assert not client.get(PENDING, headers=family.headers).get_json()['pairs']
    family.member.user_id = family.user.id
    family.pair.status = 'inactive'
    family.session.commit()
    assert client.get(family.detail).status_code == 404
    assert _post(client, family, 'mp', 'help_acknowledged').status_code == 404
    family.user.role = 'community'
    family.session.commit()
    assert client.get(PENDING, headers=family.headers).status_code == 403
    assert _post(client, family, 'mp', 'help_acknowledged').status_code == 403


def test_unverified_daily_note_remains_visible_without_an_action_button(client, family):
    for day in (family.previous, family.day):
        family.session.add(DailyStatus(pair_id=family.pair.id, status_date=day,
                                       community_code=family.pair.community_code, help_flag=True))
    family.session.commit()
    row = _read(client, family)
    assert not row['pending_help'] and not row['today']['help_requested']
    assert row['unverified_help_days'] == [family.previous.isoformat(), family.day.isoformat()]
    page = client.get(family.detail).text
    assert '求助记录待核实' in page and '请直接联系当事人' in page
    for stage in ('help_acknowledged', 'caregiver_verified', 'closed'):
        assert not _forms(page, stage)
    assert ActionEvent.query.count() == 0


@pytest.mark.parametrize('channel,key', [('mp', 'stage'), ('web', 'event')])
def test_duplicate_json_is_not_a_valid_acknowledgement(client, family, channel, key):
    _ask(family, -1)
    current = _read(client, family)['pending_help'][0]
    body = ('{"' + key + '":"help_acknowledged","business_day":"' + current['date'] +
            '","help_ref":"stale","help_ref":"' + current['ref'] + '"}')
    headers = family.headers if channel == 'mp' else {'X-CSRF-Token': CSRF}
    response = client.post(getattr(family, channel), data=body, content_type='application/json', headers=headers)
    assert response.status_code == 400 and response.get_json()['error'] == 'invalid_payload'
    assert not today_state(family.pair, family.day)['help_acknowledged']


def test_delivered_and_no_duplicate_logging(client, family):
    from core.db_models import UsageEvent
    fields = {'business_day': family.day.isoformat(), 'messenger_role': '子女', 'channel': 'phone_call'}
    _success(_post(client, family, 'web', 'delivered', **fields), family.day, 'delivered')
    fields['messenger_role'] = 'child'
    _success(_post(client, family, 'mp', 'delivered', **fields), family.day, 'delivered')
    assert ActionEvent.query.filter_by(stage='delivered').count() == 1
    assert UsageEvent.query.filter_by(event_type='caregiver_delivered').count() == 1
    fields['business_day'] = family.previous.isoformat()
    assert _post(client, family, 'mp', 'delivered', **fields).status_code == 400


@pytest.mark.parametrize('channel', ['web', 'mp'])
def test_late_report_refresh_failure_does_not_invalidate_the_receipt(client, family, channel, monkeypatch):
    _ask(family, -15)
    selected = _read(client, family)['pending_help'][0]
    seen = []

    def interrupted(code, day, *, notify):
        assert notify is False
        seen.append(day)
        if day == family.previous:
            raise RuntimeError('合成中断')

    monkeypatch.setattr(care, '_refresh_community_daily', interrupted)
    response = _post(client, family, channel, 'help_acknowledged', selected)
    payload = response.get_json()
    result = payload.get('data', payload)
    assert result['summary_updated'] is False
    assert result['state']['help_acknowledged'] is True
    assert seen == [family.previous, family.day]
    assert ActionEvent.query.filter_by(stage='help_acknowledged').count() == 1


@pytest.mark.parametrize('transport', ['web', 'mp'])
def test_move_same_day_retains_family_help_without_transferring_history(client, family, transport):
    from services.user._helpers import _open_help_statuses

    pair = family.pair
    record_event(pair, 'seen', 'system', 'web_shortcode', now=family.now - timedelta(minutes=5))
    origin = pair.community_code
    pair.community_code = '新核对点'
    family.session.commit()
    record_event(pair, 'help_requested', 'elder', 'web_shortcode', now=family.now)
    row = _read(client, family)['pending_help'][0]
    assert row['community_review'] is True and origin not in str(row)
    assert not _open_help_statuses([origin, pair.community_code], [pair.id], family.day)
    assert DailyStatus.query.filter_by(pair_id=pair.id, status_date=family.day).one().community_code == origin
    page = client.get(family.detail)
    assert page.status_code == 200 and '社区归属待核对' in page.get_data(as_text=True)
    _success(_post(client, family, transport, 'help_acknowledged', row), family.day, 'help_acknowledged')
    assert _read(client, family)['pending_help'][0]['community_review'] is True
    _success(_post(client, family, transport, 'closed', row), family.day, 'closed')
    assert not _read(client, family)['pending_help']
    assert DailyStatus.query.filter_by(pair_id=pair.id, status_date=family.day).one().community_code == origin
