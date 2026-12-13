"""仅使用合成上游报文，核对公开点、时钟、单位和可独立失效的天气字段。"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json

import pytest
import requests

from core.heat_inputs import LOCAL
from core.hourly_reference_points import POINTS
from core.weather_evidence import point_hash
from services import weather_service as module

NOW = datetime(2026, 8, 27, 23, 17, tzinfo=LOCAL)
POINT = '116.20,29.27'


class Response:
    def __init__(self, value, *, at=NOW):
        self.status_code = 200
        self.headers = {
            'Content-Type': 'application/json; charset=utf-8',
            'Date': format_datetime(at.astimezone(timezone.utc), usegmt=True),
        }
        self.value = value

    def json(self):
        return deepcopy(self.value)


@pytest.fixture
def site(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail('未预先封闭的网络调用')

    monkeypatch.setattr(module.requests, 'get', unexpected)
    monkeypatch.setattr(module, '_record_external_api_timing', lambda *_args: None)
    monkeypatch.setattr(module, 'reserve_qweather_request', lambda _kind: True)
    monkeypatch.setattr(module, 'today_local', lambda: NOW.date())
    monkeypatch.setattr(module, 'utcnow', lambda: NOW)
    service = module.WeatherService()
    service.api_base_url = 'https://unit.invalid/v7'
    service.qweather_key = 'offline-fixture'
    service.canonical_location = POINT
    return service


def om_payload(lon=116.23, lat=29.28):
    clock = NOW.replace(minute=0)
    return {
        'longitude': lon, 'latitude': lat, 'timezone': 'Asia/Shanghai', 'utc_offset_seconds': 28800,
        'daily_units': {'time': 'iso8601', 'temperature_2m_max': '°C', 'temperature_2m_min': '°C',
                        'precipitation_probability_max': '%', 'weather_code': 'wmo code'},
        'daily': {
            'time': [(NOW.date() + timedelta(days=i)).isoformat() for i in range(7)],
            'temperature_2m_max': [0, 35, 34, 32, 30, 25, 23],
            'temperature_2m_min': [0, 29, 28, 25, 24, 20, 19],
            'precipitation_probability_max': [0, 30, 75, 90, 0, 0, 100],
            'weather_code': [0, 1, 51, 53, 55, 82, 99],
        },
        'current_units': {'time': 'iso8601', 'temperature_2m': '°C', 'wind_speed_10m': 'km/h',
                          'relative_humidity_2m': '%', 'surface_pressure': 'hPa', 'weather_code': 'wmo code'},
        'current': {'time': '2026-08-27T23:15', 'temperature_2m': 0, 'relative_humidity_2m': 0,
                    'wind_speed_10m': 36, 'surface_pressure': 1005, 'weather_code': 0},
        'hourly_units': {'time': 'iso8601', 'temperature_2m': '°C', 'precipitation_probability': '%',
                         'precipitation': 'mm', 'weather_code': 'wmo code'},
        'hourly': {
            'time': [(clock + timedelta(hours=i)).strftime('%Y-%m-%dT%H:%M') for i in range(7)],
            'temperature_2m': [0, 2, 4, 6, 8, 10, 12],
            'precipitation_probability': [100, 0, 40, 70, 39.999, 85, 0],
            'precipitation': [100, 0, 0, 3.2, 0, 1.8, 0],
            'weather_code': [99, 0, 0, 61, 1, 95, 1],
        },
    }


def serve(monkeypatch, response):
    calls = []

    def fetch(url, **kwargs):
        calls.append((url, kwargs))
        return response

    monkeypatch.setattr(module.requests, 'get', fetch)
    return calls


def q_daily():
    return {
        'code': '200', 'updateTime': NOW.isoformat(),
        'daily': [
            {
                'fxDate': (NOW.date() + timedelta(days=i)).isoformat(), 'tempMin': '0', 'tempMax': '0',
                'textDay': '晴', 'windSpeedDay': '36', 'windDirDay': '北风', 'humidity': '0',
                'precip': '0.2', 'pop': '95', 'uvIndex': '0', 'sunrise': '05:35', 'sunset': '18:50',
            } for i in range(7)
        ],
    }


@pytest.mark.parametrize('code', sorted(POINTS))
def test_public_reference_does_not_forward_city_or_alias(site, monkeypatch, code):
    point = POINTS[code]
    response = Response(om_payload(point.lon + .005, point.lat + .004))
    calls = serve(monkeypatch, response)
    result = site.get_openmeteo_daily_forecast('not-a-public-code', days=7, reference_code=code)
    assert result['success'] and len(calls) == 1
    url, opts = calls[0]
    assert url == 'https://api.open-meteo.com/v1/forecast'
    assert opts['allow_redirects'] is False and opts['headers']['Cache-Control'] == 'no-cache'
    assert opts['params']['longitude'] == point.lon and opts['params']['latitude'] == point.lat
    assert 'not-a-public-code' not in json.dumps([calls, result])
    assert opts['params']['timezone'] == 'Asia/Shanghai' and opts['params']['cell_selection'] == 'land'
    meta = result['meta']
    assert meta['location'] == point.name and meta['reference_code'] == code
    assert meta['location_code'] == f'{point.lon},{point.lat}'
    assert meta['forecast_point_hash'] == point_hash(meta['location_code'])
    assert meta['update_time'] == NOW.isoformat() and meta['update_time_kind'] == 'retrieved'
    assert all(row['forecast_point_hash'] == meta['forecast_point_hash'] for row in result['daily'])
    row = result['daily'][0]
    assert row['grid_longitude'] == response.value['longitude'] != point.lon
    assert row['grid_latitude'] == response.value['latitude'] != point.lat
    assert row['temperature_min'] == row['temperature_max'] == row['temperature_mean'] == 0
    assert row['temperature_mean_kind'] == 'midpoint' and row['temperature_unit'] == '°C'
    assert row['precip_probability'] == 0 and row['precip_probability_unit'] == '%'
    assert row['precip_probability_kind'] == 'hourly_max' and row['precipitation_mm'] is None
    assert row['condition'] == '晴' and row['condition_night'] is None
    assert result['daily'][4]['condition'] == '强毛毛雨'


@pytest.mark.parametrize('code', ['', 'unknown', 'duchang ', POINT, 'DUCHANG', False, 0, {}, ['duchang']])
def test_unknown_reference_never_becomes_canonical(site, code):
    assert site._get_openmeteo_forecast(reference_code=code) == []
    result = site.get_openmeteo_daily_forecast(reference_code=code)
    assert not result['success'] and result['daily'] == []
    assert result['meta']['error'] == 'invalid_reference' and result['meta']['location_code'] is None


@pytest.mark.parametrize('days', [0, 8, -1, '7', 7.1, True, False, None])
def test_invalid_day_request_issues_no_calls(site, days):
    assert site.get_weather_forecast(days=days) == []


def test_county_query_does_not_use_caller_coordinates(site, monkeypatch):
    calls = serve(monkeypatch, Response(om_payload()))
    site.canonical_location = ''
    site.default_location = POINT
    result = site.get_openmeteo_daily_forecast(city='0.1,0.2')
    assert result['success'] and len(calls) == 1
    assert result['meta']['location_code'] == POINT
    assert calls[0][1]['params']['longitude'] == 116.20
    assert calls[0][1]['params']['latitude'] == 29.27
    assert site._get_location('0.1,0.2') == POINT


@pytest.mark.parametrize(('header', 'value'), [
    ('Date', None), ('Date', 'unknown'), ('Date', 'Thu, 27 Aug 2026 15:17:00'),
    ('Date', 'Thu, 27 Aug 2026 23:17:00 +0800'), ('Date', 'Thu, 27 Aug 2026 15:12:00 GMT'),
    ('Date', 'Thu, 27 Aug 2026 15:22:00 GMT'), ('Age', '-1'), ('Age', '300'),
    ('Age', ' 20'), ('Age', '3.1'), ('Age', True), ('Warning', '110 response stale'),
    ('Content-Type', 'text/html'), ('Content-Type', None),
])
def test_reject_stale_or_unverifiable_http_for_all_om_products(site, monkeypatch, header, value):
    response = Response(om_payload())
    if value is None:
        response.headers.pop(header)
    else:
        response.headers[header] = value
    serve(monkeypatch, response)
    assert not site.get_openmeteo_daily_forecast()['success']
    assert site._get_openmeteo_weather() is None
    assert site.get_short_term_nowcast()['timeline'] == []


@pytest.mark.parametrize(('field', 'value'), [
    ('longitude', 116.42), ('latitude', 30), ('latitude', 29.45), ('latitude', True),
    ('longitude', float('nan')), ('longitude', '116.20'), ('timezone', 'UTC'),
    ('utc_offset_seconds', 0), ('utc_offset_seconds', 28800.0), ('data_source', 'QWeather'),
    ('is_mock', True), ('is_demo', True), ('is_stale', True), ('error', True),
])
def test_foreign_grid_or_bad_source_cannot_relabel_a_forecast(site, monkeypatch, field, value):
    data = om_payload()
    data[field] = value
    serve(monkeypatch, Response(data))
    assert not site.get_openmeteo_daily_forecast()['success']
    assert site._get_openmeteo_weather() is None
    assert site.get_short_term_nowcast()['timeline'] == []


@pytest.mark.parametrize('status', [301, 404, 500])
def test_http_failure_does_not_follow_redirects(site, monkeypatch, status):
    response = Response(om_payload())
    response.status_code = status
    calls = serve(monkeypatch, response)
    assert not site.get_openmeteo_daily_forecast()['success']
    assert site._get_openmeteo_weather() is None
    assert site.get_short_term_nowcast()['timeline'] == []
    assert len(calls) == 3 and all(not opts['allow_redirects'] for _, opts in calls)


@pytest.mark.parametrize('exc', [requests.Timeout, requests.ConnectionError, RecursionError, ValueError])
def test_om_does_not_return_exception_payloads(site, monkeypatch, exc, caplog):
    def failed(*args, **kwargs):
        raise exc('do-not-echo-upstream-detail')

    monkeypatch.setattr(module.requests, 'get', failed)
    results = [site.get_openmeteo_daily_forecast(), site._get_openmeteo_weather(), site.get_short_term_nowcast()]
    assert not results[0]['success'] and results[1] is None and not results[2]['available']
    assert 'do-not-echo-upstream-detail' not in caplog.text + json.dumps(results)


def test_hourly_intervals_preserve_midnight_zeroes_and_endpoint_semantics(site, monkeypatch):
    calls = serve(monkeypatch, Response(om_payload()))
    output = site.get_short_term_nowcast()
    assert output['available'] and output['issued_at'] is None
    assert output['product'] == 'hourly_forecast' and output['update_time_kind'] == 'retrieved'
    assert output['fetched_at'] == output['started_at'] == NOW.isoformat()
    assert output['expires_at'] == '2026-08-27T23:47:00+08:00'
    assert output['weather_point_hash'] == point_hash(POINT)
    assert calls[0][1]['params']['forecast_hours'] == 7
    rows = output['timeline']
    assert len(rows) == 6 and output['replay']['total_frames'] == 6
    assert rows[0]['time'] == '2026-08-27T23:00:00+08:00'
    assert rows[0]['end'] == rows[1]['time'] == '2026-08-28T00:00:00+08:00'
    assert rows[0]['precipitation_probability'] == rows[0]['temperature'] == rows[0]['precipitation_mm'] == 0
    assert rows[0]['condition'] == '晴' and rows[0]['condition_time'] == rows[0]['end']
    assert rows[2]['temperature'] == 4 and rows[2]['precipitation_mm'] == 3.2
    assert [x['risk_level'] for x in rows] == ['低', '中', '高', '低', '高', '低']
    assert output['peak'] == rows[4]
    assert output['rain_windows'] == [
        {'start_time': rows[1]['time'], 'end_time': rows[2]['end'], 'max_probability': 70},
        {'start_time': rows[4]['time'], 'end_time': rows[4]['end'], 'max_probability': 85},
    ]
    assert output['rain_window'] == output['rain_windows'][0]
    json.dumps(output, allow_nan=False)


@pytest.mark.parametrize('hours', [0, -1, 25, True, '1', 6.5, None])
def test_bad_hour_request_never_fetches(site, hours):
    assert site.get_short_term_nowcast(hours=hours)['reason'] == 'invalid_hours'


@pytest.mark.parametrize('hours', [1, 6, 24])
def test_end_of_hour_closes_the_snapshot_before_ttl(site, monkeypatch, hours):
    clock = NOW.replace(minute=59, second=40)
    monkeypatch.setattr(module, 'utcnow', lambda: clock)
    data = om_payload()
    data['hourly'] = {
        'time': [(clock.replace(minute=0, second=0) + timedelta(hours=i)).strftime('%Y-%m-%dT%H:%M')
                 for i in range(hours + 1)],
        'precipitation_probability': [100] + [0] * hours,
    }
    serve(monkeypatch, Response(data, at=clock))
    result = site.get_short_term_nowcast(hours=hours)
    assert result['available'] and len(result['timeline']) == hours
    assert result['expires_at'] == '2026-08-28T00:00:00+08:00'
    assert result['peak']['precipitation_probability'] == 0 and not result['rain_windows']
    assert all(row['temperature'] is row['precipitation_mm'] is row['condition'] is None
               for row in result['timeline'])


@pytest.mark.parametrize('value', [None, True, float('inf'), float('nan'), -1, 101, '30'])
def test_missing_precipitation_probability_does_not_become_zero(site, monkeypatch, value):
    data = om_payload()
    data['hourly']['precipitation_probability'][3] = value
    serve(monkeypatch, Response(data))
    output = site.get_short_term_nowcast()
    assert not output['available'] and output['timeline'] == [] and 'peak' not in output


@pytest.mark.parametrize('field', ['time', 'precipitation_probability'])
@pytest.mark.parametrize('mode', ['missing', 'too_short', 'too_long', 'unit'])
def test_incomplete_time_or_rain_arrays_reject_the_whole_series(site, monkeypatch, field, mode):
    data = om_payload()
    if mode == 'missing':
        data['hourly'].pop(field)
    elif mode == 'unit':
        data['hourly_units'][field] = 'unsupported'
    elif mode == 'too_short':
        data['hourly'][field].pop()
    else:
        data['hourly'][field].append(data['hourly'][field][-1])
    serve(monkeypatch, Response(data))
    assert not site.get_short_term_nowcast()['available']


@pytest.mark.parametrize('replacement', ['2026-08-27T23:00', '2026-08-28T00:00+08:00', '2026-08-28T00:15'])
def test_replayed_or_misaligned_times_not_accepted(site, monkeypatch, replacement):
    data = om_payload()
    data['hourly']['time'][1] = replacement
    serve(monkeypatch, Response(data))
    assert not site.get_short_term_nowcast()['available']


def test_invalid_optional_fields_are_not_converted_to_zero(site, monkeypatch):
    data = om_payload()
    data['hourly_units']['temperature_2m'] = '°F'
    data['hourly']['precipitation'][1] = float('nan')
    data['hourly']['weather_code'][1] = 2.5
    serve(monkeypatch, Response(data))
    output = site.get_short_term_nowcast()
    assert output['available']
    first = output['timeline'][0]
    assert first['temperature'] is first['precipitation_mm'] is first['condition'] is None
    assert first['precipitation_probability'] == 0
    json.dumps(output, allow_nan=False)


def test_changing_local_hour_while_fetching_requires_a_new_snapshot(site, monkeypatch):
    day_end = NOW.replace(minute=59, second=59)
    received = day_end + timedelta(seconds=1)
    ticks = iter([day_end, received, day_end, received])
    monkeypatch.setattr(module, 'utcnow', lambda: next(ticks))
    serve(monkeypatch, Response(om_payload(), at=received))
    assert not site.get_short_term_nowcast()['available']
    assert not site.get_openmeteo_daily_forecast()['success']


def test_real_zero_and_optional_missing_inputs_remain_separate(site, monkeypatch):
    data = om_payload()
    data['current_units']['surface_pressure'] = 'atm'
    data['current_units']['relative_humidity_2m'] = 'ratio'
    data['daily_units']['temperature_2m_max'] = '°F'
    serve(monkeypatch, Response(data))
    current = site._get_openmeteo_weather()
    assert current['temperature'] == 0 and current['temperature_unit'] == '°C'
    assert current['wind_speed_ms'] == 10 and current['weather_condition'] == '晴'
    assert current['humidity'] is current['pressure'] is None
    assert current['temperature_max'] is current['temperature_min'] is None
    assert current['temperature_range_source'] == 'unavailable'
    assert current['aqi'] is None and not current['air_quality_available']
    assert current['observed_at_kind'] == 'model_valid_time'
    assert current['fetched_at'] != current['observed_at']


@pytest.mark.parametrize('key', ['precipitation_probability_max', 'weather_code'])
@pytest.mark.parametrize('mode', ['missing', 'empty', 'cell', 'short', 'wrong_unit', 'boolean', 'string', 'wrong_code'])
def test_only_verified_optional_readings_can_join_a_daily_array(site, monkeypatch, key, mode):
    data = om_payload()
    if mode == 'missing':
        data['daily'].pop(key)
        data['daily_units'].pop(key)
    elif mode == 'empty':
        data['daily'][key] = None
    elif mode == 'cell':
        data['daily'][key][0] = None
    elif mode == 'short':
        data['daily'][key].pop()
    elif mode == 'wrong_unit':
        data['daily_units'][key] = 'mm'
    else:
        data['daily'][key][0] = dict(boolean=False, string='1', wrong_code=101)[mode]
    serve(monkeypatch, Response(data))
    result = site.get_openmeteo_daily_forecast()
    if mode in ('missing', 'empty', 'cell'):
        assert result['success'] and len(result['daily']) == 7
        row = result['daily'][0]
        assert row['temperature_min'] == row['temperature_max'] == 0
        assert row['condition' if key == 'weather_code' else 'precip_probability'] is None
        if mode == 'cell':
            assert result['daily'][1]['condition' if key == 'weather_code' else 'precip_probability'] is not None
    else:
        assert not result['success'] and result['daily'] == []


@pytest.mark.parametrize('mode', ['empty', 'date_gap', 'foreign_units', 'nan', 'too_hot', 'reversal', 'tag'])
def test_required_daily_temperature_must_be_complete(site, monkeypatch, mode):
    data = om_payload()
    if mode == 'empty':
        data['daily']['temperature_2m_max'][2] = None
    elif mode == 'date_gap':
        data['daily']['time'][3] = data['daily']['time'][4]
    elif mode == 'foreign_units':
        data['daily_units']['temperature_2m_min'] = '°F'
    elif mode == 'tag':
        data['daily']['is_stale'] = True
    else:
        data['daily']['temperature_2m_max'][1] = dict(nan=float('nan'), too_hot=75, reversal=-1)[mode]
    serve(monkeypatch, Response(data))
    assert not site.get_openmeteo_daily_forecast()['success']


@pytest.mark.parametrize('mode', ['date_gap', 'no_stamp', 'stale', 'future', 'nan', 'mock', 'reversed', 'unknown_source'])
def test_bad_qweather_batch_never_passes_with_optional_data(site, monkeypatch, mode):
    data = q_daily()
    if mode == 'date_gap':
        data['daily'][3]['fxDate'] = data['daily'][4]['fxDate']
    elif mode == 'no_stamp':
        data.pop('updateTime')
    elif mode == 'stale':
        data['updateTime'] = (NOW - timedelta(hours=13)).isoformat()
    elif mode == 'future':
        data['updateTime'] = (NOW + timedelta(seconds=1)).isoformat()
    elif mode == 'mock':
        data['daily'][3]['is_mock'] = True
    elif mode == 'unknown_source':
        data['source'] = 'Other'
    else:
        data['daily'][1]['tempMax'] = 'nan' if mode == 'nan' else '-1'
    serve(monkeypatch, Response(data))
    assert not site.get_qweather_daily_forecast()['success']


def test_qweather_uses_documented_daily_amount_instead_of_unverified_pop(site, monkeypatch):
    data = q_daily()
    data['daily'][1] = {'fxDate': data['daily'][1]['fxDate'], 'tempMin': '-2', 'tempMax': '5'}
    data['daily'][2].update(textDay='12345', windSpeedDay='nan', humidity=101, uvIndex=False,
                            precip='not-a-number', sunrise='28:15', sunset='23:61')
    data['fxLink'] = 'https://unit.invalid/?not-a-public-weather-page'
    calls = serve(monkeypatch, Response(data))
    result = site.get_qweather_daily_forecast('not-a-public-city')
    assert result['success'] and calls[0][1]['allow_redirects'] is False
    assert calls[0][1]['params'] == {'location': POINT}
    assert 'fx_link' not in result['meta'] and 'not-a-public-city' not in json.dumps(result)
    first, second, third = result['daily'][:3]
    assert first['precipitation_mm'] == 0.2 and first['precipitation_unit'] == 'mm'
    assert first['precip_probability'] is first['precip_probability_kind'] is None
    assert first['uv_index'] == first['temperature_mean'] == first['humidity'] == 0
    assert first['sunrise'] == '05:35' and first['sunset'] == '18:50'
    assert first['wind_speed'] == 36 and first['wind_speed_unit'] == 'km/h'
    assert second['temperature_mean'] == 1.5 and second['temperature_min'] == -2
    for row in (second, third):
        assert row['humidity'] is row['wind_speed'] is row['precipitation_mm'] is row['uv_index'] is None
        assert not row['condition'] and not row['sunrise'] and not row['sunset']


@pytest.mark.parametrize('mode', ['disabled', 'invalid'])
def test_explicit_disabled_does_not_reactivate_old_key(site, mode):
    site.qweather_auth_mode = mode
    assert not site._qweather_is_configured()
    assert not site.get_qweather_daily_forecast()['success']


@pytest.mark.parametrize('mode', ['single', 'missing', 'foreign', 'stale', 'duplicate', 'valid'])
def test_legacy_comparison_never_manufactures_uncertainty(site, monkeypatch, mode):
    serve(monkeypatch, Response(q_daily()))
    first = site.get_qweather_daily_forecast()['daily']
    serve(monkeypatch, Response(om_payload()))
    second = site.get_openmeteo_daily_forecast()['daily']
    if mode == 'single':
        first = []
    elif mode == 'missing':
        second.pop(1)
    elif mode == 'foreign':
        first[1]['forecast_point_hash'] = point_hash('another-public-point')
    elif mode == 'stale':
        for row in second:
            row['update_time'] = (NOW - timedelta(hours=13)).isoformat()
    elif mode == 'duplicate':
        first[2] = first[1]
    combined = site._merge_multimodel_forecast(first, second)
    if mode != 'valid':
        assert combined == []
        return
    assert len(combined) == 7
    assert combined[0]['by_provider']['QWeather']['max_c'] == 0
    assert combined[0]['by_provider']['Open-Meteo']['min_c'] == 0
    assert combined[1]['max_gap_c'] == 35 and combined[1]['min_gap_c'] == 29
    assert all(row['comparison_only'] and 'temperature_max' not in row
               and 'temperature_ensemble_p50' not in row and 'predictability_score' not in row
               for row in combined)


def current(**changes):
    return {
        'data_source': 'QWeather', 'observed_at': NOW.isoformat(), 'temperature': 21,
        'temperature_unit': '°C', 'humidity': 40, 'is_mock': False,
        'temperature_min': 16, 'temperature_max': 35, 'temperature_estimated': False,
        'temperature_range_source': 'daily', 'temperature_range_date': NOW.date().isoformat(),
        'temperature_range_updated_at': NOW.isoformat(), **changes,
    }


@pytest.mark.parametrize(('wind', 'unit', 'explicit', 'flag'), [
    (11, 'km/h', None, False), (36, 'km/h', None, False), (39.6, 'km/h', 11, True),
    (11, 'm/s', None, True), (11, None, None, False), (39.6, 'km/h', 39.6, False),
    (None, None, 11, True), (11, 'kn', 11, False),
])
def test_wind_uses_actual_units_before_comparing(site, wind, unit, explicit, flag):
    data = current(wind_speed=wind, wind_speed_unit=unit, wind_speed_ms=explicit)
    items = site.identify_extreme_weather(data)['conditions']
    wind_items = [row for row in items if row['type'] == '强风']
    assert bool(wind_items) == flag
    if flag:
        assert '11 m/s' in wind_items[0]['description']


def test_missing_temperature_or_missing_day_keep_only_their_independent_signals(site):
    expired = (NOW - timedelta(hours=18)).isoformat()
    data = current(observed_at=expired, temperature=0, humidity=95, wind_speed_ms=12)
    result = site.identify_extreme_weather(data)
    assert [item['type'] for item in result['conditions']] == ['高温', '温差过大']
    data = current(temperature_range_updated_at=expired, temperature=0, humidity=95)
    result = site.identify_extreme_weather(data)
    assert [item['type'] for item in result['conditions']] == ['低温', '高湿度']
    assert site.identify_extreme_weather(current(is_demo=True))['status'] == 'unavailable'
    assert site.identify_extreme_weather({})['is_extreme'] is None
    assert site.generate_weather_alert('private-annotation', {}) is None
    alert = site.generate_weather_alert('private-annotation', data)
    assert alert['is_official'] is False and alert['source'] == 'AppThreshold'
    assert 'private-annotation' not in json.dumps(alert) and '预警' not in alert['alert_level']


def test_old_methods_cannot_create_counts_or_correlations_from_nothing(site):
    assert site.analyze_weather_disease_correlation([], []) == {}
    result = site.calculate_risk_index({}, {'age': 88, 'has_chronic_disease': True})
    assert result['status'] == 'unavailable' and result['risk_level'] is result['risk_score'] is None


def test_rounding_cannot_cross_a_temperature_threshold(site):
    assert site._derive_temperature_range([0.001, 0.3, 4, 34.99])[:2] == (34.99, 0.001)
    assert not site.identify_extreme_weather(
        current(temperature_min=26, temperature_max=34.99)
    )['conditions']


@pytest.mark.parametrize('raw', ['Thu, 27 Aug 2026 15:17:00 GMT extra', 'Fri, 27 Aug 2026 15:17:00 GMT'])
def test_noncanonical_or_ambiguous_http_dates_are_rejected(site, monkeypatch, raw):
    source = Response(om_payload())
    source.headers['Date'] = raw
    serve(monkeypatch, source)
    assert not site.get_short_term_nowcast()['available']


def test_explicit_foreign_units_cannot_be_relabelled(site, monkeypatch):
    data = q_daily()
    data['daily'][2].update(precipitation_unit='inch', wind_speed_unit='mph')
    serve(monkeypatch, Response(data))
    result = site.get_qweather_daily_forecast()
    assert result['success']
    assert result['daily'][2]['precipitation_mm'] is None and result['daily'][2]['wind_speed'] is None
    data['unit'] = 'i'
    assert not site.get_qweather_daily_forecast()['success']
    data.pop('unit')
    data['daily'][4]['temperature_unit'] = '°F'
    assert not site.get_qweather_daily_forecast()['success']


def test_no_reporting_means_no_air_time_substitution(site, monkeypatch):
    data = {
        'metadata': {'tag': NOW.isoformat()},
        'indexes': [{'code': 'cn-mee', 'aqi': 100}],
        'pollutants': [{'code': 'pm2p5', 'concentration': {'unit': 'μg/m³', 'value': 19}}],
    }
    serve(monkeypatch, Response(data))
    assert site._get_qweather_air_quality(POINT) == {}
    data['validTime'] = NOW.isoformat()
    assert site._get_qweather_air_quality(POINT)['aqi'] == 100
    data['pollutants'][0]['is_mock'] = True
    assert site._get_qweather_air_quality(POINT) == {}
    data['pollutants'][0].pop('is_mock')
    data['validTime'] = (NOW - timedelta(hours=4)).isoformat()
    assert site._get_qweather_air_quality(POINT) == {}


def test_open_window_rule_does_not_round_across_a_threshold(site, monkeypatch):
    monkeypatch.setattr(module, 'is_air_quality_available', lambda row: True)
    below = site.evaluate_window_ventilation_gate({'aqi': 99.99999})
    assert below['allow_open_window'] and 'AQI 99.99999' in below['guidance_zh']
    at = site.evaluate_window_ventilation_gate({'aqi': 100})
    assert not at['allow_open_window'] and 'AQI 100' in at['guidance_zh']


def test_seven_day_provider_to_cache_then_explicit_archive(app, db_session, site, monkeypatch):
    """只封闭 HTTP 传输，从供应商格式穿过正式解析、缓存和归档路径。"""
    from core import weather
    from core.constants import DEFAULT_CITY_LABEL
    from core.db_models import ForecastCache, ForecastVintage
    from services import forecast_batches

    stamp = NOW.astimezone(timezone.utc)
    app.config.update(DEMO_MODE=False, QWEATHER_CANONICAL_LOCATION=POINT)
    monkeypatch.setattr(weather, 'utcnow', lambda: stamp)
    monkeypatch.setattr(weather, 'today_local', lambda: NOW.date())
    monkeypatch.setattr(weather, '_get_redis_client', lambda: None)
    monkeypatch.setattr(weather, 'get_weather_fetcher', lambda: site)
    monkeypatch.setattr(forecast_batches, 'utcnow', lambda: stamp + timedelta(minutes=1))
    upstream = q_daily()
    upstream['fxLink'] = 'https://www.qweather.com/en/weather/duchang.html'
    upstream['daily'][2].update(tempMin='-5', tempMax='8')
    calls = serve(monkeypatch, Response(upstream))
    rows, cached, meta = weather.get_qweather_forecast_with_cache(DEFAULT_CITY_LABEL)
    assert not cached and len(rows) == 7 and ForecastCache.query.count() == 1
    assert meta['fx_link'] == upstream['fxLink']
    assert ForecastVintage.query.count() == 0
    run = app.test_cli_runner()
    for expected in (7, 0):
        result = run.invoke(args=['archive-forecast', '--save'])
        assert result.exit_code == 0 and f'新增 {expected} 条' in result.output
    assert len(calls) == 1
    assert ForecastVintage.query.count() == 7
    payload = json.loads(ForecastVintage.query.filter_by(lead_day=2).one().payload_json)
    assert (payload['temperature_min'], payload['temperature_max']) == (-5, 8)
    assert 'fx_link' not in payload and 'location' not in payload
