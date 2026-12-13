import json
from datetime import timedelta
from core.heat_inputs import LOCAL
from pathlib import Path
from unittest.mock import MagicMock

from core.time_utils import today_local, utcnow


def _response(payload, status_code=200):
    from email.utils import format_datetime
    response = MagicMock()
    response.headers = {'Date': format_datetime(utcnow(), usegmt=True), 'Content-Type': 'application/json'}
    response.status_code = status_code
    response.json.return_value = payload
    return response


def test_openmeteo_current_weather_contract_marks_source_and_uncertainty(app, monkeypatch):
    with app.app_context():
        from services.weather_service import WeatherService
        import services.weather_service as weather_module

        service = WeatherService()
        monkeypatch.setattr(service, '_get_location', lambda city: '116.20,29.27')
        monkeypatch.setattr(service, '_parse_lon_lat', lambda location: (116.20, 29.27))

        calls = []

        def fake_get(url, params=None, timeout=None, **kwargs):
            assert kwargs['allow_redirects'] is False
            calls.append((url, params or {}, timeout))
            return _response({
                'timezone': 'Asia/Shanghai', 'utc_offset_seconds': 28800,
                'latitude': 29.279436, 'longitude': 116.23272,
                'current_units': {'time': 'iso8601', 'temperature_2m': '°C', 'relative_humidity_2m': '%',
                                  'wind_speed_10m': 'km/h', 'surface_pressure': 'hPa', 'weather_code': 'wmo code'},
                'daily_units': {'time': 'iso8601', 'temperature_2m_min': '°C', 'temperature_2m_max': '°C',
                                'precipitation_probability_max': '%', 'weather_code': 'wmo code'},
                'current': {
                    'time': utcnow().astimezone(LOCAL).replace(tzinfo=None).isoformat(timespec='minutes'),
                    'temperature_2m': 33.4,
                    'relative_humidity_2m': 66,
                    'surface_pressure': 1008,
                    'weather_code': 1,
                    'wind_speed_10m': 4.2,
                },
                'daily': {
                    'time': [today_local().isoformat()],
                    'temperature_2m_max': [37.1],
                    'temperature_2m_min': [26.2],
                },
            })

        monkeypatch.setattr(weather_module.requests, 'get', fake_get)

        result = service._get_openmeteo_weather('都昌')

    assert result['data_source'] == 'Open-Meteo'
    assert result['is_mock'] is False
    assert result['aqi'] is None
    assert result['pm25'] is None
    assert result['air_quality_available'] is False
    assert result['temperature_range_source'] == 'daily'
    assert result['temperature_range_confidence'] == 'high'
    assert calls[0][1]['timezone'] == 'Asia/Shanghai'
    assert 'temperature_2m,relative_humidity_2m' in calls[0][1]['current']


def test_openmeteo_daily_forecast_contract_uses_no_sdk_or_live_network(app, monkeypatch):
    with app.app_context():
        from services.weather_service import WeatherService
        import services.weather_service as weather_module

        service = WeatherService()
        monkeypatch.setattr(service, '_get_location', lambda city: '116.20,29.27')
        monkeypatch.setattr(service, '_parse_lon_lat', lambda location: (116.20, 29.27))

        def fake_get(url, params=None, timeout=None, **kwargs):
            assert kwargs['allow_redirects'] is False
            assert url == 'https://api.open-meteo.com/v1/forecast'
            assert params['timezone'] == 'Asia/Shanghai'
            assert 'temperature_2m_max' in params['daily']
            return _response({
                'timezone': 'Asia/Shanghai', 'utc_offset_seconds': 28800,
                'latitude': 29.279436, 'longitude': 116.23272,
                'current_units': {'time': 'iso8601', 'temperature_2m': '°C', 'relative_humidity_2m': '%',
                                  'wind_speed_10m': 'km/h', 'surface_pressure': 'hPa', 'weather_code': 'wmo code'},
                'daily_units': {'time': 'iso8601', 'temperature_2m_min': '°C', 'temperature_2m_max': '°C',
                                'precipitation_probability_max': '%', 'weather_code': 'wmo code'},
                'daily': {
                    'time': [today_local().isoformat(), (today_local() + timedelta(days=1)).isoformat()],
                    'temperature_2m_max': [36.0, 35.0],
                    'temperature_2m_min': [26.0, 25.0],
                    'precipitation_probability_max': [30, 45],
                    'weather_code': [1, 61],
                },
            })

        monkeypatch.setattr(weather_module.requests, 'get', fake_get)

        result = service._get_openmeteo_forecast('都昌', days=2)

    assert [row['data_source'] for row in result] == ['Open-Meteo', 'Open-Meteo']
    assert result[0]['date'] == today_local().isoformat()
    assert result[0]['temperature_mean'] == 31.0
    assert result[0]['is_mock'] is False
    assert result[1]['condition'] == '小雨'


def test_multimodel_forecast_contract_preserves_provider_names(app, monkeypatch):
    from services import weather_service as module
    from core.weather_evidence import point_hash

    point, now = '116.20,29.27', utcnow()
    monkeypatch.setattr(module, 'utcnow', lambda: now)
    common = {
        'forecast_point_hash': point_hash(point), 'temperature_unit': '°C', 'is_mock': False,
        'date': now.astimezone(LOCAL).date().isoformat(), 'update_time': now.isoformat(),
    }
    first = dict(common, temperature_max=37, temperature_min=27, temperature_mean=32,
                 data_source='QWeather', update_time_kind='provider')
    second = dict(common, temperature_max=35, temperature_min=25, temperature_mean=30,
                  data_source='Open-Meteo', update_time_kind='retrieved',
                  grid_latitude=29.279436, grid_longitude=116.23272)
    with app.app_context():
        service = module.WeatherService()
        service.canonical_location = point
        merged = service._merge_multimodel_forecast([first], [second], days=1)

    assert len(merged) == 1
    row = merged[0]
    assert row['model_count'] == 2
    assert row['model_names'] == ['QWeather', 'Open-Meteo']
    assert row['data_source'] == 'QWeather+Open-Meteo'
    assert row['comparison_only'] is True and row['max_gap_c'] == row['min_gap_c'] == 2
    assert row['by_provider']['Open-Meteo']['min_c'] == 25
    assert row['by_provider']['QWeather']['max_c'] == 37
    assert not any(key.startswith(('temperature_ensemble', 'predictability')) for key in row)


def test_qweather_production_guard_rejects_non_finite_temperature():
    from core.weather import is_qweather_online_weather, weather_source_label

    observed_at = utcnow().isoformat()
    assert is_qweather_online_weather({
        'temperature': 31,
        'data_source': 'QWeather',
        'is_mock': False,
        'observed_at': observed_at,
    }) is True
    assert is_qweather_online_weather({
        'temperature': 'NaN',
        'data_source': 'QWeather',
        'is_mock': False,
        'observed_at': observed_at,
    }) is False
    assert is_qweather_online_weather({
        'temperature': float('inf'),
        'data_source': 'QWeather',
        'is_mock': False,
        'observed_at': observed_at,
    }) is False
    assert is_qweather_online_weather({
        'temperature': 31,
        'data_source': 'QWeather',
        'is_mock': False,
    }) is False
    missing_provenance = {
        'temperature': 31,
        'is_mock': False,
    }
    assert weather_source_label(missing_provenance) == ''
    assert is_qweather_online_weather(missing_provenance) is False


def test_dlnm_profile_contract_is_frozen_json_artifact():
    profile_path = Path('data/models/final_single_model_ar1_profile.json')
    assert profile_path.exists()

    profile = json.loads(profile_path.read_text(encoding='utf-8'))

    assert isinstance(profile.get('curve'), list)
    assert len(profile['curve']) >= 10
    assert {'temp', 'rr', 'rr_low', 'rr_high'}.issubset(profile['curve'][0])
    assert all(pt['rr_low'] <= pt['rr'] <= pt['rr_high'] for pt in profile['curve'])
    assert isinstance(profile.get('mmt'), (int, float))
    assert isinstance(profile.get('max_lag'), int)
    assert isinstance(profile.get('max_lag_cold'), int)
    assert profile.get('source')


def test_clinical_protocol_v3_integrity_and_claim_ceiling():
    import hashlib
    from core.status_content import FORBIDDEN_TERMS

    from services.clinic_protocol import matches_code
    assert json.loads(Path('data/models/clinical_action_thresholds_v2.json').read_text())['status'] == 'retired'
    assert matches_code() is True
    calib_path = Path('data/models/clinic_protocol_v3.json')
    assert calib_path.exists()
    raw_text = calib_path.read_text(encoding='utf-8')
    payload = json.loads(raw_text)

    expected_sha = payload['integrity']['payload_sha256']
    clean_payload = {k: v for k, v in payload.items() if k != 'integrity'}
    actual_sha = hashlib.sha256(
        json.dumps(clean_payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    ).hexdigest()
    assert actual_sha == expected_sha

    actual_fp_sha = hashlib.sha256(
        json.dumps(payload['frozen_parameters'], ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
    ).hexdigest()
    assert actual_fp_sha == payload['frozen_parameters_sha256']

    assert payload.get('claim_ceiling')
    assert 'FORBIDDEN_TERMS' not in payload
    for term in FORBIDDEN_TERMS:
        assert term.lower() not in raw_text.lower()


def test_warning_service_never_infers_cap_from_color_and_tracks_missing_fields(app, monkeypatch):
    from datetime import datetime, timezone
    import services.warning_service as ws

    with app.app_context():
        app.config['QWEATHER_API_BASE'] = 'https://mock-qweather.local/v7'
        app.config['QWEATHER_CANONICAL_LOCATION'] = '116.20,29.27'
        monkeypatch.setattr(ws, 'utcnow', lambda: datetime(2026, 7, 15, 3, tzinfo=timezone.utc))
        monkeypatch.setattr(ws, 'is_qweather_configured', lambda: True)
        monkeypatch.setattr(ws, 'get_qweather_request_headers', lambda api_base=None: {})
        monkeypatch.setattr(ws, 'reserve_qweather_request', lambda _name: True)
        monkeypatch.setattr(ws, 'get_qweather_redis_client', lambda: None)
        monkeypatch.setattr(ws, '_LOCAL_WARNING_CACHE', {})
        alert = {
            'senderName': '测试气象台', 'color': {'code': 'red'}, 'eventType': {'name': '高温'},
            'issuedTime': '2026-07-15T10:00:00+08:00', 'effectiveTime': '2026-07-15T10:00:00+08:00',
            'expireTime': '2026-07-15T12:00:00+08:00', 'headline': '测试预警', 'messageType': {'code': 'alert'},
        }
        monkeypatch.setattr(ws.requests, 'get', lambda *args, **kwargs: _response({
            'metadata': {'zeroResult': False, 'attributions': ['合成来源']},
            'alerts': [dict(alert, id='a'), dict(alert, id='b', severity='moderate')],
        }))
        first, second = ws.get_qweather_warnings('都昌')

    assert first['level'] == '红色' and first['severity'] == 'Unknown'
    assert first['cap_provenance']['severity_source'] == 'default_unknown'
    assert first['cap_provenance']['imputed_fields'] == ['severity', 'certainty', 'urgency']
    assert first['cap_provenance']['has_imputed_fields'] is True
    assert second['level'] == '红色' and second['severity'] == 'Moderate'
    assert second['cap_provenance']['severity_source'] == 'upstream_cap'


def test_transparency_page_names_openmeteo_attribution(client):
    response = client.get('/transparency')

    assert response.status_code == 200
    assert 'Open-Meteo' in response.get_data(as_text=True)
