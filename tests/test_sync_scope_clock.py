"""合成家庭、临时数据库和固定时钟下的县级日同步边界。"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from core.constants import DEFAULT_CITY_LABEL
from core.db_models import CommunityDaily, DailyStatus, FamilyMember, Pair, User, WeatherData
from core.heat_inputs import LOCAL
from core.weather_evidence import point_hash
from services.warning_service import FAMILY_NO_REFERENCE, FAMILY_REFERENCES


# 上海刚过午夜，实况和今天的日预报起报时间都可以在前一个 UTC 日。
NOW = datetime.fromisoformat('2026-07-12T16:05:00+00:00')
DAY = NOW.astimezone(LOCAL).date()
COUNTY, TOWN = FAMILY_REFERENCES[:2]


@pytest.fixture
def sync(app, db_session, monkeypatch):
    from core import heat_inputs, weather
    from services import heat_action_service, weather_service
    from services.pipelines import sync_weather_data as pipeline

    monkeypatch.setattr(pipeline, 'app', app)
    point = app.config.get('QWEATHER_CANONICAL_LOCATION') or app.config['DEFAULT_LOCATION']
    state = SimpleNamespace(
        pipeline=pipeline, calls=[], streaks=[], now=NOW, on_fetch=None,
        payload=dict(
            data_source='QWeather', observed_at=(NOW - timedelta(minutes=2)).isoformat(),
            temperature=32, humidity=65, pressure=1005, weather_condition='晴',
            wind_speed=7.2, wind_speed_unit='km/h', wind_speed_ms=2,
            weather_point_hash=point_hash(point), location=DEFAULT_CITY_LABEL,
            temperature_range_source='daily', temperature_range_date=DAY.isoformat(),
            temperature_range_updated_at=(NOW - timedelta(hours=1)).isoformat(),
            temperature_range_time_kind='provider', temperature_estimated=False,
            temperature_max=37, temperature_min=27, temperature_unit='°C',
        ),
    )
    for module in (pipeline, heat_inputs, weather, heat_action_service, weather_service):
        monkeypatch.setattr(module, 'utcnow', lambda: state.now)
    monkeypatch.setattr(pipeline, 'today_local', lambda: state.now.astimezone(LOCAL).date())

    def fetch(_service, location):
        state.calls.append(location)
        if state.on_fetch:
            state.on_fetch()
        return dict(state.payload)

    def streak(location, **kwargs):
        state.streaks.append(location)
        assert kwargs['target_date'] == DAY
        return 1

    monkeypatch.setattr(weather_service.WeatherService, 'get_current_weather', fetch)
    monkeypatch.setattr(pipeline, 'get_consecutive_hot_days', streak)
    owner = User(username='synthetic-owner', password_hash='disabled', role='caregiver')
    db_session.add(owner)
    db_session.flush()
    state.owner = owner
    count = 0

    def pair(**fields):
        nonlocal count
        count += 1
        values = dict(
            caregiver_id=owner.id, community_code=COUNTY, location_query=COUNTY,
            elder_code=f'synthetic-{count}', short_code=f'{count:08d}', status='active',
        )
        item = Pair(**{**values, **fields})
        db_session.add(item)
        db_session.flush()
        return item.id

    state.pair = pair
    return state


def _empty():
    assert WeatherData.query.count() == 0
    assert DailyStatus.query.count() == 0
    assert CommunityDaily.query.count() == 0


@pytest.mark.parametrize('value', [
    DAY - timedelta(days=1), (DAY + timedelta(days=1)).isoformat(), '', '2026-02-31',
    '20260713', '2026-07-13T00:05:00', False,
])
def test_today_only_before_fetch(sync, db_session, value):
    sync.pair()
    db_session.commit()
    for method in (sync.pipeline.sync_daily_weather, sync.pipeline.sync_action_daily):
        result = method(target_date=value, overwrite=True)
        assert result['skipped'] and not result['updated']
        assert result['reason'] in ('invalid_target_date', 'target_date_not_today')
    assert not sync.calls
    _empty()


def test_no_unverified_or_test_family_triggers_weather(sync, db_session):
    other = User(username=' QA_fixture', password_hash='disabled')
    db_session.add(other)
    db_session.flush()
    member = FamilyMember(user_id=other.id, name='合成成员')
    db_session.add(member)
    db_session.flush()
    sync.pair(community_code=FAMILY_NO_REFERENCE, location_query=FAMILY_NO_REFERENCE)
    sync.pair(community_code=DEFAULT_CITY_LABEL, location_query=FAMILY_NO_REFERENCE)
    sync.pair(location_query=TOWN)
    sync.pair(location_query=None)
    sync.pair(community_code='其他村庄', location_query='其他村庄')
    sync.pair(status='inactive')
    sync.pair(member_id=member.id)
    sync.pair(is_test=True)
    sync.pair(elder_code=' qA_synthetic')
    sync.pair(caregiver_id=other.id)
    sync.pair(community_code=DEFAULT_CITY_LABEL, location_query=' Qa_query')
    db_session.commit()
    result = sync.pipeline.sync_action_daily()
    assert result['skipped'] and not result['communities']
    assert not result['skipped_communities']
    for invalid in (FAMILY_NO_REFERENCE, '其他村庄', '未核实地点', ''):
        assert sync.pipeline.sync_daily_weather(location=invalid)['skipped']
    assert not sync.calls
    _empty()


def test_authorized_members_share_one_county_request_and_keep_separate_counts(sync, db_session):
    member = FamilyMember(user_id=sync.owner.id, name='合成成员')
    db_session.add(member)
    db_session.flush()
    eligible = {
        sync.pair(member_id=member.id),
        sync.pair(community_code=TOWN, location_query=TOWN),
        sync.pair(community_code=DEFAULT_CITY_LABEL, location_query='家庭备注仅供站内'),
    }
    sync.pair(location_query=FAMILY_NO_REFERENCE)
    sync.pair(is_test=True)
    sync.pair(community_code=DEFAULT_CITY_LABEL, location_query='QA_block')
    db_session.commit()
    result = sync.pipeline.sync_action_daily(target_date=NOW)
    assert result['updated'] == result['processed_communities'] == 3
    assert result['date'] == DAY and '家庭备注' not in repr(result)
    assert sync.calls == sync.streaks == [DEFAULT_CITY_LABEL]
    assert WeatherData.query.one().date == DAY
    assert {row.pair_id for row in DailyStatus.query.all()} == eligible
    assert {row.community_code: row.total_people for row in CommunityDaily.query.all()} == {
        COUNTY: 1, TOWN: 1, DEFAULT_CITY_LABEL: 1,
    }
    assert sync.pipeline.sync_action_daily(community_code=TOWN)['updated'] == 0
    assert sync.pipeline.sync_action_daily(community_code=TOWN, overwrite=True)['updated'] == 1
    assert DailyStatus.query.count() == 3


@pytest.mark.parametrize('changed', [
    dict(location_query=FAMILY_NO_REFERENCE), dict(status='inactive'), dict(is_test=True),
    dict(community_code=TOWN, location_query=TOWN),
])
def test_changed_during_fetch_is_not_written(sync, db_session, changed):
    pair_id = sync.pair()
    db_session.commit()

    def change():
        Pair.query.filter_by(id=pair_id).update(changed)
        db_session.commit()

    sync.on_fetch = change
    result = sync.pipeline.sync_action_daily(overwrite=True)
    assert result['reason'] == 'family_scope_changed'
    assert sync.calls == [DEFAULT_CITY_LABEL]
    _empty()


def test_previously_recorded_help_is_never_transferred(sync, db_session):
    pid = sync.pair()
    db_session.add(DailyStatus(pair_id=pid, status_date=DAY, community_code=TOWN,
                               risk_level='极高', confirmed_at=NOW, help_flag=True))
    db_session.commit()
    assert not sync.pipeline.sync_action_daily(overwrite=True)['updated']
    row = DailyStatus.query.one()
    assert row.community_code == TOWN and row.risk_level == '极高'
    assert row.confirmed_at and row.help_flag
    assert not sync.calls and not CommunityDaily.query.count()


@pytest.mark.parametrize('patch', [
    {'observed_at': None}, {'observed_at': '2026-07-13T00:02:00'},
    {'observed_at': NOW - timedelta(minutes=6)}, {'observed_at': NOW + timedelta(seconds=1)},
    {'temperature_range_date': '2026-07-12'}, {'temperature_range_source': 'hourly'},
    {'temperature_estimated': None}, {'weather_location': '其他地点'},
    {'temperature_range_updated_at': None}, {'temperature_range_time_kind': 'retrieved'},
    {'temperature_range_updated_at': NOW - timedelta(hours=13)},
    {'temperature_range_updated_at': NOW + timedelta(seconds=1)},
    {'weather_point_hash': None}, {'weather_point_hash': 'earlier-point'},
    {'forecast_point_hash': 'different-point'}, {'location': '未核实地点'},
    {'expires_at': NOW}, {'fetched_at': NOW + timedelta(seconds=1)},
    {'humidity': True}, {'temperature_max': float('nan')}, {'is_forecast': True},
    {'source': 'Open-Meteo'}, {'is_demo': True}, {'temperature_estimated': True},
])
def test_missing_stale_or_conflicting_evidence_blocks_both_paths(sync, db_session, patch):
    sync.pair()
    db_session.commit()
    sync.payload.update(patch)
    assert sync.pipeline.sync_daily_weather()['skipped']
    assert sync.pipeline.sync_action_daily()['skipped']
    assert not sync.streaks
    _empty()


@pytest.mark.parametrize('action', [True, False])
def test_rollover_after_validation_cancels_the_entire_write(sync, db_session, monkeypatch, action):
    sync.pair()
    db_session.commit()
    original = sync.pipeline._apply_trusted_weather

    def rollover(*args):
        original(*args)
        sync.now += timedelta(days=1)

    monkeypatch.setattr(sync.pipeline, '_apply_trusted_weather', rollover)
    method = sync.pipeline.sync_action_daily if action else sync.pipeline.sync_daily_weather
    assert method()['skipped']
    _empty()


def test_stale_air_is_cleared_and_older_weather_cannot_replace_a_newer_row(sync, db_session):
    sync.pair()
    db_session.commit()
    sync.payload.update(aqi=123, pm25=50, aqi_standard='cn-mee', air_quality_available=True,
                        air_observed_at=NOW - timedelta(hours=4))
    assert sync.pipeline.sync_daily_weather(target_date=DAY.isoformat())['updated']
    row = WeatherData.query.one()
    assert not row.air_quality_available and row.air_observed_at is row.aqi is row.pm25 is None
    sync.payload.update(temperature=30, observed_at=NOW - timedelta(minutes=3))
    for method in (sync.pipeline.sync_daily_weather, sync.pipeline.sync_action_daily):
        assert method(overwrite=True)['reason'] == 'newer_observation_exists'
    db_session.expire_all()
    assert WeatherData.query.one().temperature == 32
    assert DailyStatus.query.count() == CommunityDaily.query.count() == 0


def test_unavailable_risk_is_never_reported_as_low(sync, db_session, monkeypatch):
    sync.pair()
    db_session.commit()
    monkeypatch.setattr(sync.pipeline.HeatActionService, 'calculate_heat_risk',
                        lambda *a, **kw: dict(status='unavailable', risk_level='unavailable'))
    assert sync.pipeline.sync_action_daily()['reason'] == 'heat_risk_unavailable'
    _empty()


def test_aggregation_error_does_not_leave_orphaned_rows(sync, db_session, monkeypatch):
    sync.pair()
    db_session.commit()

    def fail(*args):
        raise RuntimeError('合成测试中断')

    monkeypatch.setattr(sync.pipeline, 'fill_community_daily_action_columns', fail)
    with pytest.raises(RuntimeError, match='合成测试中断'):
        sync.pipeline.sync_action_daily()
    _empty()


def test_cli_yesterday_never_relabels_live_weather(sync, db_session, monkeypatch, capsys):
    sync.pair()
    db_session.commit()
    monkeypatch.setattr(sync.pipeline.sys, 'argv', [
        'sync_weather_data.py', '--daily', '--action-daily', '--overwrite',
        '--date', (DAY - timedelta(days=1)).isoformat(),
    ])
    sync.pipeline.main()
    assert capsys.readouterr().out.count('target_date_not_today') == 2
    assert not sync.calls
    _empty()


def test_same_community_with_partial_withdrawal(sync, db_session):
    staying, leaving = sync.pair(), sync.pair()
    db_session.commit()

    def withdraw():
        Pair.query.filter_by(id=leaving).update(dict(location_query=FAMILY_NO_REFERENCE))
        db_session.commit()

    sync.on_fetch = withdraw
    result = sync.pipeline.sync_action_daily()
    assert result['updated'] == 1 and result['reason'] == 'some_families_skipped'
    assert DailyStatus.query.one().pair_id == staying
    assert CommunityDaily.query.one().total_people == 1


def test_forecast_expiring_while_aggregating_rolls_back_all_three_tables(sync, db_session, monkeypatch):
    sync.pair()
    db_session.commit()
    sync.payload['temperature_range_updated_at'] = NOW - timedelta(hours=12)
    aggregate = sync.pipeline.fill_community_daily_action_columns

    def expire(*args):
        aggregate(*args)
        sync.now += timedelta(seconds=1)

    monkeypatch.setattr(sync.pipeline, 'fill_community_daily_action_columns', expire)
    assert sync.pipeline.sync_action_daily()['skipped']
    _empty()
