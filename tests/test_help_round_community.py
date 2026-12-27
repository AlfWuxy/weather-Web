"""社区页仅在天气可核实时提供时限。撤回天气不撤回求助记录。"""
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from config import DEFAULT_LOCATION
from core.db_models import ForecastCache
from core.heat_inputs import LOCAL
from core.weather_evidence import point_hash
from services.user import community_service as community
from week_inputs import week


NOW = datetime(2026, 8, 27, 9, 30, tzinfo=LOCAL)


@pytest.fixture
def point(app, db_session, monkeypatch):
    app.config.update(DEMO_MODE=False, QWEATHER_CANONICAL_LOCATION=DEFAULT_LOCATION,
                      FORECAST_CACHE_TTL_MINUTES=20)
    state = SimpleNamespace(now=NOW, reads=[], daily=[], raw={
        'location': '都昌县', 'weather_point_hash': point_hash(DEFAULT_LOCATION),
        'is_mock': False, 'temperature_unit': '°C', 'data_source': 'QWeather',
        'observed_at': (NOW - timedelta(minutes=10)).isoformat(), 'temperature': 25,
        'weather_condition': '晴', 'humidity': 50, 'pressure': 1002, 'wind_speed_unit': 'km/h',
        'wind_speed': 7.2, 'temperature_min': 21, 'temperature_max': 36,
        'temperature_range_date': NOW.date().isoformat(), 'temperature_range_source': 'daily',
        'temperature_range_updated_at': (NOW - timedelta(minutes=16)).isoformat(),
        'temperature_estimated': False, 'age': 72, 'has_anticholinergic': True,
    })

    def fail(*args, **kwargs):
        pytest.fail('合成输入不应触发外部请求、定位或推送')

    def public_only(location):
        state.reads.append(location)
        assert location == '都昌县'
        return state.raw, False

    def streak(location, *, today_max, weather_data):
        assert location == '都昌县' and 'age' not in weather_data and 'has_anticholinergic' not in weather_data
        state.daily.append(today_max)
        return None

    for module in ('services.user.community_service', 'services.forecast_batches', 'core.weather',
                   'core.heat_inputs', 'services.heat_action_service'):
        monkeypatch.setattr(module + '.utcnow', lambda: state.now.astimezone(timezone.utc))
    monkeypatch.setattr('requests.sessions.Session.request', fail)
    monkeypatch.setattr('services.location_resolver.resolve_location', fail)
    monkeypatch.setattr('services.push.wxpusher.send', fail)
    monkeypatch.setattr(community, 'get_weather_with_cache', public_only)
    monkeypatch.setattr(community, 'get_consecutive_hot_days', streak)
    return state


def cache(db_session, extremes, *, minute=2):
    rows, meta = week(at=NOW - timedelta(minutes=minute), start=NOW.date())
    lo, hi = extremes
    rows[0].update(temperature_min=lo, temperature_max=hi, temperature_mean=(lo + hi) / 2)
    fetched = NOW - timedelta(minutes=1)
    meta.update(fetched_at=fetched.isoformat(), expires_at=(NOW + timedelta(minutes=3)).isoformat())
    db_session.add(ForecastCache(
        location='qweather-only:都昌县', days=7, is_mock=False,
        fetched_at=fetched.astimezone(timezone.utc), payload=json.dumps({'daily': rows, 'meta': meta}),
    ))
    db_session.commit()


@pytest.mark.parametrize('extremes', [(20, 30), (21, 38), (0, 12)])
def test_community_only_uses_checked_county_revision_and_preserves_observation(point, db_session, extremes):
    cache(db_session, extremes)
    assert community._load_heat_risk('范围外') == ({}, None, None)
    assert point.reads == []
    raw, result, label = community._load_heat_risk('都昌')
    assert point.reads == ['都昌县'] and point.daily == [extremes[1]]
    assert result and label and raw['temperature'] == 25
    assert raw['wind_speed_ms'] == 2
    assert (raw['temperature_min'], raw['temperature_max']) == extremes
    assert raw['_community_window']['until'] == int((NOW + timedelta(minutes=3)).timestamp() * 1000)
    assert community._weather_publication_state(raw, label) == ('QWeather', True)
    assert point.raw['temperature_max'] == 36 and point.raw['age'] == 72


def test_community_conflicting_revisions_do_not_fill_in_a_temperature_range(point, db_session):
    cache(db_session, (0, 12), minute=16)
    raw, result, label = community._load_heat_risk('都昌')
    assert raw['temperature'] == 25 and raw.get('temperature_max') is None
    assert 'age' not in raw and 'has_anticholinergic' not in raw
    assert point.daily == [] and result is None and label is None
    assert not community._weather_publication_state(raw, label)[1]


@pytest.mark.parametrize('invalid', [
    {'temperature_unit': 'F'}, {'is_forecast': True}, {'is_mock': True},
    {'observed_at': (NOW - timedelta(hours=4)).isoformat()},
    {'weather_point_hash': '0' * 64}, {'humidity': None}, {'fetched_at': (NOW + timedelta(seconds=1)).isoformat()},
])
def test_community_revision_cannot_make_bad_observations_usable(point, invalid, db_session):
    point.raw.update(invalid)
    cache(db_session, (20, 30))
    _, result, label = community._load_heat_risk('都昌')
    assert not point.daily and result is None and label is None


@pytest.mark.parametrize('shift', [180, -1, 86400])
def test_community_score_cannot_outlive_the_weather_used(point, db_session, monkeypatch, shift):
    cache(db_session, (20, 30))
    def delayed(*args, **kwargs):
        point.now += timedelta(seconds=shift)
        return {'status': 'ok', 'risk_level': 'low', 'risk_score': 0}
    monkeypatch.setattr(community.HeatActionService, 'calculate_heat_risk', delayed)
    assert community._load_heat_risk('都昌') == ({}, None, None)


@pytest.mark.parametrize('bulk', [True, False])
@pytest.mark.parametrize('shift', [0, 179, 180, -1])
def test_community_cards_retain_open_requests_and_hide_stale_weather(
    app, point, db_session, monkeypatch, bulk, shift,
):
    cache(db_session, (20, 30))
    raw, _, label = community._load_heat_risk('都昌')
    weather = dict(weather_available=True, public_share_ready=True, weather_window=raw['_community_window'],
                   risk_label=label, open_help_count=2, group_message='气象稿', messages={'elder': '气象稿'},
                   message='气象稿', actions=['气象建议'])
    point.now += timedelta(seconds=shift)
    packet = {}
    def capture(file, **context):
        packet.update(context['snapshots'][0] if bulk else context)
        return '复核'
    monkeypatch.setattr(community, 'render_template', capture)
    with app.test_request_context('/community'):
        response = community._render_community_page(
            'community_dashboard.html' if bulk else 'community_detail.html',
            **({'snapshots': [weather]} if bulk else weather),
        )
    assert 'no-store' in response.headers['Cache-Control']
    assert packet['open_help_count'] == 2 and '气象稿' not in packet['neutral_message']
    if 0 <= shift < 180:
        assert packet['public_share_ready'] and packet['weather_window']['now'] == int(point.now.timestamp() * 1000)
        assert packet['group_message'] == '气象稿'
    else:
        assert not packet['public_share_ready'] and packet['weather_window'] is None
        assert not packet['group_message'] and not packet['message'] and not packet['messages'] and not packet['actions']
