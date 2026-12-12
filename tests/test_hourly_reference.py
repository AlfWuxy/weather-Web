"""小时资料核验。只使用合成时钟和固定响应，禁止访问网络。"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core import hourly_reference as ref, time_utils
from services import weather_service


AT = datetime(2024, 2, 29, 15, 37, 11, 123456, tzinfo=timezone.utc)
POINT = (116.20, 29.27)
HOUR = timedelta(hours=1)
CST = timezone(8*HOUR)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail('不允许请求真实天气服务')
    monkeypatch.setattr(weather_service.requests.sessions.Session, 'request', blocked)


def batch(hours=6, at=AT):
    start = at.astimezone(CST).replace(minute=0, second=0, microsecond=0)
    n = hours + 1
    return {
        'timezone': 'Asia/Shanghai', 'utc_offset_seconds': 28800,
        'longitude': 116.23, 'latitude': 29.28,
        'hourly_units': {
            'time': 'iso8601', 'temperature_2m': '°C',
            'precipitation_probability': '%', 'precipitation': 'mm',
        },
        'hourly': {
            'time': [(start+i*HOUR).strftime('%Y-%m-%dT%H:%M') for i in range(n)],
            'temperature_2m': [i-2 for i in range(n)],
            'precipitation_probability': ([99, 0, 40, 70, 39.99, 80, 10] + [30]*n)[:n],
            'precipitation': [i/10 for i in range(n)],
        },
    }


def normalized(payload=None, *, started=AT, received=AT, point=POINT, hours=6):
    return ref.normalize_reference(batch(hours, started) if payload is None else payload,
                                   point=point, hours=hours, started=started, received=received)


def valid(value, now=AT, hours=6):
    return ref.validate_reference(value, hours=hours, now=now)


def unavailable(value):
    assert value['available'] is False and value['source'] == 'Open-Meteo'
    assert value['timeline'] == [] and set(value) == {'available', 'source', 'timeline', 'reason'}
    assert not valid(value)


def test_midnight_intervals_and_rain_summary():
    x = normalized()
    assert x['generated_at'] == '2024-02-29T23:37:11+08:00'
    assert x['expires_at'] == '2024-03-01T00:00:00+08:00'
    assert x['issued_at'] is None and x['reference'] == 'duchang_county' and 3 < x['offset_km'] < 4
    assert valid(x)
    rows = x['timeline']
    assert rows[0]['time'] == '2024-02-29T23:00:00+08:00'
    assert rows[0]['end'] == rows[1]['time'] == '2024-03-01T00:00:00+08:00'
    assert [r['temperature'] for r in rows] == [-2, -1, 0, 1, 2, 3]
    assert [r['precipitation_mm'] for r in rows] == [.1, .2, .3, .4, .5, .6]
    assert [r['precipitation_probability'] for r in rows] == [0, 40, 70, 39.99, 80, 10]
    assert x['peak'] == rows[4]
    assert x['rain_windows'] == [
        dict(start_time=rows[1]['time'], end_time=rows[2]['end'], max_probability=70),
        dict(start_time=rows[4]['time'], end_time=rows[4]['end'], max_probability=80),
    ]
    assert x['rain_window'] == x['rain_windows'][0]
    assert all(r['condition'] is None and r['risk_level'] is None for r in rows)


def test_all_durations_and_clock_offsets():
    # 核对 24 个本地起点、原有长度与 48 小时版本，含跨年和跨日。
    for h in range(24):
        at = datetime(2024, 12, 31, h, 3, 59, 500000, tzinfo=CST)
        start = at.replace(minute=0, second=0, microsecond=0)
        for n in (*range(1, 25), 48):
            x = normalized(hours=n, started=at, received=at.astimezone(timezone(-7*HOUR)))
            assert valid(x, at, n)
            assert x['expires_at'] == (at+timedelta(minutes=30)).replace(microsecond=0).isoformat()
            assert len(x['timeline']) == n
            assert x['timeline'][0]['time'] == start.isoformat()
            assert x['timeline'][-1]['end'] == (start+n*HOUR).isoformat()
            assert x['timeline'][-1]['precipitation_mm'] == n/10


def test_clock_reversal_rollover_and_expiry():
    x = normalized()
    boundary = datetime(2024, 3, 1, tzinfo=CST)
    assert valid(x, boundary-timedelta(microseconds=1))
    for now in (boundary, AT-HOUR, AT+HOUR, AT.replace(tzinfo=None), '2024-03-01', None):
        assert not valid(x, now)
    for now in (boundary, AT-timedelta(microseconds=1), AT+HOUR, AT.replace(tzinfo=None), None):
        unavailable(normalized(received=now))
    assert not valid(x, hours=5)


@pytest.mark.parametrize('value', [True, False, None, '8', {}, float('inf'), float('nan'), -1234, 1001])
def test_bad_one_hour_reading_never_becomes_zero(value):
    sample = batch()
    raw = sample['hourly']
    raw['precipitation_probability'][2] = value
    raw['temperature_2m'][2] = value
    raw['precipitation'][4] = value
    x = normalized(sample)
    assert valid(x)
    a, b, c = x['timeline'][1:4]
    assert a['temperature'] == -1 and a['precipitation_probability'] is None
    assert b['temperature'] is None and b['precipitation_probability'] == 70
    assert c['precipitation_mm'] is None and c['precipitation_probability'] == 39.99
    assert x['rain_window'] is x['rain_windows'] is x['peak'] is None


@pytest.mark.parametrize('key', ['hourly', 'hourly_units'])
def test_nested_source_conflicts_are_not_erased(key):
    for field, value in [('is_stale', True), ('source', 'unknown'), ('receipt', {}), ('success', None)]:
        data = batch()
        data[key][field] = value
        unavailable(normalized(data))


def test_dimension_specific_limits():
    sample = batch()
    raw = sample['hourly']
    raw['precipitation_probability'] = [99, 101, -1, 0, 100, 98.7, 40]
    raw['temperature_2m'] = [-91, 66, -90, 65, 0, 34.99, 50]
    raw['precipitation'] = [30, 0, -1, 1.5, 5, 10, 2]
    x = normalized(sample)
    assert valid(x)
    assert [r['precipitation_probability'] for r in x['timeline']] == [None, None, 0, 100, 98.7, 40]
    assert [r['temperature'] for r in x['timeline']] == [None, None, -90, 65, 0, 34.99]
    assert [r['precipitation_mm'] for r in x['timeline']] == [0, None, 1.5, 5, 10, 2]


def test_unverified_fields_do_not_supplant_verified_ones():
    sample = batch()
    sample['hourly_units']['temperature_2m'] = '°F'
    sample['hourly']['precipitation_probability'].pop()
    x = normalized(sample)
    assert valid(x)
    assert all(r['temperature'] is None and r['precipitation_probability'] is None for r in x['timeline'])
    sample['hourly_units']['precipitation'] = 'inch'
    unavailable(normalized(sample))
    sample = batch(1)
    sample['hourly']['temperature_2m'][0] = None
    sample['hourly']['precipitation_probability'][1] = None
    sample['hourly']['precipitation'][1] = None
    unavailable(normalized(sample, hours=1))


@pytest.mark.parametrize('key,value', [
    ('timezone', 'Asia/Tokyo'), ('utc_offset_seconds', 0), ('utc_offset_seconds', '28800'),
    ('is_mock', True), ('is_demo', True), ('is_stale', True), ('error', True),
    ('available', False), ('success', False), ('success', 1), ('stale', True),
    ('expires_at', '2020-01-01T10:00:00+08:00'), ('source', 'Other'), ('data_source', 'Other'),
    ('temperature_estimated', True), ('temperature_unit', 'F'), ('precipitation_unit', 'in'),
    ('longitude', True), ('latitude', None), ('latitude', '29.27'), ('longitude', float('nan')),
    ('latitude', float('inf')), ('longitude', 116.6), ('latitude', 29.41),
    ('hourly', None), ('hourly_units', {}), ('hourly', {}),
])
def test_reject_unverified_snapshots(key, value):
    unavailable(normalized(dict(batch(), **{key: value})))


def test_offset_checked_on_both_sides_of_limit():
    sample = batch()
    sample.update(longitude=116.2, latitude=29.4048)
    assert valid(normalized(sample))
    sample['latitude'] = 29.405
    unavailable(normalized(sample))
    sample['latitude'] = 29.27
    assert normalized(sample)['offset_km'] == 0


@pytest.mark.parametrize('change', ['late', 'early', 'duplicate', 'swap', 'extra', 'short', 'unit', 'minute'])
def test_reject_ambiguous_timestamps(change):
    sample = batch()
    t = sample['hourly']['time']
    if change in ('late', 'early'):
        sample = batch(at=AT+(HOUR if change == 'late' else -HOUR))
    elif change == 'duplicate':
        t[2] = t[1]
    elif change == 'swap':
        t[2], t[3] = t[3], t[2]
    elif change == 'extra':
        t.append(t[-1])
    elif change == 'short':
        t.pop()
    elif change == 'unit':
        sample['hourly_units']['time'] = 'unixtime'
    else:
        t[0] = t[0][:-2]+'01'
    unavailable(normalized(sample))


def test_only_normalized_fields_can_pass_the_second_check():
    x = normalized()
    core = {k: v for k, v in x.items() if k in {
        'available', 'source', 'schema', 'reference', 'offset_km', 'generated_at', 'expires_at', 'issued_at', 'timeline'
    }}
    for row in core['timeline']:
        row.pop('condition')
        row.pop('risk_level')
    assert valid(core)
    for key in core:
        assert not valid({k:v for k,v in core.items() if k!=key})
    for key, bad in (
        ('issued_at', core['generated_at']), ('schema', 'older'), ('available', 1),
        ('source', 'other'), ('reference', 'other'), ('offset_km', 15.001),
        ('generated_at', '2024-02-29T15:37:11Z'), ('generated_at', '2024-02-29T23:37:11.1+08:00'),
        ('expires_at', '2024-03-01T00:00:01+08:00'), ('extra', 'x'), ('peak', {'extra': False}),
        ('rain_windows', []), ('rain_probability_threshold', False), ('is_mock', True),
    ):
        assert not valid(dict(core, **{key: bad}))
    for key, bad in (('temperature', False), ('precipitation_probability', '99'),
                     ('precipitation_mm', -1), ('end', core['timeline'][2]['end']),
                     ('condition', '晴'), ('extra', True)):
        clone = deepcopy(core)
        clone['timeline'][0][key] = bad
        assert not valid(clone)


@pytest.mark.parametrize('n', [0, 25, 47, 49, False, True, None, 6.5, '24'])
def test_duration_rejected_before_request(n):
    unavailable(weather_service.WeatherService().get_short_term_nowcast(hours=n))


@pytest.mark.parametrize('point', ['116.20,not-a-number', '116.20,28.89', '116.81,29.27', 'nan,29.27',
                                   '116,29,0', '116,inf', '110000', True, False, [], '  '])
def test_no_substitution_for_invalid_server_reference(point):
    service = weather_service.WeatherService()
    service.canonical_location = point
    unavailable(service.get_short_term_nowcast('116.21,29.22'))


@pytest.mark.parametrize('hours', [24, 48])
def test_service_calls_only_server_reference_and_once(monkeypatch, hours):
    calls = []
    def request(url, **params):
        calls.append((url, params))
        return SimpleNamespace(status_code=200, json=lambda: batch(hours))
    monkeypatch.setattr(weather_service.requests, 'get', request)
    monkeypatch.setattr(time_utils, 'utcnow', lambda: AT)
    service = weather_service.WeatherService()
    service.canonical_location = None
    service.default_location = '116.20,29.27'
    data = service.get_short_term_nowcast('116.21,29.22', hours=hours)
    assert valid(data, hours=hours) and len(calls) == 1
    url, kwargs = calls[0]
    assert url == 'https://api.open-meteo.com/v1/forecast'
    assert kwargs['allow_redirects'] is False
    q = kwargs['params']
    assert (q['longitude'], q['latitude']) == POINT and q['forecast_hours'] == hours + 1
    assert q['timezone'] == 'Asia/Shanghai' and q['timeformat'] == 'iso8601'
    assert '116.21' not in str(calls) and '29.22' not in str(calls)


def test_service_does_not_copy_exception_or_raw_payload(monkeypatch, caplog):
    service = weather_service.WeatherService()
    service.canonical_location = '116.2,29.27'
    monkeypatch.setattr(time_utils, 'utcnow', lambda: AT)
    def broken(*args, **kwargs):
        raise weather_service.requests.Timeout('private-marker')
    for call in (broken, lambda *a, **k: SimpleNamespace(status_code=302),
                 lambda *a, **k: SimpleNamespace(status_code=200, json=lambda: {'x': 'private-marker'})):
        monkeypatch.setattr(weather_service.requests, 'get', call)
        x = service.get_short_term_nowcast('private-marker')
        unavailable(x)
        assert 'private-marker' not in str(x) + caplog.text
