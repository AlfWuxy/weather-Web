"""只用合成报文，所有网络路径均由内存替身接管。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
from types import SimpleNamespace

from flask import Flask
import pytest
import requests

from core.normalization import compute_ehf_metrics
from core.weather_evidence import point_hash
from services import heat_history as heat


POINT = '116.20,29.27'
START = datetime.fromisoformat('2028-03-01T06:00:00+08:00')
DAY = timedelta(days=1)
LOW = 'temperature_2m_min'
HIGH = 'temperature_2m_max'


def _payload(at=START):
    return {
        'latitude': 29.279436, 'longitude': 116.23272, 'elevation': 22,
        'timezone': 'Asia/Shanghai', 'timezone_abbreviation': 'GMT+8', 'utc_offset_seconds': 28800,
        'daily_units': {'time': 'iso8601', LOW: '°C', HIGH: '°C'},
        'daily': {
            'time': [(at.date() + (i - 32) * DAY).isoformat() for i in range(33)],
            LOW: [8 + i for i in range(33)], HIGH: [12 + i for i in range(33)],
        },
    }


def _week(at=START):
    return [
        dict(
            date=(at.date() + i * DAY).isoformat(), data_source='Open-Meteo', is_mock=False,
            forecast_point_hash=point_hash(POINT), update_time=at.isoformat(), update_time_kind='retrieved',
            temperature_min=40 + i, temperature_max=44 + i, temperature_unit='°C',
            grid_latitude=29.279436, grid_longitude=116.23272,
        ) for i in range(7)
    ]


def _history(at=START):
    return heat._as_history(_payload(at), at)


def _closed(rows):
    assert all(r['status'] == 'unavailable' and not r['used'] for r in rows)
    for key in ('ehf_raw', 'ehf', 'research_ehf', 'ehi_accl', 't3_mean', 't30_mean'):
        assert all(r[key] is None for r in rows)


@pytest.fixture(autouse=True)
def net(monkeypatch):
    state = SimpleNamespace(
        now=START, body=None, headers={}, error=None, status=200, requests=[], elapsed=0,
    )

    def get(url, **kwargs):
        state.requests.append((url, kwargs))
        if state.error:
            raise state.error
        return SimpleNamespace(
            status_code=state.status,
            headers={
                'Date': format_datetime(state.now.astimezone(timezone.utc), usegmt=True),
                'Content-Type': 'application/json; charset=utf-8', **state.headers,
            },
            json=lambda: _payload(state.now) if state.body is None else state.body,
        )

    monkeypatch.setattr(heat.requests, 'get', get)
    monkeypatch.setattr(heat, 'utcnow', lambda: state.now.astimezone(timezone.utc))
    monkeypatch.setattr(heat, 'monotonic', lambda: state.elapsed)
    return state


@pytest.fixture
def site():
    app = Flask(__name__)
    app.config.update(HEAT_HISTORY_ENABLED=True, DEMO_MODE=False, DEFAULT_LOCATION=POINT)
    with app.app_context():
        yield app


def test_no_app_no_fetch(net):
    assert heat.public_heat_history(POINT, START.date())['reason'] == 'disabled'
    assert not net.requests


def test_opt_in_public_point_only_and_no_identity_in_failures(site, net):
    for flag in (False, 'true', 1, None):
        site.config['HEAT_HISTORY_ENABLED'] = flag
        assert heat.public_heat_history(POINT, START.date())['reason'] == 'disabled'
    site.config.update(HEAT_HISTORY_ENABLED=True, DEMO_MODE=True)
    assert heat.public_heat_history(POINT, START.date())['reason'] == 'disabled'
    site.config['DEMO_MODE'] = False
    for point in ('not-public', '116.20,29.27 ', '116.21,29.27', [], True, None, {}, 1):
        failed = heat.public_heat_history(point, START.date())
        assert failed == {'status': 'unavailable', 'reason': 'unsupported_point',
                          'days': [], 'fetched_at': None, 'source': None}
    for start in (START, START.date() + DAY, START.date() - DAY, START.isoformat(), 1, None):
        assert heat.public_heat_history(POINT, start)['reason'] == 'not_today'
    site.config['QWEATHER_CANONICAL_LOCATION'] = '116.21,29.27'
    assert heat.public_heat_history('都昌', START.date())['reason'] == 'unsupported_point'
    assert not net.requests


def test_exact_request_local_date_leap_day_cache_and_ttl(site, net):
    past = heat.public_heat_history('都昌县', START.date().isoformat())
    assert past['status'] == 'ok' and past['fetched_at'] == START.isoformat()
    assert past['source'] == 'Open-Meteo' and past['weather_point_hash'] == point_hash(POINT)
    assert past['days'][0]['date'] == '2028-01-29'
    assert past['days'][-1]['date'] == '2028-02-29'
    assert len(past['days']) == 32 and past['today_anchor']['date'] == '2028-03-01'
    url, options = net.requests[0]
    assert url == 'https://api.open-meteo.com/v1/forecast'
    assert options['allow_redirects'] is False and options['timeout'][1] <= 7
    assert options['params'] == {
        'latitude': 29.27, 'longitude': 116.20, 'cell_selection': 'land', 'past_days': 32,
        'forecast_days': 1, 'timeformat': 'iso8601', 'temperature_unit': 'celsius',
        'timezone': 'Asia/Shanghai', 'daily': LOW + ',' + HIGH,
    }
    past['days'][0]['temperature_min'] = -70
    net.now += timedelta(minutes=29)
    assert heat.public_heat_history('都昌', START.date())['days'][0]['temperature_min'] == 8
    assert len(net.requests) == 1
    net.now += timedelta(minutes=1)
    net.body = {}
    assert heat.public_heat_history(POINT, START.date())['status'] == 'unavailable'
    net.body = None
    assert heat.public_heat_history(POINT, START.date())['status'] == 'unavailable'
    assert len(net.requests) == 2
    net.elapsed += 60
    assert heat.public_heat_history(POINT, START.date())['fetched_at'] == net.now.isoformat()
    assert len(net.requests) == 3


def test_boundary_date_does_not_borrow_other_day_or_site(site, net):
    net.now = datetime.fromisoformat('2028-12-31T23:59:59+08:00')
    first = heat.public_heat_history('都昌县', net.now.date())
    assert first['today_anchor']['date'] == '2028-12-31'
    net.now += timedelta(seconds=1)
    later = heat.public_heat_history('都昌县', net.now.date())
    assert later['today_anchor']['date'] == '2029-01-01'
    assert len(net.requests) == 2
    with Flask('other').app_context() as ctx:
        ctx.app.config.update(HEAT_HISTORY_ENABLED=True, DEFAULT_LOCATION=POINT)
        assert heat.public_heat_history(POINT, net.now.date()) == later
        assert len(net.requests) == 3


def test_concurrent_public_requests_share_single_fetch(site, net):
    def get(_):
        with site.app_context():
            return heat.public_heat_history('都昌', START.date())

    with ThreadPoolExecutor(max_workers=8) as pool:
        snapshots = list(pool.map(get, range(24)))
    assert len(net.requests) == 1 and all(item == _history() for item in snapshots)
    assert len({id(x['days']) for x in snapshots}) == 24


@pytest.mark.parametrize('changes', [
    {'status': 301}, {'status': 429}, {'headers': {'Warning': 'stale'}},
    {'headers': {'Date': 'invalid'}}, {'headers': {'Age': '300'}},
    {'headers': {'Age': 'not-numeric'}}, {'headers': {'Content-Type': 'text/html'}},
    {'headers': {'Date': format_datetime(START - timedelta(minutes=5))}},
    {'headers': {'Date': format_datetime(START + timedelta(minutes=6))}},
    {'headers': {'Date': format_datetime(START + timedelta(seconds=1))}},
    {'headers': {'Age': '01.5'}}, {'headers': {'Age': True}},
    {'error': requests.Timeout('do-not-export')}, {'error': ValueError('internal')},
])
def test_network_failures_do_not_reveal_raw_errors(site, net, changes):
    for k, v in changes.items():
        setattr(net, k, v)
    assert heat.public_heat_history(POINT, START.date()) == {
        'status': 'unavailable', 'reason': 'history_unavailable', 'source': None,
        'days': [], 'fetched_at': None,
    }


@pytest.mark.parametrize('change', [
    lambda p: p.update(latitude=29.5),
    lambda p: p.update(longitude='116.20'),
    lambda p: p.update(elevation=True),
    lambda p: p.update(utc_offset_seconds=0),
    lambda p: p.update(timezone='UTC'),
    lambda p: p.update(timezone_abbreviation='GMT'),
    lambda p: p.update(is_mock=True),
    lambda p: p.update(source='another'),
    lambda p: p.update(person='do-not-export'),
    lambda p: p.pop('daily_units'),
    lambda p: p['daily_units'].update(time='unixtime'),
    lambda p: p['daily_units'].update(temperature_2m_min='°F'),
    lambda p: p['daily']['time'].reverse(),
    lambda p: p['daily']['time'].__setitem__(-1, '2028-03-02'),
    lambda p: p['daily']['time'].__setitem__(1, p['daily']['time'][0]),
    lambda p: p['daily'][LOW].pop(),
    lambda p: p['daily'][HIGH].append(27),
    lambda p: p['daily'][LOW].__setitem__(-1, None),
    lambda p: p['daily'][LOW].__setitem__(0, 13),
    lambda p: p['daily'][HIGH].__setitem__(1, '23'),
    lambda p: p['daily'][HIGH].__setitem__(2, -9999),
    lambda p: p['daily'][HIGH].__setitem__(3, False),
    lambda p: p['daily'][HIGH].__setitem__(4, float('nan')),
    lambda p: p['daily'][HIGH].__setitem__(5, float('inf')),
])
def test_malformed_history_fails_closed(change, site, net):
    net.body = _payload()
    change(net.body)
    failed = heat.public_heat_history(POINT, START.date())
    assert failed['status'] == 'unavailable' and not failed['days']


def test_each_complete_window_matches_formula_and_core_sign():
    days, history = _week(), _history()
    days[1]['temperature_mean'] = 41.25  # 未声明算法的日均值在合理范围内仍不能直接取代极值中点。
    snapshot = deepcopy((days, history))
    result = heat.rolling_heat(days, history, START.astimezone(timezone.utc), POINT)
    assert len(result) == 7 and snapshot == (days, history)
    for i, item in enumerate(result):
        date = START.date() + i * DAY
        assert item['date'] == item['t3_end'] == date.isoformat()
        assert item['status'] == 'accl_only' and not item['used']
        assert item['ehf'] is item['ehf_raw'] is item['ehf_severity'] is item['ehi_sig'] is None
        assert item['t3_mean'] == 41 + i
        assert item['t30_mean'] == 24.5 + i
        assert item['ehi_accl'] == 16.5
        assert item['history_days'] == 32 - i and item['forecast_days'] == i + 1
        assert item['t3_forecast_days'] == min(i + 1, 3)
        assert item['t30_forecast_days'] == max(i - 2, 0)
        assert item['t3_start'] == (date - 2 * DAY).isoformat()
        assert item['t30_end'] == (date - 3 * DAY).isoformat()
        assert item['t30_start'] == (date - 32 * DAY).isoformat()
        ref = item['research_ehf']
        assert ref['status'] == 'research_only' and ref['used'] is False
        assert ref['t95'] == 30.85 and ref['t97'] == 31.5 and ref['baseline_days'] == 10958
        assert ref['grid_latitude'] != item['grid_latitude'] and ref['cross_product']
        assert ref['ehi_sig'] == pytest.approx(41 + i - 30.85)
        assert ref['ehf_raw_p97'] == pytest.approx((41 + i - 31.5) * 16.5)
        core = compute_ehf_metrics(list(range(42 + i, 9 + i, -1)), t95=30.85)
        assert ref['ehf_raw'] == pytest.approx(core['ehf_raw'])
        assert ref['ehf_positive'] == pytest.approx(core['ehf_positive'])
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize('old,lo,hi,delta,raw', [
    (33, 31, 33, -1, 1.15), (30.8, 30.7, 31, 0.05, 0.0),
    (15, 28, 32, 15, -12.75), (30, 32, 34, 3, 6.45),
    (30, 30, 32, 1, 0.15),
])
def test_signed_ehf_and_near_threshold(old, lo, hi, delta, raw):
    history, rows = _history(), _week()
    for row in history['days']:
        row.update(temperature_min=old, temperature_max=old)
    for row in [*rows, history['today_anchor']]:
        row.update(temperature_min=lo, temperature_max=hi)
    h2 = heat.rolling_heat(rows, history, START, POINT)[2]
    assert h2['ehi_accl'] == pytest.approx(delta)
    ref = h2['research_ehf']
    assert ref['ehf_raw'] == raw and ref['ehf_positive'] == max(0, raw)


def test_threshold_not_applied_before_retrieval():
    before = datetime.fromisoformat('2026-12-13T11:38:14+08:00')
    out = heat.rolling_heat(_week(before), _history(before), before, POINT)
    assert all(r['research_ehf'] is None and r['ehi_accl'] == 16.5 for r in out)


@pytest.mark.parametrize('change', [
    lambda h: h.update(fetched_at=(START + timedelta(seconds=1)).isoformat()),
    lambda h: h.update(fetched_at=(START - timedelta(minutes=30)).isoformat()),
    lambda h: h.update(fetched_at=START.replace(tzinfo=None).isoformat()),
    lambda h: h.update(weather_point_hash='wrong'),
    lambda h: h.update(grid_latitude=29.28),
    lambda h: h.update(temperature_unit='K'),
    lambda h: h.update(status='unavailable'),
    lambda h: h.update(source='QWeather'),
    lambda h: h.update(product='era5_land'),
    lambda h: h.update(utc_offset_seconds=0),
    lambda h: h.update(is_mock=True),
    lambda h: h.update(target_start='2028-03-02'),
    lambda h: h['days'].pop(),
    lambda h: h['days'][1].update(temperature_min=None),
    lambda h: h['days'][1].update(date=h['days'][0]['date']),
    lambda h: h['days'][1].update(temperature_unit='°F'),
    lambda h: h['days'][3].update(source='QWeather'),
    lambda h: h['today_anchor'].update(temperature_min=40.1),
])
def test_recheck_after_cache_and_no_history_backfill(change):
    hist = _history()
    change(hist)
    _closed(heat.rolling_heat(_week(), hist, START, POINT))


@pytest.mark.parametrize('change', [
    {'data_source': 'QWeather'}, {'source': 'mock'}, {'is_mock': True}, {'is_demo': True},
    {'temperature_mean': 99}, {'temperature_mean': True}, {'temperature_mean_kind': 'midpoint'},
    {'temperature_mean_kind': 'midpoint', 'temperature_mean': 41.25},
    {'temperature_mean_kind': 'estimated', 'temperature_mean': 43},
    {'model': 'era5'}, {'is_test': True}, {'user_id': 1}, {'location': 'not-public'},
    {'member_name': 'do-not-export'}, {'temperature_unit': 'C'}, {'utc_offset_seconds': 28800.0},
    {'is_stale': True}, {'temperature_estimated': True}, {'temperature_unit': '°F'},
    {'is_forecast': False}, {'data_tier': 'unavailable'}, {'location_code': 'not-public'},
    {'forecast_point_hash': None}, {'weather_point_hash': 'b'}, {'grid_latitude': None},
    {'grid_longitude': 116.23273}, {'timezone': 'Europe/London'}, {'utc_offset_seconds': 0},
    {'elevation': 23}, {'temp_min': 0}, {'temperature_min': None}, {'temperature_min': True},
    {'temperature_min': -100}, {'temperature_max': float('inf')}, {'temperature_max': float('nan')},
    {'temperature_min': 46}, {'temperature_max': '42.0'}, {'date': '2028-03-01'},
    {'forecast_date': '2028-03-01'}, {'update_time_kind': 'provider'},
    {'update_time': (START + timedelta(seconds=1)).isoformat()},
    {'update_time': (START - timedelta(seconds=1)).isoformat()},
    {'update_time': START.replace(tzinfo=None).isoformat()},
    {'expires_at': START.isoformat()}, {'fetched_at': (START + timedelta(minutes=1)).isoformat()},
])
def test_no_future_contamination_or_silent_source_switch(change):
    days = _week()
    first = heat.rolling_heat(days, _history(), START, POINT)
    days[1].update(**change)
    altered = heat.rolling_heat(days, _history(), START, POINT)
    assert altered[:1] == first[:1]
    _closed(altered[1:])


def test_absent_early_forecast_day_cannot_be_replaced_by_overlap_today():
    incomplete = _week()
    incomplete[0]['temperature_max'] = None
    _closed(heat.rolling_heat(incomplete, _history(), START, POINT))
    _closed(heat.rolling_heat(_week(), _history(), START.replace(tzinfo=None), POINT))
    _closed(heat.rolling_heat(_week(), None, START, POINT))
    _closed(heat.rolling_heat(_week(), _history(), START, 'another'))
    _closed(heat.rolling_heat(_week() + [{}], _history(), START, POINT))
    partial = heat.rolling_heat(_week()[:-1], _history(), START, POINT)
    assert len(partial) == 7 and all(x['status'] == 'accl_only' for x in partial[:6])
    _closed(partial[6:])
    at = datetime.fromisoformat('2028-12-31T23:59:59+08:00')
    _closed(heat.rolling_heat(_week(at), _history(at), at + timedelta(seconds=1), POINT))


def test_openmeteo_weather_service_batch_integrates_without_rewriting_inputs(net, monkeypatch):
    from services import weather_service as provider

    monkeypatch.setattr(provider, 'utcnow', lambda: START.astimezone(timezone.utc))
    # 只测公开天气转换器，绕开生产凭据、数据库和应用启动逻辑。
    obj = provider.WeatherService.__new__(provider.WeatherService)
    obj.canonical_location = POINT
    raw = _payload()
    rows = _week()
    raw['daily_units'].update(precipitation_probability_max='%', weather_code='wmo code')
    raw['daily'] = dict(
        time=[r['date'] for r in rows], temperature_2m_min=[r['temperature_min'] for r in rows],
        temperature_2m_max=[r['temperature_max'] for r in rows],
        precipitation_probability_max=[10] * 7, weather_code=[0] * 7,
    )
    net.body = raw
    data = obj.get_openmeteo_daily_forecast(POINT, days=7)
    assert data['success'] and len(net.requests) == 1
    assert heat.rolling_heat(data['daily'], _history(), START, POINT) == heat.rolling_heat(
        rows, _history(), START, POINT,
    )


@pytest.mark.parametrize('mode', ['valid', 'missing', 'wrong_point', 'disabled', 'unknown_source'])
def test_qweather_primary_never_borrows_days_or_scores_from_secondary(mode, net, site, monkeypatch):
    from core import weather
    from services import forecast_batches, forecast_service

    monkeypatch.setattr(forecast_batches, 'utcnow', lambda: START)
    monkeypatch.setattr(forecast_service, 'today_local', lambda: START.date())
    site.config['HEAT_HISTORY_ENABLED'] = mode != 'disabled'

    def metadata(source, kind):
        return dict(source=source, update_time_kind=kind, update_time=START.isoformat(),
                    forecast_point_hash=point_hash(POINT), location_code=POINT)

    primary = [
        dict(row, data_source='QWeather', update_time_kind='provider',
             temperature_min=6, temperature_max=14) for row in _week()
    ]
    meta = metadata('QWeather', 'provider')
    other = _week()
    alt = metadata('Open-Meteo', 'retrieved')
    if mode == 'missing':
        other.pop()
    elif mode == 'wrong_point':
        other[3]['forecast_point_hash'] = 'unrelated'
    elif mode == 'unknown_source':
        other[0]['data_source'] = 'QWeather'
    calls = []

    def secondary(city, *, days):
        calls.append((city, days))
        return other, False, alt

    monkeypatch.setattr(weather, 'get_openmeteo_forecast_with_cache', secondary)
    service = forecast_service.ForecastService()
    baseline, summary = service.generate_7day_forecast(primary, START.date(), {'forecast_meta': meta})
    assert not calls and not net.requests
    result, enriched = service.generate_7day_forecast(
        primary, START.date(), {'forecast_meta': meta, 'include_history': True},
    )
    assert summary == enriched
    assert [dict(r, heat_history=None) for r in result] == baseline
    assert all(r['temperature']['high'] == 14 and r['source'] == 'QWeather' for r in result)
    if mode == 'disabled':
        assert not calls and not net.requests
    else:
        assert calls == [('都昌县', 7)] and len(net.requests) == 1
    if mode == 'valid':
        assert [r['heat_history'] for r in result] == heat.rolling_heat(other, _history(), START, POINT)
    else:
        assert all(r['heat_history'] is None for r in result)
