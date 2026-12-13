"""只用合成报文验证天气口径，测试不访问外部服务或真实账号。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

from flask_login import UserMixin
import pytest
import requests

from core.hourly_reference import normalize_reference, validate_reference
from core.hourly_reference_points import POINTS
from services import hourly_reference_service as service

HOUR = timedelta(hours=1)
START = datetime.fromisoformat('2024-12-31T22:00:00+08:00')
NOW = START + timedelta(minutes=10)
URL = '/api/v1/trip-reference'


def _raw(code='duchang', t=START):
    origin = POINTS[code]
    return {
        'latitude': origin.lat, 'longitude': origin.lon,
        'timezone': 'Asia/Shanghai', 'utc_offset_seconds': 28800,
        'hourly_units': {
            'time': 'iso8601', 'temperature_2m': '°C', 'relative_humidity_2m': '%',
            'apparent_temperature': '°C', 'wind_speed_10m': 'm/s',
            'precipitation_probability': '%', 'precipitation': 'mm',
        },
        'hourly': {
            'time': [(t + HOUR * i).strftime('%Y-%m-%dT%H:%M') for i in range(49)],
            'temperature_2m': [i - 1 for i in range(49)],
            'relative_humidity_2m': [i * 2 for i in range(49)],
            'apparent_temperature': [i - 5.5 for i in range(49)],
            'wind_speed_10m': [i / 10 for i in range(49)],
            'precipitation_probability': [100 - i for i in range(49)],
            'precipitation': [i / 2 for i in range(49)],
        },
    }


def _normalize(payload=None, code='duchang', started=NOW, received=NOW):
    return normalize_reference(_raw(code) if payload is None else payload, code=code, started=started, received=received)


def test_public_town_centres_distinct_and_checked():
    assert len(POINTS) == len({p.osm_node for p in POINTS.values()}) == 24
    assert len({(p.lat, p.lon) for p in POINTS.values()}) == 24
    for code, point in POINTS.items():
        assert code.isascii() and code.isalpha() and code == code.lower()
        assert point.name.endswith(('镇', '乡'))
        packet = _normalize(code=code)
        assert packet['reference'] == code and packet['offset_km'] == 0
        assert validate_reference(packet, code=code, now=NOW)
        assert not validate_reference(packet, code=('cailing' if code == 'duchang' else 'duchang'), now=NOW)


def test_each_column_uses_its_own_edge_including_last_hour():
    data = _normalize()
    assert data['issued_at'] is None
    assert data['fetched_at'] == NOW.isoformat()
    assert data['expires_at'] == (NOW + HOUR / 2).isoformat()
    assert len(data['timeline']) == 48
    for i, row in enumerate(data['timeline']):
        assert row == {
            'time': (START + i * HOUR).isoformat(), 'end': (START + (i + 1) * HOUR).isoformat(),
            'temperature': i - 1, 'relative_humidity': i * 2,
            'apparent_temperature': i - 5.5, 'wind_speed_ms': i / 10,
            'precipitation_probability': 99 - i, 'precipitation_mm': (i + 1) / 2,
        }
    assert data['timeline'][1]['end'] == '2025-01-01T00:00:00+08:00'
    assert data['timeline'][-1]['end'] == '2025-01-02T22:00:00+08:00'


@pytest.mark.parametrize(('field', 'key', 'bad', 'shift'), [
    ('temperature_2m', 'temperature', True, 0),
    ('relative_humidity_2m', 'relative_humidity', 101, 0),
    ('apparent_temperature', 'apparent_temperature', float('inf'), 0),
    ('wind_speed_10m', 'wind_speed_ms', -1, 0),
    ('precipitation_probability', 'precipitation_probability', None, 1),
    ('precipitation', 'precipitation_mm', float('nan'), 1),
])
def test_missing_bad_unit_and_wrong_length_leave_only_affected_fields_unknown(field, key, bad, shift):
    payload = _raw()
    payload['hourly'][field][2 + shift] = bad
    data = _normalize(payload)
    assert data['timeline'][2][key] is None
    assert sum(row[key] is None for row in data['timeline']) == 1
    payload['hourly'][field].pop()
    assert all(row[key] is None for row in _normalize(payload)['timeline'])
    payload = _raw()
    payload['hourly_units'][field] = '°F'
    assert all(row[key] is None for row in _normalize(payload)['timeline'])
    del payload['hourly_units'][field]
    del payload['hourly'][field]
    assert all(row[key] is None for row in _normalize(payload)['timeline'])


@pytest.mark.parametrize('change', [
    {'latitude': None}, {'longitude': 116.69}, {'longitude': True},
    {'timezone': 'UTC'}, {'utc_offset_seconds': 28800.0}, {'timezone_abbreviation': 'EST'},
    {'stale': True}, {'is_demo': True}, {'is_mock': True}, {'source': 'unknown'}, {'comment': 'x'},
    {'expires_at': '2030-01-01T00:00:00+08:00'}, {'hourly': {}}, {'hourly_units': None},
])
def test_rejects_unverified_response(change):
    assert _normalize({**_raw(), **change}) is None


def test_bad_clock_foreign_keys_or_empty_batch_not_accepted():
    for field in ('hourly', 'hourly_units'):
        payload = _raw()
        payload[field]['comment'] = 'x'
        assert _normalize(payload) is None
    for wrong in ('2024-12-31T22:00', '2024-12-31T23:00Z', '2024-12-31T23:01'):
        payload = _raw()
        payload['hourly']['time'][1] = wrong
        assert _normalize(payload) is None
    payload = _raw()
    payload['hourly']['time'].pop()
    assert _normalize(payload) is None
    payload = _raw()
    payload['hourly_units']['wind_speed_10m'] = 'x'
    assert _normalize(payload) is None
    payload = _raw()
    payload['hourly']['temperature_2m'][3] = '0'
    assert _normalize(payload) is None
    payload['hourly'] = {'time': payload['hourly']['time']}
    assert _normalize(payload) is None


def test_rechecks_expiry_at_boundary_and_clock_rollback():
    assert _normalize(received=START) is None
    assert _normalize(received=START + HOUR) is None
    assert _normalize(started=NOW.replace(tzinfo=None)) is None
    assert _normalize(started=NOW.astimezone(timezone.utc)) == _normalize()
    for fetched in (NOW, START + HOUR - timedelta(seconds=4)):
        data = _normalize(received=fetched)
        expires = min(fetched + HOUR / 2, START + HOUR)
        assert data['expires_at'] == expires.isoformat()
        for valid in (fetched, expires - timedelta(microseconds=1)):
            assert validate_reference(data, code='duchang', now=valid)
        for invalid in (fetched - timedelta(microseconds=1), expires, fetched.replace(tzinfo=None)):
            assert not validate_reference(data, code='duchang', now=invalid)


def test_rejects_modified_cache_or_crossed_points():
    data = _normalize()
    for path, key, value in (
        ([], 'source', 'unknown'), ([], 'offset_km', True), ([], 'offset_km', 0.1),
        ([], 'grid_lon', POINTS['duobao'].lon), ([], 'comment', 'x'), ([], 'issued_at', START.isoformat()),
        ([], 'expires_at', (NOW + HOUR).isoformat()), ([], 'reference', 'zuoli'),
        (['units'], 'wind_speed_ms', 'km/h'), (['timeline', 32], 'stale', True),
        (['timeline', 1], 'end', START.isoformat()), (['timeline', 1], 'relative_humidity', -1),
        (['timeline', 1], 'temperature', False), (['timeline', 1], 'apparent_temperature', float('nan')),
    ):
        altered = deepcopy(data)
        item = altered
        for k in path:
            item = item[k]
        item[key] = value
        assert not validate_reference(altered, code='duchang', now=NOW)


class _Response:
    status_code = 200

    def __init__(self, code='duchang'):
        self.code = code
        self.headers = {'Content-Type': 'application/json; charset=utf-8', 'Date': format_datetime(NOW)}

    def json(self):
        return _raw(self.code)


def test_service_requests_only_public_data_once_for_concurrent_calls(monkeypatch):
    log = []

    def query(url, *, params, **kwargs):
        log.append(url)
        assert url == 'https://api.open-meteo.com/v1/forecast'
        assert kwargs == {'headers': {'Accept': 'application/json', 'Cache-Control': 'no-cache'},
                          'timeout': (3, 7), 'allow_redirects': False}
        assert params == {
            'latitude': POINTS['duchang'].lat, 'longitude': POINTS['duchang'].lon,
            'hourly': ('temperature_2m,relative_humidity_2m,apparent_temperature,wind_speed_10m,'
                       'precipitation,precipitation_probability'),
            'forecast_hours': 49, 'cell_selection': 'land', 'temperature_unit': 'celsius',
            'wind_speed_unit': 'ms', 'precipitation_unit': 'mm',
            'timeformat': 'iso8601', 'timezone': 'Asia/Shanghai',
        }
        return _Response()

    monkeypatch.setattr(service, 'utcnow', lambda: NOW)
    monkeypatch.setattr(service.requests, 'get', query)
    store = service.HourlyReferenceStore()
    with ThreadPoolExecutor(max_workers=5) as pool:
        responses = list(pool.map(store.get, ['duchang'] * 10))
    assert len(log) == 1
    responses[0]['timeline'][0]['temperature'] = True
    assert store.get('duchang') == responses[1] == _normalize()
    monkeypatch.setattr(service, 'utcnow', lambda: NOW + HOUR * 2)
    assert store.get('duchang') is None
    assert len(log) == 2


@pytest.mark.parametrize('bad', ['http', 'timestamp', 'date', 'future', 'age', 'warning', 'type', 'network', 'json'])
def test_failed_upstream_never_serves_previous_data(monkeypatch, bad):
    monkeypatch.setattr(service, 'utcnow', lambda: NOW)
    log = []

    def query(*args, **kwargs):
        log.append(args)
        response = _Response()
        if bad == 'http':
            response.status_code = 302
        if bad == 'timestamp':
            response.headers['Date'] = format_datetime(NOW - timedelta(minutes=5))
        if bad == 'future':
            response.headers['Date'] = format_datetime(NOW + timedelta(minutes=5))
        if bad == 'date':
            del response.headers['Date']
        if bad == 'age':
            response.headers['Age'] = '300'
        if bad == 'warning':
            response.headers['Warning'] = 'stale'
        if bad == 'type':
            response.headers['Content-Type'] = 'text/html'
        if bad == 'network':
            raise requests.Timeout()
        if bad == 'json':
            raise ValueError()
        return response

    monkeypatch.setattr(service.requests, 'get', query)
    store = service.HourlyReferenceStore()
    for code in ('116.20,29.27', 'duchang ', '', None, []):
        assert store.get(code) is None
    assert store.get('duchang') is None
    assert store.get('duchang') is None
    assert len(log) == 1


def test_backoff_is_per_point_and_recovers_after_success(monkeypatch):
    ticks = [1]
    ok = [False]
    log = []
    monkeypatch.setattr(service, 'utcnow', lambda: NOW)
    monkeypatch.setattr(service, 'monotonic', lambda: ticks[0])
    monkeypatch.setattr(service, '_fetch', lambda code: log.append(code) or (
        _normalize(code=code) if ok[0] or code == 'cailing' else None
    ))
    store = service.HourlyReferenceStore()
    assert store.get('duchang') is None
    assert store.get('cailing') is not None
    for delay in (60, 120, 240, 480, 960, 1800, 1800):
        previous = len(log)
        ticks[0] += delay - 1
        assert store.get('duchang') is None
        assert len(log) == previous
        ticks[0] += 1
        assert store.get('duchang') is None
        assert len(log) == previous + 1
    ticks[0] += 1800
    ok[0] = True
    assert store.get('duchang') == _normalize()
    assert not store._retry_delay and not store._retry_at


def _session(app, client, monkeypatch, guest=False):
    class Synthetic(UserMixin):
        id = 'guest:trip' if guest else 'qa_trip'
        role = 'guest' if guest else 'user'
        username = '验收'
        is_guest = guest

    monkeypatch.setattr(app.login_manager, '_user_callback', lambda _: Synthetic())
    with client.session_transaction() as session:
        session['_user_id'] = Synthetic.id
        session['_fresh'] = True


def test_guest_can_preview_but_not_query_and_no_profile_lookup(app, client, monkeypatch):
    from core import hooks

    def forbidden(*args, **kwargs):
        pytest.fail('不应请求供应商或读取位置')

    monkeypatch.setattr(service, '_fetch', forbidden)
    monkeypatch.setattr(hooks, 'get_user_location_value', forbidden)
    monkeypatch.setattr(hooks, 'get_location_options', forbidden)
    assert client.get(URL + '?point=duchang').status_code == 401
    assert client.get('/trip-reference').status_code == 302
    _session(app, client, monkeypatch, guest=True)
    response = client.get('/trip-reference')
    assert response.status_code == 200
    assert '游客可预览' in response.text and 'data-trip-root' not in response.text
    assert client.get(URL + '?point=duchang').status_code == 403


def test_trip_routes_closed_inputs_partial_and_expired_responses(app, client, monkeypatch):
    from blueprints import trip_reference
    from core import hooks

    _session(app, client, monkeypatch)
    log = []
    monkeypatch.setattr(hooks, 'get_user_location_value', lambda: pytest.fail('读取个人地点'))
    monkeypatch.setattr(hooks, 'get_location_options', lambda: pytest.fail('读取地点选项'))
    monkeypatch.setattr(service, '_fetch', lambda code: log.append(code) or _normalize(code=code))
    monkeypatch.setattr(service, 'utcnow', lambda: NOW)
    monkeypatch.setattr(trip_reference, 'utcnow', lambda: NOW)
    page = client.get('/trip-reference')
    assert page.status_code == 200 and 'no-store' in page.headers['Cache-Control']
    assert 'data-trip-root' in page.text and '按乡镇查询' in page.text
    for code in POINTS:
        assert page.text.count(f'<option value="{code}">') == 2
    for wrong in ('', '?point=unknown', '?point=duchang&point=duchang',
                  '?point=duchang&home=8', '?point=duchang&', '?point=116.20,29.27', '?point=%64uchang'):
        result = client.get(URL + wrong)
        assert result.status_code == 400
        assert 'X-Trip-Served-At-Ms' not in result.headers
        assert result.json == {'success': False, 'error': 'invalid_reference'}
    client.head(URL + '?point=duchang')
    assert not log
    for code in ('duchang', 'cailing', 'duchang'):
        response = client.get(URL + '?point=' + code)
        assert response.status_code == 200 and response.json['data']['reference'] == code
        assert 'no-store' in response.headers['Cache-Control']
        assert response.headers['X-Trip-Served-At-Ms'] == str(int(NOW.timestamp()) * 1000)
    assert log == ['duchang', 'cailing']
    monkeypatch.setattr(trip_reference, 'utcnow', lambda: NOW + HOUR)
    response = client.get(URL + '?point=duchang')
    assert response.status_code == 503
    assert 'X-Trip-Served-At-Ms' not in response.headers
    assert response.json == {'success': False, 'error': 'reference_unavailable'}


def test_cached_trip_uses_this_check_time_without_extending_past_midnight(app, client, monkeypatch):
    from blueprints import trip_reference

    _session(app, client, monkeypatch)
    start = START + HOUR
    fetched = start + timedelta(minutes=40)
    frozen = _normalize(_raw(t=start), started=fetched, received=fetched)
    assert frozen['expires_at'] == '2025-01-01T00:00:00+08:00'
    monkeypatch.setattr(app.extensions['trip_reference_store'], 'get', lambda _: frozen)
    for delta, advance_ms in [(timedelta(), 0), (timedelta(minutes=15, microseconds=123456), 900124)]:
        checked = (fetched + delta).astimezone(timezone.utc)
        monkeypatch.setattr(trip_reference, 'utcnow', lambda: checked)
        response = client.get(URL + '?point=duchang')
        assert response.status_code == 200
        assert response.json == {'success': True, 'data': frozen}
        assert response.headers.getlist('X-Trip-Served-At-Ms') == [
            str(int(fetched.timestamp()) * 1000 + advance_ms)
        ]
    for invalid in (fetched - timedelta(milliseconds=1), start + HOUR, fetched.replace(tzinfo=None)):
        monkeypatch.setattr(trip_reference, 'utcnow', lambda: invalid)
        response = client.get(URL + '?point=duchang')
        assert response.status_code == 503
        assert 'X-Trip-Served-At-Ms' not in response.headers


@pytest.mark.parametrize('guest', [False, True])
def test_work_period_reference_does_not_require_plans_or_collect_hours(app, client, monkeypatch, guest):
    from core import hooks

    def forbidden(*args, **kwargs):
        pytest.fail('展示空页面不应读取私人地点或查询天气')

    _session(app, client, monkeypatch, guest=guest)
    monkeypatch.setattr(service, '_fetch', forbidden)
    monkeypatch.setattr(hooks, 'get_user_location_value', forbidden)
    monkeypatch.setattr(hooks, 'get_location_options', forbidden)
    page = client.get('/trip-reference?point=cailing&view=farm')
    assert page.status_code == 200 and 'no-store' in page.headers['Cache-Control']
    assert 'data-mode="farm"' in page.text and 'data-trip="back"' not in page.text
    assert 'value="cailing" selected' in page.text
    assert '原定开工' in page.text and '备选开工' in page.text
    assert ('data-trip-root' in page.text) == (not guest)
    assert page.text.count('<option value="duchang">') == 1
    two = client.get('/trip-reference?point=duchang&point=cailing&view=farm')
    assert 'value="duchang" selected' not in two.text and 'value="cailing" selected' not in two.text
    assert client.get(URL + '?point=duchang&view=farm').status_code == (403 if guest else 400)
