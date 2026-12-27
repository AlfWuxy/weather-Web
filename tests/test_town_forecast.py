"""乡镇预报跨层核对。仅在进程内构造公开点的测试报文。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from core.heat_inputs import LOCAL
from core.hourly_reference_points import POINTS
from core.time_utils import today_local, utcnow
from services import town_forecast as town
from week_inputs import week

AT = datetime(2026, 7, 28, 23, 50, tzinfo=LOCAL)


def product(code, at=AT):
    rows, meta = week('Open-Meteo', code=code, at=at, start=at.astimezone(LOCAL).date())
    return dict(daily=rows, meta=meta, success=True)


@pytest.fixture
def feed(monkeypatch):
    state = SimpleNamespace(at=AT, second=0, calls=[], response=product)
    def fetch(city, *, days, reference_code):
        assert reference_code in POINTS and city == POINTS[reference_code].name and days == 7
        state.calls.append((reference_code, city))
        return state.response(reference_code, state.at)

    monkeypatch.setattr(town, 'get_weather_fetcher',
                        lambda: SimpleNamespace(get_openmeteo_daily_forecast=fetch))
    monkeypatch.setattr(town, 'utcnow', lambda: state.at)
    monkeypatch.setattr(town, 'monotonic', lambda: state.second)
    monkeypatch.setattr(town, 'is_demo_mode', lambda: False)
    return state


def test_all_24_town_centres_are_isolated_and_never_send_names_from_requests(app, feed):
    with app.app_context():
        assert len(POINTS) == 24
        digests = set()
        for code, ref in POINTS.items():
            assert town.resolve_week_scope(code) == town.resolve_week_scope(city=ref.name) == code
            rows, meta = town.town_week(code)
            assert meta['from_cache'] is False and meta['reference_code'] == code
            assert meta['location'] == ref.name and meta['location_code'] == f'{ref.lon},{ref.lat}'
            assert all(row['forecast_point_hash'] == meta['forecast_point_hash'] for row in rows)
            digests.add(meta['forecast_point_hash'])
            rows[0].clear()
            meta['location'] = 'unexpected'
        assert len(digests) == len(POINTS)
        for code in reversed(POINTS):
            rows, meta = town.town_week(code)
            assert meta['from_cache'] and town.valid_town_week(code, rows, meta, feed.at)
        assert len(feed.calls) == len(POINTS)


@pytest.mark.parametrize('code', [None, '', 0, 1, False, [], {}, 'county', 'Duchang',
                                  ' 中馆镇 ', 'zhouxi ', '116.20,29.27', 'unknown'])
def test_no_point_substitution_or_arbitrary_coordinates(app, feed, code):
    with app.app_context():
        assert town.town_week(code) == ([], {}) and feed.calls == []
        if code is not None and code != 'county':
            with pytest.raises(ValueError):
                town.resolve_week_scope(point=code)


@pytest.mark.parametrize('change', [
    lambda x: x.update(success=1),
    lambda x: x['daily'].pop(),
    lambda x: x['daily'].reverse(),
    lambda x: x['meta'].pop('reference_code'),
    lambda x: x['meta'].update(reference_code='duchang'),
    lambda x: x['meta'].update(location=POINTS['duchang'].name),
    lambda x: x['meta'].update(negative_cache=True),
    lambda x: x['meta'].update(fetched_at=AT.isoformat()),
    lambda x: x['meta'].update(expires_at=(AT + timedelta(days=1)).isoformat()),
    lambda x: x['meta'].update(update_time=(AT - timedelta(minutes=20)).isoformat()),
    lambda x: x['daily'][1].update(forecast_point_hash='f' * 64),
    lambda x: x['daily'][1].update(grid_latitude=0),
    lambda x: x['daily'][1].update(grid_longitude=x['daily'][1]['grid_longitude'] + .0001),
    lambda x: x['daily'][1].update(is_mock=True),
    lambda x: x['daily'][1].update(temperature_ensemble_p50=30),
])
def test_mismatched_product_backoff_blocks_only_its_point(app, feed, change):
    bad = product('zhouxi')
    change(bad)
    feed.response = lambda *_: deepcopy(bad)
    with app.app_context():
        assert town.town_week('zhouxi') == ([], {})
        feed.response = product
        feed.second += 59
        assert not town.town_week('zhouxi')[0]
        assert town.town_week('duchang')[0] and len(feed.calls) == 2
        feed.second += 1
        assert town.town_week('zhouxi')[0] and len(feed.calls) == 3


def test_clock_rollover_expires_early_and_ttl_never_slides(app, feed):
    with app.app_context():
        days, _ = town.town_week('zhouxi')
        assert days[0]['date'] == AT.date().isoformat()
        feed.at += timedelta(minutes=9)
        assert town.town_week('zhouxi')[1]['from_cache']
        feed.at += timedelta(minutes=1)
        days, meta = town.town_week('zhouxi')
        assert days[0]['date'] == feed.at.date().isoformat() and not meta['from_cache']
        feed.at += timedelta(minutes=19, seconds=59)
        assert town.town_week('zhouxi')[1]['from_cache']
        feed.at += timedelta(seconds=1)
        feed.response = lambda *_: None
        assert town.town_week('zhouxi') == ([], {}) and len(feed.calls) == 3


def test_parallel_readers_fetch_only_once_per_point(app, feed):
    def lookup(code):
        with app.app_context():
            return town.town_week(code)[1]['reference_code']
    codes = ['zhouxi', 'duchang'] * 20
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(lookup, codes)) == codes
    assert len(feed.calls) == 2


def test_demo_mode_never_returns_prior_cache_or_public_api(app, feed, monkeypatch):
    with app.app_context():
        assert town.town_week('zhouxi')[0]
        monkeypatch.setattr(town, 'is_demo_mode', lambda: True)
        assert town.town_week('zhouxi') == ([], {})
        assert len(feed.calls) == 1


@pytest.mark.parametrize('path', ['/api/v1/forecast/7day', '/api/forecast/7day'])
def test_town_api_cannot_revert_to_county_or_community(path, authenticated_client, feed, monkeypatch):
    feed.at = utcnow() - timedelta(seconds=5)
    for name in ('get_weather_with_cache', 'get_qweather_forecast_with_cache',
                 'get_openmeteo_forecast_with_cache'):
        monkeypatch.setattr('services.api_service.' + name,
                            lambda *a, **k: pytest.fail('不得换点或使用实况'))
    with authenticated_client.session_transaction() as session:
        session['_csrf_token'] = 'town-offline'
    def post(body):
        return authenticated_client.post(path, json=body, headers={'X-CSRF-Token': 'town-offline'})
    for invalid in ({'point': None}, {'point': 'outside'}, {'point': 'zhouxi', 'city': '都昌'},
                    {'city': 'unknown'}, {'point': 'zhouxi', 'forecast_temps': [0] * 7}):
        assert post(invalid).status_code == 400
    assert not feed.calls
    for body in ({'point': 'zhouxi'}, {'city': '周溪镇'}):
        response = post(body)
        assert response.status_code == 200 and response.cache_control.no_store
        value = response.get_json()
        assert value['reference_code'] == 'zhouxi' and value['location'] == '周溪镇'
        assert value['data_source'] == 'Open-Meteo' and value['update_time_kind'] == 'retrieved'
        assert len(value['forecasts']) == 7 and not value['summary']['clinical_available']
        assert value['forecasts'][0]['date'] == today_local().isoformat()
        assert all(r['heat_history'] is None and r['probability_high_visits'] is None
                   and r['risk_score'] is not None for r in value['forecasts'])
    assert len(feed.calls) == 1
    feed.response = lambda *_: {}
    assert post({'point': 'duchang'}).status_code == 503 and len(feed.calls) == 2


def test_page_rejects_duplicate_point_or_location(authenticated_client, feed, monkeypatch):
    for name in ('get_qweather_forecast_with_cache', 'get_openmeteo_forecast_with_cache'):
        monkeypatch.setattr('blueprints.tools.' + name, lambda *a, **kw: pytest.fail('不得静默回县点'))
    for query in ('point=zhouxi&point=duchang', 'point=duchang&location=都昌县',
                  'location=都昌县&location=都昌县', 'point=other', 'point='):
        result = authenticated_client.get('/forecast-7day?' + query)
        assert result.status_code == 200 and '地点无法核对' in result.get_data(as_text=True)
        assert result.cache_control.no_store
    assert not feed.calls
