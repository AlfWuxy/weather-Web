"""同一县点在家庭页面、首页、长者模式和小程序里的日极值应一致。仅用临时表与合成报文。"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from config import DEFAULT_LOCATION as POINT
from core.heat_inputs import LOCAL, parse_stamp
from core.weather_evidence import point_hash
from week_inputs import week


NOW = datetime(2026, 8, 27, 9, 30, tzinfo=LOCAL)
ISSUE = NOW - timedelta(minutes=2)
MILD, HOT, COLD = (20, 30), (21, 36), (0, 12)


def weather(bounds=HOT, offset=-18, temp=25):
    return dict(location='都昌县', weather_point_hash=point_hash(POINT), data_source='QWeather',
                is_mock=False, observed_at=NOW.isoformat(), temperature=temp, temperature_unit='°C',
                wind_speed=2, wind_speed_unit='m/s', humidity=45, pressure=1000, weather_condition='晴',
                temperature_range_source='daily', temperature_estimated=False,
                temperature_range_updated_at=(ISSUE + timedelta(minutes=offset)).isoformat(),
                temperature_range_date=NOW.date().isoformat(), temperature_min=bounds[0], temperature_max=bounds[1])


def forecast(bounds=MILD, *, end=8):
    rows, meta = week(at=ISSUE, start=NOW.date())
    for item, (lo, hi) in zip(rows, [bounds, MILD, COLD, *([MILD] * 4)], strict=True):
        item.update(temperature_min=lo, temperature_max=hi, temperature_mean=(lo + hi) / 2)
    meta.update(fetched_at=(NOW - timedelta(minutes=1)).isoformat(),
                expires_at=(NOW + timedelta(minutes=end)).isoformat())
    return rows, meta


def cache(db_session, rows, meta, *, stamp=None, mock=False):
    from core.db_models import ForecastCache
    db_session.add(ForecastCache(
        location='qweather-only:都昌县', days=7, is_mock=mock,
        fetched_at=(stamp or parse_stamp(meta['fetched_at'])).astimezone(timezone.utc),
        payload=json.dumps(dict(daily=rows, meta=meta)),
    ))
    db_session.commit()


@pytest.fixture
def case(app, db_session, monkeypatch):
    from blueprints import mp_api
    from core.db_models import Pair, User
    from services import family_revision, warning_service
    from services.user import caregiver_service as care, dashboard_service as board

    app.config.update(DEMO_MODE=False, QWEATHER_CANONICAL_LOCATION=POINT, FORECAST_CACHE_TTL_MINUTES=20,
                      FEATURE_ELDER_MODE=True)
    user = User(username='county-revision-fixture', role='caregiver', password_hash='unused', community='都昌县')
    db_session.add(user)
    db_session.flush()
    pairs = []
    for i, name in enumerate(('都昌县', '都昌', warning_service.FAMILY_NO_REFERENCE)):
        pair = Pair(caregiver_id=user.id, community_code=name, location_query='不应传出的备注' if i < 2 else name,
                    short_code=f'qa-cc{i}', elder_code=f'qa-family-{i}', status='active', is_test=True)
        db_session.add(pair)
        pairs.append(pair)
    db_session.commit()
    state = SimpleNamespace(now=NOW, raw=weather(), batch=forecast(), calls=[], user=user, pairs=pairs,
                            warning_wait=0)

    def fail(*a, **k):
        pytest.fail('不应访问外部接口或家庭私人地址')

    def current(location):
        assert location in (POINT, '都昌县')
        state.calls.append('current')
        if isinstance(state.raw, Exception):
            raise state.raw
        return state.raw, True

    def daily(location, days):
        assert location == '都昌县' and days == 7
        state.calls.append('forecast')
        return state.batch[0], True, state.batch[1]

    def warning(*_):
        state.calls.append('warning')
        state.now += timedelta(minutes=state.warning_wait)
        return warning_service.unavailable_snapshot()

    original_cache = family_revision.cached_week

    def read_cache(point, now):
        state.calls.append('cache')
        return original_cache(point, now)

    def count(location, *, today_max, weather_data):
        state.calls.append(('count', today_max))
        assert today_max == weather_data['temperature_max']
        return 0

    for module in ('blueprints.mp_api', 'services.forecast_batches', 'services.heat_action_service',
                   'services.weather_service', 'services.user.caregiver_service', 'services.user.dashboard_service',
                   'core.weather', 'core.heat_inputs'):
        monkeypatch.setattr(module + '.utcnow', lambda: state.now.astimezone(timezone.utc))
    for module in ('core.weather', 'services.user.caregiver_service', 'services.user.dashboard_service',
                   'services.forecast_service'):
        monkeypatch.setattr(module + '.today_local', lambda: state.now.astimezone(LOCAL).date())
    monkeypatch.setattr('requests.sessions.Session.request', fail)
    monkeypatch.setattr('services.location_resolver.resolve_location', fail)
    monkeypatch.setattr('services.push.wxpusher.send', fail)
    monkeypatch.setattr(board, '_dashboard_official_alerts', warning)
    monkeypatch.setattr(board, 'get_qweather_forecast_with_cache', daily)
    monkeypatch.setattr(board, 'get_openmeteo_forecast_with_cache', fail)
    monkeypatch.setattr(care, '_build_pair_action_link', lambda _: '/action/check')
    monkeypatch.setattr(mp_api, 'get_warning_snapshot', warning)
    for module in (board, care, mp_api):
        monkeypatch.setattr(module, 'get_weather_with_cache', current)
    for module in (board, care):
        monkeypatch.setattr(module, 'get_consecutive_hot_days', count)
    for module in (mp_api, family_revision):
        monkeypatch.setattr(module, 'cached_week', read_cache)
    return state


def cards(app, case):
    from flask_login import login_user
    from services.user import caregiver_service as care
    with app.test_request_context('/pairs'):
        login_user(case.user)
        result = care._build_pair_management_context()
        lookup = {r['pair'].id: r for r in result['pair_cards']}
        return [lookup[p.id] for p in case.pairs]


def dashboard(app, case, monkeypatch, elder=False):
    from flask_login import login_user
    from services.user import dashboard_service as board
    monkeypatch.setattr(board, 'render_template', lambda name, **values: values)
    if elder:
        # 三户并存时先从大字页取得可选标记。未选时不得读取照护人的县点天气。
        with app.test_request_context('/elder-mode'):
            login_user(case.user)
            unselected = board.elder_dashboard()
        assert unselected['elder_pair'] is None and unselected['weather'] is None
        assert not unselected['checkin_actions'] and not unselected['weather_notices'] and not case.calls
        ref, _ = unselected['elder_choices'][0]
        with app.test_request_context('/elder-mode', query_string={'care': ref}):
            login_user(case.user)
            chosen = board.elder_dashboard()
        assert chosen['elder_pair'].id == case.pairs[0].id
        return chosen
    with app.test_request_context('/dashboard'):
        login_user(case.user)
        return board.user_dashboard()


@pytest.mark.parametrize('prior, offset, first, expected', [
    (HOT, -18, MILD, MILD), (MILD, -18, HOT, HOT), (HOT, -18, COLD, COLD),
    (COLD, 1, HOT, COLD), (MILD, 1, HOT, MILD), (COLD, 0, HOT, None), (HOT, 0, HOT, HOT),
])
def test_compare_newer_same_and_conflicting_versions(app, case, db_session, monkeypatch, prior, offset, first, expected):
    from blueprints import mp_api
    case.raw, case.batch = weather(prior, offset), forecast(first)
    original = deepcopy((case.raw, case.batch))
    cache(db_session, *case.batch)
    summary = mp_api._daily_summary(mp_api._read_daily(POINT), POINT, NOW)
    assert case.calls == ['current', 'cache']
    assert summary['weather_available'] == bool(expected)
    assert summary['triggers'] == (['heat'] if expected == HOT else ['cold'] if expected == COLD else [])
    if expected:
        assert (summary['temperature_min'], summary['temperature_max']) == expected
    case.calls.clear()
    a, b, denied = cards(app, case)
    assert case.calls == ['current', 'cache'] + ([('count', expected[1])] if expected else [])
    for item in (a, b):
        assert item['weather_available'] == item['weather_share_available'] == bool(expected)
        assert (item['temperature_min'], item['temperature_max']) == (expected or (None, None))
        assert bool(item['heat_notice']) == (expected == HOT)
        assert bool(item['cold_notice']) == (expected == COLD)
        assert ('今日预报最高 36°C' in item['reminder_message']) == (expected == HOT)
        assert ('今日预报最低 0°C' in item['reminder_message']) == (expected == COLD)
    assert denied['weather_window'] is None and denied['temperature_min'] is None and not denied['cold_notice']
    for elder in (False, True):
        case.calls.clear()
        view = dashboard(app, case, monkeypatch, elder)
        assert case.calls == ['current', 'forecast', 'warning'] + ([('count', expected[1])] if expected else [])
        assert (view['weather'].temperature_min, view['weather'].temperature_max) == (expected or (None, None))
        assert [n['kind'] for n in view['weather_notices']] == (
            ['高温'] if expected == HOT else ['低温'] if expected == COLD else [])
        if not elder:
            days = view['forecast_days']
            assert len(days) == 7 and days[2]['signals'] and days[2]['risk_available']
            if expected != first:
                assert not days[0]['signals'] and not days[0]['risk_available'] and days[0]['temp_high'] == '—'
                assert not days[1]['risk_available']
                assert '08/27' not in str(view['role_action_cards'])
    assert original == (case.raw, case.batch)


@pytest.mark.parametrize('prior, first, offset, waiting', [
    (HOT, MILD, -18, 1), (MILD, HOT, -18, 1), (COLD, HOT, 1, 1), (HOT, COLD, 0, 1),
    (HOT, COLD, -18, 870),
])
def test_delayed_warning_never_reactivates_replaced_range(app, case, monkeypatch, prior, first, offset, waiting):
    case.raw, case.batch = weather(prior, offset, temp=37), forecast(first, end=1 if offset <= 0 else 8)
    if offset > 0:
        case.raw.update(expires_at=(NOW + timedelta(minutes=1)).isoformat())
    case.warning_wait = waiting
    view = dashboard(app, case, monkeypatch)
    assert not view['heat_action_weather_ready']
    if waiting == 1:
        notices = view['weather_notices']
        assert len(notices) == (0 if offset > 0 else 1)
        if notices:
            assert '37°C' in notices[0]['text'] and '今日预报' not in notices[0]['text']
        if offset > 0:
            assert not view['forecast_days'][0]['signals']
            assert not view['forecast_days'][1]['risk_available']
    else:
        assert not view['forecast_days'] and not view['weather_notices']


@pytest.mark.parametrize('issue', ['stale', 'future', 'mismatch', 'county', 'mock', 'wrong', 'unit', 'torn',
                                  'date', 'hourly', 'abnormally_long', 'tomorrow_on_today'])
def test_cached_revision_must_be_bound_and_complete(case, db_session, issue):
    from services.family_revision import family_weather

    rows, meta = forecast(COLD)
    stamp = NOW - timedelta(minutes=1)
    if issue == 'stale':
        meta['expires_at'] = NOW.isoformat()
    elif issue == 'future':
        stamp = NOW + timedelta(seconds=1)
        meta['fetched_at'] = stamp.isoformat()
    elif issue == 'mismatch':
        stamp = NOW
    elif issue == 'county':
        meta.update(location='另一个县')
    elif issue == 'wrong':
        rows[0]['forecast_point_hash'] = '0' * 64
    elif issue == 'unit':
        rows[5]['temperature_unit'] = '°F'
    elif issue == 'torn':
        rows.pop()
    elif issue == 'date':
        rows[2]['date'] = rows[3]['date']
    elif issue == 'hourly':
        rows[2]['update_time_kind'] = 'retrieved'
    elif issue == 'abnormally_long':
        meta['expires_at'] = (NOW + timedelta(days=30)).isoformat()
    elif issue == 'tomorrow_on_today':
        meta['reference_code'] = 'cailing'
    cache(db_session, rows, meta, stamp=stamp, mock=issue == 'mock')
    kept = family_weather(case.raw, NOW)
    assert (kept['temperature_min'], kept['temperature_max']) == HOT


def test_partial_notices_retain_source_and_do_not_claim_shareable_risk(app, case, db_session):
    case.raw, case.batch = TimeoutError('模拟实况缺失'), forecast((-2, 36), end=3)
    cache(db_session, *case.batch)
    first, second, denied = cards(app, case)
    for card in (first, second):
        assert 'QWeather' in card['heat_notice'] and '36°C' in card['heat_notice']
        assert 'QWeather' in card['cold_notice'] and '-2°C' in card['cold_notice']
        assert not card['weather_available'] and not card['weather_share_available']
        assert card['weather_window']['until'] == int((NOW + timedelta(minutes=3)).timestamp() * 1000)
        assert '36°C' not in card['reminder_message'] and '点这里告诉我' in card['reminder_message']
    assert not denied['heat_notice'] and not denied['weather_window']


def test_tie_keeps_independent_observed_temperature_and_wind(app, case, db_session):
    case.raw, case.batch = dict(weather(HOT, 0, temp=37), wind_speed=11), forecast(COLD)
    cache(db_session, *case.batch)
    first = cards(app, case)[0]
    assert '37°C' in first['heat_notice'] and '11.0 m/s' in first['wind_notice']
    assert '今日预报' not in first['alert_label']
    assert not first['cold_notice'] and not first['weather_available']


def test_opt_out_never_reads_either_table_or_weather_channel(app, client, case, db_session):
    from core.usage import create_api_token
    from services.warning_service import FAMILY_NO_REFERENCE

    for pair in case.pairs:
        pair.community_code = pair.location_query = FAMILY_NO_REFERENCE
    db_session.commit()
    assert all(not item['weather_window'] for item in cards(app, case))
    headers = {'Authorization': f'Bearer {create_api_token(case.user.id)}'}
    elders = client.get('/mp/api/v1/elders?view=summary', headers=headers).get_json()['data']
    assert elders and all(not member['today']['weather_available'] for member in elders)
    detail = client.get(f'/mp/api/v1/alerts?pair_id={case.pairs[0].id}&snapshot=v1', headers=headers)
    assert not detail.get_json()['data']['weather']['weather_available']
    assert not case.calls


@pytest.mark.parametrize('offset, waiting, high, end', [(-1, 0, 30, 2), (-1, 2, None, None),
                                                       (1, 0, 36, 1), (1, 1, None, None), (0, 0, None, None)])
def test_mp_detail_and_list_use_earlier_deadline(case, client, db_session, offset, waiting, high, end):
    from core.db_models import WeatherCache
    from core.usage import create_api_token

    case.raw = dict(weather(HOT, offset), expires_at=(NOW + timedelta(minutes=1)).isoformat())
    db_session.add(WeatherCache(location='都昌县', is_mock=False, fetched_at=NOW.astimezone(timezone.utc),
                                payload=json.dumps(case.raw)))
    cache(db_session, *forecast(MILD, end=2))
    headers = {'Authorization': f'Bearer {create_api_token(case.user.id)}'}
    case.warning_wait = waiting
    path = f'/mp/api/v1/alerts?pair_id={case.pairs[0].id}&snapshot=v1'
    detail = client.get(path, headers=headers).get_json()['data']['weather']
    assert detail['temperature_max'] == high
    assert case.calls == ['cache', 'warning']
    if not waiting:
        result = client.get('/mp/api/v1/elders?view=summary', headers=headers).get_json()
        rows = {r['pair_id']: r['today'] for r in result['data']}
        assert rows[case.pairs[0].id] == rows[case.pairs[1].id] == detail
        assert not rows[case.pairs[2].id]['weather_available']
        assert '不应传出' not in str(result) and POINT not in str(result)
        assert case.calls == ['cache', 'warning', 'current', 'cache']
    if end is None:
        assert not detail['weather_available'] and not detail['expires_at']
    else:
        assert parse_stamp(detail['expires_at']) == NOW + timedelta(minutes=end)


def test_mp_no_week_caps_time_to_earlier_upstream_expiry():
    from blueprints.mp_api import _daily_summary
    end = NOW + timedelta(minutes=1)
    item = dict(weather(HOT, 0), expires_at=end.isoformat())
    result = _daily_summary(item, POINT, NOW)
    assert parse_stamp(result['expires_at']) == end
    assert not _daily_summary(item, POINT, end)['weather_available']


@pytest.mark.parametrize('seconds', [-1, 20, 60])
def test_late_cards_do_not_extend_weather_or_reuse_a_share_message(case, db_session, app, monkeypatch, seconds):
    case.raw = weather(MILD)
    cache(db_session, *forecast(HOT, end=1))

    def slow_link(pair):
        case.now = NOW + timedelta(seconds=seconds)
        return '/action/check'

    monkeypatch.setattr('services.user.caregiver_service._build_pair_action_link', slow_link)
    a, b, denied = cards(app, case)
    assert denied['weather_window'] is None and denied['neutral_message'] == denied['reminder_message']
    for item in (a, b):
        if seconds == 20:
            assert item['weather_window']['now'] == int(case.now.timestamp() * 1000)
            assert item['weather_window']['until'] == int((NOW + timedelta(minutes=1)).timestamp() * 1000)
            assert '8月27日 09:31' in item['reminder_message'] and '36°C' in item['reminder_message']
        else:
            assert item['weather_window'] is None and not item['weather_available']
            assert not item['weather_share_available'] and not item['heat_notice'] and not item['heat_result']
            assert item['reminder_message'] == item['neutral_message']
            assert '36°C' not in item['reminder_message'] and '/action/check' in item['reminder_message']


def test_revision_cannot_predate_its_issue_or_revive_early_observation(case, db_session):
    from services.alert_temperature import verified_daily
    from services.family_revision import family_weather

    original = (NOW - timedelta(minutes=10)).isoformat()
    earlier = dict(weather(HOT), fetched_at=original, observed_at=NOW.isoformat())
    cache(db_session, *case.batch)
    result = family_weather(earlier, NOW)
    assert result['observed_at'] is None and result['observation_fetched_at'] == original
    assert parse_stamp(result['fetched_at']) == NOW - timedelta(minutes=1)
    assert verified_daily(result, POINT, NOW) == (*MILD, ISSUE)


def test_revision_deadline_clock_rollback_and_exact_two_hour_boundary():
    from services.family_revision import DailyReview, weather_expiry

    review = DailyReview(weather(), forecast(), POINT, NOW)
    assert review.at(NOW).daily[:2] == MILD
    assert review.at(NOW - timedelta(microseconds=1)).daily is None
    old = dict(weather(), observed_at=(NOW - timedelta(hours=2)).isoformat())
    assert weather_expiry(old, NOW) == NOW
