"""只用合成批次和临时库，核对家庭推送、首日订正和相邻日提示。"""
from datetime import datetime, timedelta, timezone
from itertools import product
from types import SimpleNamespace

import pytest

from core.heat_inputs import LOCAL
from core.weather_evidence import point_hash
from services.alert_temperature import forecast_preparation
from services.forecast_revision import resolve_daily
from services.push import dispatch
from services.weather_alerts import current_snapshot
from week_inputs import week


POINT = '116.20,29.27'
NOW = datetime(2026, 8, 27, 23, 10, tzinfo=LOCAL)
ISSUE = NOW - timedelta(minutes=2)
MILD, HOT, COLD = (20, 30), (21, 36), (0, 12)
BOUNDS = ((0, 4), (1, 9), (7, 23), (10, 20), (10, 34), (19, 35), (25, 38), (26, 37), (-2, 40), (10, 10))


def _current(bounds, offset, observed=29):
    return dict(location='都昌县', weather_point_hash=point_hash(POINT), data_source='QWeather',
                is_mock=False, observed_at=NOW.isoformat(), temperature=observed, temperature_unit='°C',
                temperature_range_source='daily', temperature_estimated=False,
                temperature_range_updated_at=(ISSUE + timedelta(minutes=offset)).isoformat(),
                temperature_range_date=NOW.date().isoformat(), temperature_min=bounds[0], temperature_max=bounds[1])


def _batch(*ranges):
    rows, meta = week(at=ISSUE, start=NOW.date())
    for row, (low, high) in zip(rows, (*ranges, *([MILD] * (7 - len(ranges)))), strict=True):
        row.update(temperature_min=low, temperature_max=high, temperature_mean=(low + high) / 2)
    return rows, meta


def _snapshot(warnings):
    return current_snapshot({'zero': not warnings, 'attributions': [], 'messages': warnings},
                            NOW, NOW, NOW + timedelta(minutes=20))


@pytest.fixture
def run(app, db_session, monkeypatch):
    from core.db_models import Pair, User
    app.config.update(DEMO_MODE=False, QWEATHER_CANONICAL_LOCATION=POINT)
    state = SimpleNamespace(weather=None, batch=([], {}), calls=[], messages=[], snapshot=_snapshot([]),
                            now=NOW, pause=timedelta(), count=0)

    def add_recipient():
        state.count += 1
        user = User(username=f'thermal-sample-{state.count}', password_hash='unused', push_enabled=True,
                    wxpusher_uid=f'sample-id-{state.count}')
        db_session.add(user)
        db_session.flush()
        pair = Pair(caregiver_id=user.id, elder_code=f'sample-{state.count}', short_code=f'10000{state.count}',
                    status='active', community_code='都昌县', location_query='地址不应进入任何请求')
        db_session.add(pair)
        db_session.commit()
        return pair

    state.add_recipient = add_recipient
    state.pair = add_recipient()

    def observed(label):
        assert label == '都昌县'
        state.calls.append('weather')
        return state.weather, False

    def forecast(label, days):
        assert label == '都昌县' and days == 7
        state.calls.append('forecast')
        if isinstance(state.batch, Exception):
            raise state.batch
        rows, meta = state.batch
        return rows, False, meta

    def send(uid, *, title, content, url):
        assert uid.startswith('sample-id-') and '地址不应' not in content
        state.messages.append((title, content))
        return {'ok': True}

    def delay():
        state.now += state.pause
        return f'revision-{len(state.messages)}'

    def forbidden(*args, **kwargs):
        pytest.fail('禁止真实网络或消息请求')

    monkeypatch.setattr('requests.sessions.Session.request', forbidden)
    monkeypatch.setattr('services.push.wxpusher.send', forbidden)
    monkeypatch.setattr(dispatch, 'get_warning_snapshot', lambda point: state.snapshot)
    monkeypatch.setattr(dispatch, 'get_weather_with_cache', observed)
    monkeypatch.setattr(dispatch, 'get_qweather_forecast_with_cache', forecast)
    monkeypatch.setattr(dispatch, 'wxpusher_send', send)
    monkeypatch.setattr(dispatch, 'utcnow', lambda: state.now.astimezone(timezone.utc))
    monkeypatch.setattr(dispatch, '_generate_delivery_token', delay)
    return state


@pytest.mark.parametrize('attached, offset, first, expected', [
    (HOT, -1, COLD, '低温'), (HOT, 1, COLD, '高温'), (COLD, 1, HOT, '低温'),
    (COLD, -1, HOT, '高温'), (HOT, -1, MILD, None), (HOT, 0, COLD, None),
    (MILD, 1, COLD, None), (MILD, -1, HOT, '高温'), (MILD, -1, COLD, '低温'),
])
def test_one_read_for_two_recipients_uses_newer_daily_pair(run, attached, offset, first, expected):
    run.add_recipient()
    run.weather, run.batch = _current(attached, offset), _batch(first)
    stats = dispatch.dispatch_alerts()
    assert run.calls == ['weather', 'forecast']
    assert stats['sent'] == len(run.messages) == (2 if expected else 0)
    for title, text in run.messages:
        assert '站内' + expected + '提醒' in title
        assert ('预报最高 36°C' in text) == (expected == '高温')
        assert ('预报最低 0°C' in text) == (expected == '低温')


def test_tied_disagreement_retains_only_observed_threshold(run):
    run.weather, run.batch = _current(COLD, 0, observed=37), _batch(HOT, COLD, HOT)
    assert dispatch.dispatch_alerts()['sent'] == 1
    title, text = run.messages[0]
    assert '高温' in title and '实况 37°C' in text
    assert '预报最高' not in text and '预报最低' not in text and '明天' not in text


def test_forecast_error_keeps_independent_daily_evidence(run):
    run.weather, run.batch = _current(HOT, 0), TimeoutError('连接暂不可用')
    assert dispatch.dispatch_alerts()['sent'] == 1
    assert '预报最高 36°C' in run.messages[0][1]


@pytest.mark.parametrize('expiry', ['batch', 'current', 'midnight'])
def test_waiting_for_consent_cannot_reactivate_discarded_or_expired_version(run, expiry):
    run.pause = timedelta(minutes=50 if expiry == 'midnight' else 1)
    until = (NOW + run.pause).isoformat()
    run.weather = _current(HOT, 1 if expiry == 'current' else -1)
    run.batch = _batch(COLD)
    if expiry == 'current':
        run.weather.update(expires_at=until)
    elif expiry == 'batch':
        run.batch[1].update(fetched_at=NOW.isoformat(), expires_at=until)
    assert dispatch.dispatch_alerts()['deliveries'] == 0 and not run.messages
    assert run.now == NOW + run.pause
    assert run.calls == ['weather', 'forecast']


@pytest.mark.parametrize('offset', [-1, 0])
def test_expired_forecast_does_not_hide_still_valid_independent_observation(run, offset):
    run.pause = timedelta(minutes=1)
    run.weather, run.batch = _current(COLD, offset, observed=38), _batch(HOT)
    run.batch[1].update(fetched_at=NOW.isoformat(), expires_at=(NOW + run.pause).isoformat())
    assert dispatch.dispatch_alerts()['sent'] == 1
    title, text = run.messages[0]
    assert '高温' in title and '实况 38°C' in text and '预报最低' not in text and '预报最高' not in text


@pytest.mark.parametrize('future', ['issued', 'observed', 'fetched'])
def test_future_times_cannot_become_valid_while_queued(run, future):
    later = (NOW + timedelta(seconds=1)).isoformat()
    run.pause = timedelta(minutes=1)
    run.weather, run.batch = _current(HOT, -1), _batch(COLD)
    if future == 'issued':
        run.weather.update(temperature_range_updated_at=later)
    else:
        run.weather.update(temperature=37)
        run.weather[future + '_at'] = later
    assert dispatch.dispatch_alerts()['sent'] == 1
    title, text = run.messages[0]
    assert '低温' in title and '预报最低 0°C' in text
    assert '实况 37°C' not in text and '预报最高 36°C' not in text


def test_superseded_today_still_allows_independent_future_heat(run):
    run.weather, run.batch = _current(MILD, 1), _batch(COLD, (24, 36), (24, 35))
    assert dispatch.dispatch_alerts()['sent'] == 1
    title, text = run.messages[0]
    assert '明后天' in title and '炎热时段' in text and '气温变化较大' not in text


def test_official_first_skips_weather_and_forecast_requests(run):
    run.snapshot = _snapshot([dict(
        id='sample', message_type='alert', supersedes=[], title='大风预警', type='大风', level='蓝色',
        severity='Minor', urgency='Expected', certainty='Unknown', sender='合成气象台',
        text='请核对天气。', instruction='请核对路况。', issued_time=ISSUE.isoformat(),
        start_time=ISSUE.isoformat(), onset_time='', end_time=(NOW + timedelta(hours=1)).isoformat(),
    )])
    assert dispatch.dispatch_alerts()['sent'] == 1 and not run.calls
    assert '大风预警' in run.messages[0][0]


def test_quiet_hours_skip_both_weather_queries(run, db_session):
    from core.db_models import FamilyMember, FamilyMemberProfile
    member = FamilyMember(user_id=run.pair.caregiver_id, name='合成成员')
    db_session.add(member)
    db_session.flush()
    db_session.add(FamilyMemberProfile(member_id=member.id, quiet_hours='22:00-07:00',
                                       alert_enabled=True, privacy_level='family'))
    run.pair.member_id = member.id
    db_session.commit()
    assert dispatch.dispatch_alerts()['skipped_quiet_hours'] == 1 and not run.calls and not run.messages


@pytest.mark.parametrize('a,b,include_today,cold', [
    ((12, 22), (9, 23), True, False), ((10, 22), (12, 23), True, True),
    ((10, 22), (12, 23), False, False), ((12, 26), (10, 18), False, True),
    ((12, 26), (5, 23), False, True),
])
def test_temperature_drop_and_following_minimum_are_paired(a, b, include_today, cold):
    prep = forecast_preparation(*_batch(MILD, a, b), POINT, NOW, include_today=include_today)
    assert bool(prep and prep[0] == 'cold_prep_48h') == cold
    assert bool(prep and '留意低温' in prep[2]) == cold


@pytest.mark.parametrize('changes', [
    {'temperature_range_time_kind': 'retrieved'}, {'temperature_unit': '°F'}, {'location_code': '116.6,29.34'},
    {'fetched_at': ISSUE.isoformat()},
    {'expires_at': NOW.isoformat()}, {'fetched_at': (NOW + timedelta(seconds=1)).isoformat()},
    {'tmax': 37}, {'is_stale': True}, {'success': False}, {'source': 'Open-Meteo'},
])
def test_contradictory_attached_evidence_never_disturbs_valid_batch(changes):
    value = resolve_daily(dict(_current(HOT, 1), **changes), _batch(COLD), POINT, NOW)
    assert value.daily == (0, 12, ISSUE) and not value.conflict and not value.revision


def test_observation_later_than_cache_read_cannot_trigger_an_alert(app):
    app.config['QWEATHER_CANONICAL_LOCATION'] = POINT
    with app.app_context():
        raw = dict(_current(MILD, -1, observed=39), fetched_at=ISSUE.isoformat())
        assert dispatch._threshold_alert(raw, NOW) is None
        raw['fetched_at'] = NOW.isoformat()
        assert dispatch._threshold_alert(raw, NOW)[0] == 'heat_threshold'


def test_two_versions_and_independent_expiry_combinations():
    """10 × 10 组当日范围，3 种版本顺序和 4 种失效搭配。"""
    end = NOW + timedelta(minutes=1)
    for a, b, offset, expire_a, expire_b in product(BOUNDS, BOUNDS, (-1, 0, 1), (True, False), (True, False)):
        raw = _current(a, offset)
        rows, meta = _batch(b)
        if expire_a:
            raw['expires_at'] = end.isoformat()
        if expire_b:
            meta.update(fetched_at=NOW.isoformat(), expires_at=end.isoformat())
        first = resolve_daily(raw, (rows, meta), POINT, NOW)
        final = resolve_daily(raw, (rows, meta), POINT, end, previous=first)
        if offset == 0 and a != b:
            assert first.conflict and final.conflict and first.daily is final.daily is None
        elif a == b:
            assert first.daily[:2] == a and not first.revision
            assert (final.daily is None) == (expire_a and expire_b)
        else:
            chosen, expired = (a, expire_a) if offset > 0 else (b, expire_b)
            assert first.revision and first.daily[:2] == chosen
            assert (final.daily is None) == expired
            if final.daily:
                assert final.daily[:2] == chosen


def test_all_adjacent_drop_combinations():
    """独立按目标日核对 1,000 组三日温度。每组都检查首日可用和已被订正两种情形。"""
    for bounds in product(BOUNDS, repeat=3):
        batch = _batch(*bounds)
        for include in (True, False):
            prep = forecast_preparation(*batch, POINT, NOW, include_today=include)
            seq = bounds if include else bounds[1:]
            expected = any(low <= 5 for low, _ in bounds[1:]) or any(
                before[1] - after[1] >= 8 and after[0] <= 10 for before, after in zip(seq, seq[1:])
            )
            assert bool(prep and prep[0] == 'cold_prep_48h') == expected, (bounds, include)
