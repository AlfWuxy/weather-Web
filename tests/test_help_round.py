"""求助的批次、跨夜响应、重复点击与汇总。全部在临时库使用合成记录。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import json
from threading import Barrier

import pytest

from core.db_models import ActionEvent, CommunityDaily, DailyStatus, Notification, Pair, User
from core.extensions import db
from core.time_utils import date_to_utc_start, ensure_utc_aware, today_local
from services.action_events import (
    InvalidTransition, funnel, help_round_ref, pair_hash, pending_help, record_event, today_state, unverified_help_days,
)
from services.user._helpers import (
    _auto_escalate_overdue_statuses, _build_community_snapshot, _notify_community_escalation, _open_help_statuses,
    _refresh_community_daily,
)


def _pair(n=1, *, test=False, qa=False, place='核对点'):
    user = User(username=f'help-round-{n}', role='caregiver')
    user.set_password('synthetic')
    db.session.add(user)
    db.session.flush()
    person = Pair(
        caregiver_id=user.id, community_code=place,
        elder_code=('qa_' if qa else 'pair-') + str(n), short_code=f'7{n:07d}',
        is_test=test, status='active',
    )
    db.session.add(person)
    db.session.commit()
    return person


@pytest.fixture
def start(db_session):
    pair = _pair()
    day = today_local() - timedelta(days=2)
    at = date_to_utc_start(day) + timedelta(hours=12)
    record_event(pair, 'seen', 'system', 'web_shortcode', now=at)
    return pair, day, at


def _ask(pair, when):
    return record_event(pair, 'help_requested', 'elder', 'web_shortcode', now=when)


def _act(pair, stage, when, **kwargs):
    return record_event(pair, stage, 'caregiver', 'manual', now=when, **kwargs)


def _status(pair, day):
    return DailyStatus.query.filter_by(pair_id=pair.id, status_date=day).one()


@pytest.mark.parametrize('gap', [0, 1, 59, 60, 61, 300])
def test_help_in_same_second_or_later_reopens_without_reusing_old_confirmation(start, gap):
    pair, day, at = start
    record_event(pair, 'self_reported', 'elder', 'web_shortcode', now=at)
    first = _ask(pair, at)
    first_ref = help_round_ref(pair, day)
    _act(pair, 'caregiver_verified', at)
    _act(pair, 'help_acknowledged', at)
    _act(pair, 'closed', at)
    assert pending_help(pair) == []
    assert help_round_ref(pair, day) == first_ref

    now = at + timedelta(seconds=gap)
    second = _ask(pair, now)
    assert second.id != first.id
    assert second.was_created
    after = today_state(pair, day)
    assert after['help_requested'] and after['self_reported']
    assert not any(after[k] for k in ['closed', 'help_acknowledged', 'caregiver_verified'])
    status = _status(pair, day)
    assert status.help_flag and status.confirmed_at
    assert not status.help_acknowledged_at and not status.verified_at and not status.closed_at
    assert funnel(day, day)['open_help_count'] == 1
    current = help_round_ref(pair, day)
    assert current != first_ref and len(current) == 32
    assert pending_help(pair) == [{
        'date': day.isoformat(), 'ref': current, 'help_requested': True,
        'help_acknowledged': False, 'caregiver_verified': False, 'closed': False,
    }]
    for stale in (None, first_ref, ''):
        with pytest.raises(InvalidTransition):
            _act(pair, 'help_acknowledged', now, help_ref=stale, expected_day=day)
    with pytest.raises(InvalidTransition):
        _act(pair, 'closed', now, help_ref=current)
    _act(pair, 'caregiver_verified', now, help_ref=current)
    with pytest.raises(InvalidTransition):
        _act(pair, 'closed', now, help_ref=current)
    ack = _act(pair, 'help_acknowledged', now, help_ref=current)
    assert ack.was_created and pending_help(pair)[0]['help_acknowledged']
    close = _act(pair, 'closed', now, help_ref=current)
    replay = _act(pair, 'closed', now, help_ref=current)
    assert replay.id == close.id and close.was_created and not replay.was_created
    assert pending_help(pair) == []
    assert funnel(day, day)['open_help_count'] == 0


def test_repeat_click_and_followup_after_first_response(start):
    pair, day, at = start
    first = _ask(pair, at)
    again = _ask(pair, at + timedelta(seconds=60))
    assert first.id == again.id and first.was_created and not again.was_created
    old_ref = help_round_ref(pair, day)
    second = _ask(pair, at + timedelta(seconds=61))
    assert second.was_created and second.id != first.id
    new_ref = help_round_ref(pair, day)
    assert new_ref != old_ref
    now = at + timedelta(seconds=121)
    _act(pair, 'help_acknowledged', now, help_ref=new_ref)
    assert funnel(day, day)['median_help_requested_to_ack_minutes'] == 1
    assert _ask(pair, now).was_created
    assert not pending_help(pair)[0]['help_acknowledged']
    assert help_round_ref(pair, day) != new_ref


def test_new_ordinary_page_must_still_match_day_and_absence_of_help(start):
    pair, day, at = start
    assert help_round_ref(pair, day) is None
    _act(pair, 'caregiver_verified', at, help_ref='', expected_day=day)
    with pytest.raises(InvalidTransition):
        _act(pair, 'closed', at + timedelta(days=1), help_ref='', expected_day=day)
    _ask(pair, at)
    with pytest.raises(InvalidTransition):
        _act(pair, 'closed', at)
    with pytest.raises(InvalidTransition):
        _act(pair, 'caregiver_verified', at, help_ref='', expected_day=day)
    assert not today_state(pair, day)['caregiver_verified']
    assert _status(pair, day).verified_at is None


def test_overnight_response_uses_exact_request_day_and_real_receipt_clock(start):
    pair, day, at = start
    before = date_to_utc_start(day + timedelta(days=1)) - timedelta(minutes=1)
    after = before + timedelta(minutes=3)
    _ask(pair, before)
    ref = help_round_ref(pair, day)
    with pytest.raises(InvalidTransition):
        _act(pair, 'help_acknowledged', after)
    with pytest.raises(InvalidTransition):
        _act(pair, 'help_acknowledged', after, help_ref=ref, expected_day=day + timedelta(days=1))
    newer = day + timedelta(days=1)
    record_event(pair, 'seen', 'system', 'web_shortcode', now=after)
    _act(pair, 'caregiver_verified', after, expected_day=newer, help_ref='')
    _ask(pair, after)
    assert [item['date'] for item in pending_help(pair)] == [day.isoformat(), newer.isoformat()]
    event = _act(pair, 'help_acknowledged', after, help_ref=ref, expected_day=day)
    assert event.local_date == day and ensure_utc_aware(event.created_at) == after
    assert ensure_utc_aware(_status(pair, day).help_acknowledged_at) == after
    assert not today_state(pair, newer)['help_acknowledged']
    assert funnel(day, day)['median_help_requested_to_ack_minutes'] == 3
    _act(pair, 'closed', after + timedelta(minutes=1), help_ref=ref)
    assert funnel(day, day)['median_to_closed_minutes'] == 1
    assert funnel(day, day)['open_help_count'] == 0
    assert funnel(day, newer)['open_help_count'] == 1
    assert [item['date'] for item in pending_help(pair)] == [newer.isoformat()]
    assert today_state(pair, day)['closed'] and not today_state(pair, newer)['closed']


def test_invalid_reference_dates_other_pairs_and_disabled_pairs(start, app, monkeypatch):
    pair, day, at = start
    _ask(pair, at)
    other = _pair(2)
    record_event(other, 'seen', 'system', 'web_shortcode', now=at)
    _ask(other, at)
    ref = help_round_ref(pair, day)
    wrong = help_round_ref(other, day)
    for value in (True, 42, [], {}, '', ' ', 'a' * 31, '甲' * 32, ref + ' ', wrong):
        with pytest.raises(InvalidTransition):
            _act(pair, 'help_acknowledged', at, help_ref=value)
    for invalid in (True, day.isoformat(), datetime.min, date.max):
        with pytest.raises(InvalidTransition):
            _act(pair, 'help_acknowledged', at, help_ref=ref, expected_day=invalid)
    with pytest.raises(InvalidTransition):
        _act(pair, 'delivered', at, help_ref=ref)
    with pytest.raises(InvalidTransition):
        _act(pair, 'help_acknowledged', at - timedelta(seconds=1), help_ref=ref)
    with monkeypatch.context() as m:
        m.setitem(app.config, 'SECRET_KEY', None)
        assert help_round_ref(pair, day) is None and pending_help(pair) == []
        with pytest.raises(InvalidTransition):
            _act(pair, 'help_acknowledged', at, help_ref=ref)
    pair.status = 'inactive'
    db.session.commit()
    assert pending_help(pair) == [] and help_round_ref(pair, day) is None
    with pytest.raises(InvalidTransition):
        _act(pair, 'help_acknowledged', at, help_ref=ref)
    assert ActionEvent.query.filter_by(stage='help_acknowledged').count() == 0


def test_legacy_same_day_close_does_not_hide_later_request_or_trigger_a_repeat(start, monkeypatch):
    pair, day, at = start
    _ask(pair, at)
    _act(pair, 'help_acknowledged', at)
    _act(pair, 'closed', at)
    # 模拟旧版附带陈旧结案时间的同秒第二次求助。仅读取时复核，不能改写历史。
    db.session.add(ActionEvent(
        stage='help_requested', pair_id=pair.id, local_date=day, actor_role='elder',
        channel='web_shortcode', created_at=at,
    ))
    db.session.commit()
    status = _status(pair, day)
    assert status.closed_at is not None
    code = pair.community_code
    assert _open_help_statuses([code], {pair.id}, day) == [status]
    assert _build_community_snapshot(code, day)['open_help_count'] == 1
    assert _build_community_snapshot(code, day + timedelta(days=1))['overnight_help_count'] == 1
    assert status.closed_at is not None
    stale = CommunityDaily(community_code=code, date=day, open_help_count=9, outreach_summary='旧值')
    db.session.add(stale)
    db.session.commit()
    monkeypatch.setattr('services.user._helpers._notify_community_escalation',
                        lambda *_: pytest.fail('静默复核不得发通知'))
    ref = pending_help(pair)[0]['ref']
    later = at + timedelta(days=1)
    _act(pair, 'help_acknowledged', later, help_ref=ref)
    assert ensure_utc_aware(status.help_acknowledged_at) == later and status.closed_at is None
    _act(pair, 'closed', later, help_ref=ref)
    assert ensure_utc_aware(status.closed_at) == later
    assert _build_community_snapshot(code, day)['open_help_count'] == 0
    assert '求助' not in _build_community_snapshot(code, day)['outreach_summary']
    assert _build_community_snapshot(code, day + timedelta(days=1))['overnight_help_count'] == 0
    assert stale.open_help_count == 9
    _refresh_community_daily(code, day, notify=False)
    assert stale.open_help_count == 0
    assert '求助' not in stale.outreach_summary


def test_community_suppresses_test_relationships_and_counts_per_business_day(start):
    pair, day, at = start
    _ask(pair, at)
    for other in (_pair(2, qa=True), _pair(3, test=True), _pair(4, place='另一点')):
        record_event(other, 'seen', 'system', 'web_shortcode', now=at)
        _ask(other, at)
    code = pair.community_code
    _refresh_community_daily(code, day, notify=False)
    report = CommunityDaily.query.filter_by(community_code=code, date=day).one()
    assert (report.total_people, report.open_help_count) == (1, 1)
    nxt = day + timedelta(days=1)
    record_event(pair, 'seen', 'system', 'web_shortcode', now=at + timedelta(days=1))
    _ask(pair, at + timedelta(days=1))
    snapshot = _build_community_snapshot(code, nxt)
    assert (snapshot['total_people'], snapshot['overnight_help_count'], snapshot['open_help_count']) == (1, 1, 2)
    assert _open_help_statuses([code], {pair.id}, nxt) == [_status(pair, nxt), _status(pair, day)]


def test_new_help_uses_current_round_clock_even_after_earlier_daily_checkin(start, monkeypatch):
    pair, day, at = start
    record_event(pair, 'self_reported', 'elder', 'web_shortcode', now=at)
    _ask(pair, at)
    status = _status(pair, day)
    monkeypatch.setattr('services.user._helpers.utcnow', lambda: at + timedelta(minutes=1))
    assert _auto_escalate_overdue_statuses([status], day) == 0
    monkeypatch.setattr('services.user._helpers.utcnow', lambda: at + timedelta(hours=4))
    monkeypatch.setattr('services.user._helpers._notify_community_escalation', lambda *_: None)
    assert _auto_escalate_overdue_statuses([status], day) == 1
    _act(pair, 'help_acknowledged', at + timedelta(hours=4))
    _act(pair, 'closed', at + timedelta(hours=4))
    assert _auto_escalate_overdue_statuses([status], day) == 0


def test_concurrent_duplicate_help_emits_one_notification_receipt(start, app):
    pair, day, at = start
    pair_id = pair.id
    gate = Barrier(2)

    def click():
        with app.app_context():
            current = db.session.get(Pair, pair_id)
            gate.wait(timeout=8)
            event = _ask(current, at)
            return event.id, event.was_created
    with ThreadPoolExecutor(max_workers=2) as pool:
        left, right = list(pool.map(lambda _: click(), range(2)))
    assert left[0] == right[0] and {left[1], right[1]} == {True, False}
    assert ActionEvent.query.filter_by(pair_id=pair_id, stage='help_requested').count() == 1


def test_legacy_undocumented_help_waits_for_review(start):
    pair, day, at = start
    status = _status(pair, day)
    status.help_flag = True
    db.session.commit()
    assert unverified_help_days(pair) == [day]
    assert pending_help(pair) == [] and help_round_ref(pair, day) is None
    _act(pair, 'caregiver_verified', at, help_ref='', expected_day=day)
    for kwargs in ({}, dict(help_ref='', expected_day=day)):
        with pytest.raises(InvalidTransition):
            _act(pair, 'closed', at, **kwargs)
    assert not status.closed_at and unverified_help_days(pair) == [day]
    assert _ask(pair, at).was_created
    assert unverified_help_days(pair) == []
    assert pending_help(pair)[0]['date'] == day.isoformat()


@pytest.mark.parametrize('payload', [
    {'action_id': 'free_text'}, {'action_id': ['water']}, {'action_id': 'water '},
    {'script_version': 'unrecognized'}, {'script_version': True},
    {'action_id': 'water', 'meta': {'teachback_action_id': 'mismatch'}},
])
def test_no_unrecognised_codes_in_event_or_metadata(start, payload):
    pair, day, at = start
    with pytest.raises(InvalidTransition):
        record_event(pair, 'action_selected', 'elder', 'web_shortcode', now=at, **payload)
    assert not today_state(pair, day)['action_selected']


def test_community_notification_is_unique_per_round_and_not_a_response_token(start, app, monkeypatch):
    pair, day, at = start
    monkeypatch.setitem(app.config, 'FEATURE_NOTIFICATIONS', True)
    user = User(username='care-reference-review', role='community', authorized_community=pair.community_code)
    user.set_password('synthetic')
    db.session.add(user)
    db.session.commit()
    refs = []
    for _ in range(2):
        _ask(pair, at)
        ref = help_round_ref(pair, day)
        refs.append(ref)
        status = _status(pair, day)
        status.relay_stage = 'backup'
        db.session.commit()
        assert _notify_community_escalation([status, status], day) == 1
        assert _notify_community_escalation([status], day) == 0
        _act(pair, 'help_acknowledged', at, help_ref=ref)
        _act(pair, 'closed', at, help_ref=ref)
        assert _notify_community_escalation([status], day) == 0
    notes = Notification.query.filter_by(user_id=user.id, category='community_escalation').all()
    assert len(notes) == 2 and refs[0] != refs[1]
    assert all(ref not in note.meta for note in notes for ref in refs)


def test_reply_repeat_within_round_does_not_reuse_another_round(start):
    pair, day, at = start
    _ask(pair, at)
    for gap in (0, 65):
        t = at + timedelta(seconds=gap)
        first = _act(pair, 'help_acknowledged', t)
        second = _act(pair, 'help_acknowledged', t)
        assert first.was_created and not second.was_created and first.id == second.id
    _ask(pair, t)
    ref = help_round_ref(pair, day)
    fresh = _act(pair, 'help_acknowledged', t, help_ref=ref)
    assert fresh.was_created and fresh.id != second.id


def test_legacy_close_after_reopening_requires_evidence_of_another_response(start):
    pair, day, at = start
    _ask(pair, at)
    _act(pair, 'help_acknowledged', at)
    _ask(pair, at + timedelta(seconds=1))
    status = _status(pair, day)
    status.help_acknowledged_at = at
    status.closed_at = at + timedelta(seconds=2)
    db.session.add(ActionEvent(
        pair_id=pair.id, local_date=day, stage='closed', actor_role='caregiver',
        channel='manual', created_at=status.closed_at,
    ))
    db.session.commit()
    assert len(pending_help(pair)) == 1
    assert today_state(pair, day)['closed'] is False
    assert _build_community_snapshot(pair.community_code, day)['open_help_count'] == 1
    assert _build_community_snapshot(pair.community_code, day + timedelta(days=1))['overnight_help_count'] == 1
    assert funnel(day, day)['open_help_count'] == 1


def test_old_close_racing_new_request_does_not_close_it(start, app):
    pair, day, at = start
    _ask(pair, at)
    ref = help_round_ref(pair, day)
    _act(pair, 'help_acknowledged', at)
    pair_id = pair.id
    gate = Barrier(2)

    def touch(reopen):
        with app.app_context():
            current = db.session.get(Pair, pair_id)
            gate.wait(timeout=8)
            if reopen:
                return _ask(current, at).was_created
            try:
                _act(current, 'closed', at, help_ref=ref)
            except InvalidTransition:
                db.session.rollback()
            return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert all(pool.map(touch, (False, True)))
    assert len(pending_help(pair)) == 1 and pending_help(pair)[0]['ref'] != ref
    assert not today_state(pair, day)['closed'] and not today_state(pair, day)['help_acknowledged']
    db.session.expire_all()
    status = _status(pair, day)
    assert not status.closed_at and not status.help_acknowledged_at



def test_preexisting_help_notification_does_not_fire_again_on_first_refresh(start, app, monkeypatch):
    pair, day, at = start
    monkeypatch.setitem(app.config, 'FEATURE_NOTIFICATIONS', True)
    user = User(username='community-preexisting', role='community', authorized_community=pair.community_code)
    user.set_password('synthetic')
    db.session.add(user)
    db.session.flush()
    _ask(pair, at)
    status = _status(pair, day)
    status.relay_stage = 'backup'
    db.session.add(Notification(user_id=user.id, category='community_escalation',
                                title='旧版提示', message='仅供测试', meta=json.dumps({
                                    'pair_hash': pair_hash(pair.id),
                                    'status_date': day.isoformat(),
                                    'relay_stage': 'backup',
                                    'help_flag': True,
                                })))
    db.session.commit()
    assert _notify_community_escalation([status], day) == 0
    _act(pair, 'help_acknowledged', at)
    _ask(pair, at)
    assert _notify_community_escalation([status], day) == 1
    assert _notify_community_escalation([status], day) == 0


@pytest.mark.parametrize('channel', ['web_shortcode', 'web_token', 'elder_mode'])
def test_page_help_first_request_takes_one_clock_after_midnight(start, monkeypatch, channel):
    from services import action_events

    pair, day, at = start
    second_day = day + timedelta(days=1)
    instant = date_to_utc_start(second_day)
    clock = iter((instant,))
    monkeypatch.setattr(action_events, 'utcnow', lambda: next(clock))
    help_event = action_events.record_page_help(pair, channel)
    assert help_event.local_date == second_day
    entries = ActionEvent.query.filter_by(pair_id=pair.id, local_date=second_day).order_by(ActionEvent.id).all()
    assert [(e.stage, e.channel, ensure_utc_aware(e.created_at)) for e in entries] == [
        ('seen', channel, instant), ('help_requested', channel, instant),
    ]
    assert [e['date'] for e in pending_help(pair)] == [second_day.isoformat()]
    assert not _status(pair, day).help_flag
    assert _status(pair, second_day).help_flag
    assert not _status(pair, second_day).confirmed_at


def test_page_help_fails_as_one_transaction_and_requires_page_channel(start, monkeypatch):
    from services import action_events

    pair, day, at = start
    second_day = day + timedelta(days=1)
    instant = date_to_utc_start(second_day)
    with pytest.raises(InvalidTransition):
        action_events.record_page_help(pair, 'manual', now=instant)
    with pytest.raises(InvalidTransition):
        _ask(pair, instant)
    db.session.rollback()

    def fail(*_args, **_kwargs):
        raise RuntimeError('synthetic_failure')
    monkeypatch.setattr(action_events, '_apply_daily_status', fail)
    with pytest.raises(RuntimeError):
        action_events.record_page_help(pair, 'elder_mode', now=instant)
    db.session.rollback()
    assert ActionEvent.query.filter_by(pair_id=pair.id, local_date=second_day).count() == 0
    assert DailyStatus.query.filter_by(pair_id=pair.id, status_date=second_day).count() == 0


def test_concurrent_first_page_help_records_ordered_entry_once(app, db_session):
    from services.action_events import record_page_help

    pid = _pair(25).id
    at = date_to_utc_start(today_local())
    gate = Barrier(4)

    def press(channel):
        with app.app_context():
            p = db.session.get(Pair, pid)
            gate.wait(timeout=10)
            event = record_page_help(p, channel, now=at)
            return event.id, event.was_created
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(press, ('elder_mode', 'web_shortcode', 'web_token', 'elder_mode')))
    assert len({i for i, _ in rows}) == 1 and sum(created for _, created in rows) == 1
    assert [e.stage for e in ActionEvent.query.filter_by(pair_id=pid).order_by(ActionEvent.id)] == [
        'seen', 'help_requested',
    ]
