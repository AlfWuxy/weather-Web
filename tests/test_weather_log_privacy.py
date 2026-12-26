"""使用合成供应商和真实 Flask 路由验证日志边界、回包与调用计时。"""
import logging
from unittest.mock import Mock

from flask import Flask, g
import pytest
import requests


CITY = 'synthetic-city-7ab24'
LOCATION = '117.86431,28.72549'
BODY = 'synthetic-provider-body-73ed9'
KEY = 'synthetic-provider-key-41eac'
CODE = 'synthetic-provider-code-9caf2'
TEMPERATURE = '18.73519'


def _private_logs(caplog):
    for marker in (CITY, *LOCATION.split(','), BODY, KEY, CODE, TEMPERATURE):
        assert marker not in caplog.text
    assert not any(record.exc_info or record.exc_text for record in caplog.records)


def _reply(payload=None, status=200):
    response = Mock(status_code=status, text=BODY)
    if isinstance(payload, Exception):
        response.json.side_effect = payload
    else:
        response.json.return_value = payload
    return response


def _check_timings(http, *expected):
    assert http.call_count == len(expected)
    assert all(call.kwargs['timeout'] == 10 for call in http.call_args_list)
    assert [(entry['service'], entry['status']) for entry in g.external_api_timings] == list(expected)
    assert all(entry['elapsed_ms'] >= 0 for entry in g.external_api_timings)


@pytest.fixture
def provider(monkeypatch, caplog):
    from services import warning_service, weather_service

    app = Flask(__name__)
    app.config.update(QWEATHER_API_BASE='https://weather.invalid/v7', QWEATHER_KEY=KEY,
                      QWEATHER_AUTH_MODE='api_key', QWEATHER_CANONICAL_LOCATION=LOCATION)
    http, budget = Mock(), Mock(return_value=True)
    monkeypatch.setattr(requests, 'get', http)
    monkeypatch.setattr(weather_service, 'reserve_qweather_request', budget)
    monkeypatch.setattr(warning_service, 'reserve_qweather_request', budget)
    monkeypatch.setattr(warning_service, 'get_qweather_redis_client', lambda: None)
    caplog.set_level(logging.DEBUG)
    with app.test_request_context():
        yield weather_service.WeatherService(), http, budget


def test_auth_error_log_label_preserves_exception_arguments():
    from services import qweather_auth as auth

    for code in auth._AuthCode:
        error = auth.QWeatherAuthError(code.value)
        assert error.args == (code.value,)
        assert str(error) == auth.qweather_error_log_label(error) == code.value

    for args in ((), (None,), ([BODY],), (f'qweather_jwt_sign_failed:{KEY}',), ('qweather_jwt_sign_failed', KEY)):
        error = auth.QWeatherAuthError(*args)
        assert error.args == args and str(error) == str(RuntimeError(*args))
        assert auth.qweather_error_log_label(error) == 'QWeatherAuthError'
    assert auth.qweather_error_log_label(ValueError(BODY)) == 'ValueError'


@pytest.mark.parametrize('known', [True, False], ids=['declared-code', 'unrecognized-text'])
def test_auth_diagnostics_across_weather_and_warning_paths(provider, monkeypatch, caplog, known):
    from services import qweather_auth, warning_service

    service, http, budget = provider
    service.use_openmeteo_fallback = False
    url = f'https://weather.invalid/v7?key={KEY}'
    if known:
        with pytest.raises(qweather_auth.QWeatherAuthError) as rejected:
            qweather_auth.validate_qweather_api_base(url, {'QWEATHER_AUTH_MODE': 'api_key'})
        error, expected = rejected.value, 'qweather_api_base_invalid'
        assert error.args == (expected,) and type(error.args[0]) is str
    else:
        error, expected = qweather_auth.QWeatherAuthError(url), 'QWeatherAuthError'
    error.__cause__ = OSError(BODY)
    auth = Mock(side_effect=error)
    monkeypatch.setattr(service, '_qweather_headers', auth)
    monkeypatch.setattr(warning_service, 'get_qweather_request_headers', auth)

    assert service.get_current_weather(CITY)['is_mock'] is True
    assert service._get_qweather_air_quality(LOCATION) == {}
    assert service._get_qweather_hourly_extremes(LOCATION) == (None, None, 'none')
    assert service._get_qweather_today_extremes(LOCATION) == (None, None)
    forecast = service.get_qweather_daily_forecast(CITY, days=1)
    assert forecast['success'] is False and forecast['daily'] == []
    assert forecast['meta']['error'] == str(error)
    assert len(service.get_weather_forecast(CITY, days=1)) == 1
    assert warning_service.get_qweather_warnings(CITY) == []
    assert auth.call_count == 7 and not http.called and not budget.called
    assert getattr(g, 'external_api_timings', []) == []

    diagnostics = [(r.levelno, r.getMessage()) for r in caplog.records if r.args == (expected,)]
    assert diagnostics == [
        (logging.WARNING, f'和风天气认证失败: {expected}，尝试备用API'),
        (logging.DEBUG, f'空气质量 v1 解析失败: {expected}'),
        (logging.DEBUG, f'获取和风 hourly 高低温失败: {expected}'),
        (logging.DEBUG, f'获取当日高低温失败（将回退估算）: {expected}'),
        (logging.WARNING, f'和风-only预报认证失败: {expected}'),
        (logging.WARNING, f'和风预报认证失败: {expected}'),
        (logging.WARNING, f'QWeather warning auth failed: {expected}'),
    ]
    _private_logs(caplog)


def test_current_keeps_request_details_and_measurements_out_of_logs(provider, caplog):
    service, http, budget = provider
    http.side_effect = [
        _reply({'code': '200', 'now': {'temp': TEMPERATURE, 'humidity': 67, 'windDir': BODY}}),
        _reply({'code': '200', 'daily': [{'tempMax': 22, 'tempMin': 5}]}),
        _reply({'indexes': [{'code': 'cn-mee', 'aqi': 16}]}),
    ]
    result = service.get_current_weather(CITY)
    assert (result['location'], result['temperature'], result['wind_dir'], result['aqi']) == (
        CITY, float(TEMPERATURE), BODY, 16,
    )
    _check_timings(http, ('qweather_now', 200), ('qweather_daily_for_now', 200), ('qweather_air_v1', 200))
    assert [call.args[0] for call in budget.call_args_list] == [
        'weather_now', 'weather_7d_current_range', 'airquality_v1_current',
    ]
    assert http.call_args_list[0].kwargs == {'headers': {'X-QW-Api-Key': KEY},
                                             'params': {'location': LOCATION}, 'timeout': 10}
    assert caplog.records
    _private_logs(caplog)


@pytest.mark.parametrize('payload', [ValueError(BODY), {'unexpected': BODY}, {'code': CODE}])
def test_current_rejects_untrusted_json_without_logging_it(provider, caplog, payload):
    service, http, _ = provider
    service.use_openmeteo_fallback = False
    http.return_value = _reply(payload)
    assert service.get_current_weather(CITY)['is_mock'] is True
    _check_timings(http, ('qweather_now', 200))
    _private_logs(caplog)


def test_daily_errors_keep_public_metadata_and_shared_fallback(provider, caplog):
    service, http, _ = provider
    service.use_openmeteo_fallback = False
    http.return_value = _reply({'code': CODE})
    result = service.get_qweather_daily_forecast(CITY, days=1)
    assert result == {'success': False, 'daily': [], 'meta': {
        'source': 'QWeather', 'location': CITY, 'location_code': LOCATION,
        'error': f'qweather_{CODE}', 'error_message': f'未知错误(代码:{CODE})',
    }}
    assert len(service.get_weather_forecast(CITY, days=1)) == 1
    _check_timings(http, ('qweather_forecast_only', 200), ('qweather_forecast', 200))
    _private_logs(caplog)


def test_daily_success_logs_counts_and_keeps_metadata_in_result(provider, caplog):
    service, http, _ = provider
    date = '2026-06-22'
    daily = _reply({'code': '200', 'fxLink': BODY, 'daily': [
        {'fxDate': date, 'tempMax': 23, 'tempMin': 10, 'humidity': 58},
    ]})
    http.side_effect = [daily, daily, _reply({'daily': {
        'time': [date], 'temperature_2m_max': [21], 'temperature_2m_min': [9],
    }})]
    assert service.get_qweather_daily_forecast(CITY, days=1)['meta']['fx_link'] == BODY
    assert service.get_weather_forecast(CITY, days=1)[0]['model_count'] == 2
    _check_timings(http, ('qweather_forecast_only', 200), ('qweather_forecast', 200),
                   ('openmeteo_forecast_daily', 200))
    assert 'days=1' in caplog.text
    _private_logs(caplog)


def test_unusable_fallback_location_skips_both_requests(provider, caplog):
    service, http, _ = provider
    service.qweather_key = ''
    service.canonical_location = CITY
    assert service.get_current_weather(CITY)['is_mock'] is True
    assert len(service.get_weather_forecast(CITY, days=1)) == 1
    assert not http.called
    _private_logs(caplog)


@pytest.mark.parametrize('method,args,timing', [
    ('_get_qweather_air_quality', (LOCATION,), 'qweather_air_v1'),
    ('_get_qweather_hourly_extremes', (LOCATION,), 'qweather_hourly_for_now'),
    ('_get_openmeteo_hourly_extremes', (117.8, 28.7), 'openmeteo_now_hourly'),
    ('_get_openmeteo_weather', (CITY,), 'openmeteo_now'),
    ('_get_openmeteo_forecast', (CITY,), 'openmeteo_forecast_daily'),
    ('get_short_term_nowcast', (CITY,), 'openmeteo_nowcast_hourly'),
])
def test_optional_weather_decoder_logs_only_error_type(provider, caplog, method, args, timing):
    service, http, _ = provider
    http.return_value = _reply(ValueError(BODY))
    getattr(service, method)(*args)
    _check_timings(http, (timing, 200))
    assert 'ValueError' in caplog.text
    _private_logs(caplog)


def test_warning_status_and_cache_failure_do_not_log_location_or_content(provider, monkeypatch, caplog):
    from services import warning_service

    _, http, budget = provider
    cache = Mock()
    cache.get.side_effect = cache.setex.side_effect = OSError(f'redis://test:{KEY}@weather.invalid')
    monkeypatch.setattr(warning_service, 'get_qweather_redis_client', lambda: cache)
    http.side_effect = [_reply(status=503), _reply({'code': '200', 'warning': [{'title': BODY}]})]

    assert warning_service.get_qweather_warnings(CITY) == []
    assert warning_service.get_qweather_warnings(CITY)[0]['raw'] == {'title': BODY}
    assert warning_service.get_qweather_warnings(CITY)[0]['title'] == BODY
    assert budget.call_count == 2
    _check_timings(http, ('qweather_warning_now', 503), ('qweather_warning_now', 200))
    assert '503' in caplog.text and 'OSError' in caplog.text
    _private_logs(caplog)


def test_warning_parse_failure_does_not_attach_traceback(provider, caplog):
    from services.warning_service import get_qweather_warnings

    _, http, _ = provider
    http.side_effect = [_reply(ValueError(BODY)), _reply([])]
    assert get_qweather_warnings(CITY) == []
    assert get_qweather_warnings(CITY) == []
    _check_timings(http, ('qweather_warning_now', 200), ('qweather_warning_now', 200))
    _private_logs(caplog)


def test_weather_cache_fallback_retains_response_on_provider_failure(app, db_session, caplog):
    from core import weather

    app.config.update(DEMO_MODE=False, CITY_LOCATION_MAP={CITY: LOCATION})
    service = Mock()
    for method in (service.get_current_weather, service.get_weather_forecast, service.get_qweather_daily_forecast):
        method.side_effect = OSError(BODY)
    weather.register_weather_fetcher(service)
    caplog.set_level(logging.DEBUG)
    assert weather.get_weather_with_cache(CITY) == ({}, False)
    assert weather.get_forecast_with_cache(CITY) == ([], False)
    assert weather.get_qweather_forecast_with_cache(CITY) == ([], False, {'source': 'QWeather', 'error': 'fetch_failed'})
    assert caplog.text.count('OSError') == 3
    _private_logs(caplog)


@pytest.mark.parametrize('path', ['/api/v1/forecast/7day', '/api/alert/comprehensive'])
def test_incomplete_forecast_routes_log_count_only(path, app, admin_client, monkeypatch, caplog):
    from blueprints.api import weather

    app.config['CITY_LOCATION_MAP'] = {CITY: LOCATION}
    dlnm = Mock()
    dlnm.calculate_rr.return_value = (1.0, {})
    monkeypatch.setattr('services.dlnm_risk_service.get_dlnm_service', lambda: dlnm)
    monkeypatch.setattr('services.community_risk_service.get_community_service', Mock())
    monkeypatch.setattr('services.forecast_service.get_forecast_service', Mock())
    monkeypatch.setattr(weather, 'get_weather_with_cache', lambda _: ({'data_source': 'QWeather', 'temperature': 18}, False))
    forecast = Mock(return_value=([{}], False, {'location_code': LOCATION, 'source': BODY}))
    monkeypatch.setattr(weather, 'get_qweather_forecast_with_cache', forecast)
    caplog.set_level(logging.DEBUG)
    response = admin_client.post(path, json={'city': CITY}, headers={'X-CSRF-Token': 'test-csrf-token'})
    assert response.status_code == 503 and response.json['error'] == 'forecast_data_incomplete'
    forecast.assert_called_once_with(CITY, days=7)
    assert 'count=1' in caplog.text
    _private_logs(caplog)


def test_risk_route_preserves_unknown_source_in_response_only(admin_client, monkeypatch, caplog):
    from blueprints.api import weather

    monkeypatch.setattr('services.forecast_service.get_forecast_service', Mock())
    monkeypatch.setattr(weather, 'get_qweather_forecast_with_cache', Mock(return_value=([], False, {})))
    monkeypatch.setattr(weather, 'get_weather_with_cache', Mock(return_value=({'source': BODY, 'is_mock': KEY}, False)))
    caplog.set_level(logging.DEBUG)
    response = admin_client.post('/api/forecast/7day', json={}, headers={'X-CSRF-Token': 'test-csrf-token'})
    assert response.status_code == 503
    assert response.json['weather_source'] == BODY and response.json['is_mock'] is True
    _private_logs(caplog)


@pytest.mark.parametrize('debug,path', [(True, '/api/forecast/daily'), (False, '/api/v1/dlnm/summary')])
def test_shared_error_response_preserves_details_setting_without_logging_chain(
        debug, path, app, admin_client, monkeypatch, caplog):
    def failed_service():
        try:
            raise ValueError(KEY)
        except ValueError as cause:
            raise RuntimeError(BODY) from cause

    app.config['DEBUG'] = debug
    monkeypatch.setattr('services.forecast_service.get_forecast_service', failed_service)
    monkeypatch.setattr('services.dlnm_risk_service.get_dlnm_service', failed_service)
    caplog.set_level(logging.DEBUG)
    if path.endswith('/daily'):
        response = admin_client.post(path, json={}, headers={'X-CSRF-Token': 'test-csrf-token'})
    else:
        response = admin_client.get(path)
    expected = {'success': False, 'error': '服务运行异常'}
    if debug:
        expected.update(error_detail=BODY, error_type='RuntimeError')
    assert response.status_code == 500 and response.json == expected
    assert 'RuntimeError' in caplog.text
    _private_logs(caplog)


def test_cache_sync_continues_and_rolls_back_without_logging_labels(app, db_session, monkeypatch, caplog):
    from core.db_models import WeatherCache, WeatherData
    from services.pipelines import sync_weather_cache as pipeline

    labels = [f'{CITY}-{suffix}' for suffix in ('offline', 'empty', 'write', 'ok')]
    app.config['CITY_LOCATION_MAP'] = dict.fromkeys(labels, LOCATION)
    valid = {'temperature': 18.5, 'humidity': 55, 'data_source': 'QWeather', 'weather_condition': BODY}
    service = Mock()
    service.get_current_weather.side_effect = [OSError(KEY), {}, valid, valid]
    monkeypatch.setattr(pipeline, 'WeatherService', lambda: service)
    write = pipeline.write_daily_observation

    def write_observation(location, *args):
        if location == labels[2]:
            raise RuntimeError(BODY)
        return write(location, *args)

    monkeypatch.setattr(pipeline, 'write_daily_observation', write_observation)
    caplog.set_level(logging.DEBUG)
    result = pipeline.sync_weather_cache(labels, app=app)
    assert result == {'locations': 4, 'updated': 1, 'update_daily': True}
    assert [call.args[0] for call in service.get_current_weather.call_args_list] == labels
    assert WeatherCache.query.one().location == WeatherData.query.one().location == labels[3]
    assert WeatherData.query.one().weather_condition == BODY
    assert 'OSError' in caplog.text and 'RuntimeError' in caplog.text
    _private_logs(caplog)


@pytest.mark.parametrize('case', ['incomplete', 'inference_failure', 'success'])
def test_dashboard_logs_keep_weather_details_in_page_only(case, authenticated_client, monkeypatch, caplog):
    from datetime import date, timedelta
    from flask import template_rendered
    from services.user import dashboard_service as dashboard

    today = date(2026, 6, 22)
    live = {'data_source': 'QWeather', 'temperature': 18.5, 'temperature_max': 21, 'temperature_min': 10,
            'humidity': 57, 'weather_condition': BODY}
    daily = [{'date': (today + timedelta(days=i)).isoformat(), 'temperature_max': 21,
              'temperature_min': 10, 'humidity': 57, 'condition': BODY} for i in range(7)]
    forecast = Mock()
    forecasts = [{'date': day['date'], 'composite_exposure': {'final_score': 41}} for day in daily]
    forecast.generate_7day_forecast.return_value = (forecasts, {})
    if case == 'inference_failure':
        forecast.generate_7day_forecast.side_effect = ValueError(KEY)
        monkeypatch.setattr(dashboard, 'identify_extreme_weather', Mock(side_effect=OSError(BODY)))
    days = daily[:1] if case == 'incomplete' else daily
    get_days = Mock(return_value=(days, False, {'location': LOCATION, 'fx_link': BODY}))
    monkeypatch.setattr(dashboard, 'ensure_user_location_valid', lambda: CITY)
    monkeypatch.setattr(dashboard, 'today_local', lambda: today)
    monkeypatch.setattr(dashboard, 'get_weather_with_cache', Mock(return_value=(live, False)))
    monkeypatch.setattr(dashboard, 'assess_heat_weather', Mock(return_value=(None, '低风险')))
    monkeypatch.setattr(dashboard, 'get_qweather_forecast_with_cache', get_days)
    monkeypatch.setattr(dashboard, 'get_forecast_service', lambda: forecast)

    rendered = []
    def capture(sender, template, context, **extra):
        rendered.append(context['forecast_days'])

    caplog.set_level(logging.DEBUG)
    with template_rendered.connected_to(capture, authenticated_client.application):
        response = authenticated_client.get('/dashboard')
    assert response.status_code == 200
    get_days.assert_called_once_with(CITY, days=7)
    cards, = rendered
    if case == 'incomplete':
        assert cards == [] and 'count=1' in caplog.text
        forecast.generate_7day_forecast.assert_not_called()
    else:
        assert len(cards) == 7 and all(card['condition'] == BODY for card in cards)
        assert all(card['risk_available'] is (case == 'success') for card in cards)
        if case == 'inference_failure':
            assert 'ValueError' in caplog.text and 'OSError' in caplog.text
    _private_logs(caplog)
