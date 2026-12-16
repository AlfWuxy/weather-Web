"""已经发布的 Web API 路径、端点名称和方法可供旧客户端继续使用。"""

import pytest


@pytest.mark.parametrize('name,path,method', [
    ('current_weather', 'weather/current', 'GET'),
    ('weather_nowcast', 'weather/nowcast', 'GET'),
    ('community_risk_map', 'community/risk-map', 'GET'),
    ('disease_weather_stats', 'statistics/disease-weather', 'GET'),
    ('ml_predict', 'ml/predict', 'POST'),
    ('ml_predict_community', 'ml/predict-community', 'POST'),
    ('ml_status', 'ml/status', 'GET'),
    ('dlnm_risk', 'dlnm/risk', 'POST'),
    ('dlnm_summary', 'dlnm/summary', 'GET'),
    ('forecast_7day', 'forecast/7day', 'POST'),
    ('forecast_daily', 'forecast/daily', 'POST'),
    ('community_risk_map_v2', 'community/risk-map-v2', 'POST'),
    ('community_vulnerability', 'community/vulnerability/<community_name>', 'GET'),
    ('community_list', 'community/list', 'GET'),
    ('chronic_individual', 'chronic/individual', 'POST'),
    ('chronic_population', 'chronic/population', 'POST'),
    ('ai_ask', 'ai/ask', 'POST'),
    ('chronic_rules_version', 'chronic/rules-version', 'GET'),
    ('comprehensive_alert', 'alert/comprehensive', 'POST'),
])
def test_published_api_names_and_methods(app, name, path, method):
    for prefix, version in (('/api/', ''), ('/api/v1/', 'v1_')):
        rules = list(app.url_map.iter_rules(f'api.api_{version}{name}'))
        assert [(r.rule, r.methods - {'OPTIONS', 'HEAD'}) for r in rules] == [(prefix + path, {method})]


def test_anonymous_prediction_preserves_legacy_default_limit(monkeypatch):
    import subprocess
    import sys
    from textwrap import dedent

    # 扩展在进程第一次注册时读取部署默认限流，使用独立进程覆盖真实启动流程。
    monkeypatch.setenv('RATE_LIMITS', '1 per minute')
    monkeypatch.setenv('RATE_LIMIT_ML', '8 per minute')
    subprocess.run([sys.executable, '-c', dedent("""
        from core.app import create_app
        from core.extensions import limiter

        app = create_app()
        client = app.test_client()
        with client.session_transaction() as session:
            session['_csrf_token'] = 'contract-csrf'
        for path, expected in [
            ('/api/ml/predict', [302, 429]),
            ('/api/v1/ml/predict', [302, 302]),
        ]:
            with app.app_context():
                limiter.reset()
            statuses = [client.post(path, json={}, headers={'X-CSRF-Token': 'contract-csrf'}).status_code
                        for _ in range(2)]
            assert statuses == expected, (path, statuses)
    """)], check=True)


@pytest.mark.parametrize('weather,expected_mock', [(None, None), ({}, False), ({'temperature': 22}, False)])
def test_risk_api_reports_unknown_source_when_observation_has_no_provenance(
        monkeypatch, admin_client, weather, expected_mock):
    monkeypatch.setattr('blueprints.api.community.get_weather_with_cache', lambda _city: (weather, False))
    for prefix in ('/api', '/api/v1'):
        response = admin_client.post(prefix + '/community/risk-map-v2', json={'city': '都昌'},
                                     headers={'X-CSRF-Token': 'test-csrf-token'})
        assert response.status_code == 503
        payload = response.get_json()
        assert payload['error'] == 'weather_unavailable'
        assert payload['weather_source'] == 'unknown'
        assert payload['is_mock'] is expected_mock


@pytest.mark.parametrize('field, value', [
    ('temperature', False), ('temperature', 10**400), ('humidity', True),
    ('humidity', 'NaN'), ('temperature_min', False), ('temperature_max', 10**400),
])
def test_risk_api_rejects_malformed_observation(monkeypatch, admin_client, field, value):
    weather = {'temperature': 30, 'data_source': 'QWeather', field: value}
    monkeypatch.setattr('blueprints.api.community.get_weather_with_cache', lambda _city: (weather, False))
    for prefix in ('/api', '/api/v1'):
        response = admin_client.post(prefix + '/community/risk-map-v2', json={'city': '都昌'},
                                     headers={'X-CSRF-Token': 'test-csrf-token'})
        assert response.status_code == 503
        assert response.get_json()['error'] == 'weather_unavailable'


def test_risk_api_rejects_submitted_weather_without_temperature(admin_client, monkeypatch):
    def unexpected_cache_access(*args, **kwargs):
        pytest.fail('缺少气温的请求不能读取或生成风险地图')

    monkeypatch.setattr('services.community_risk_cache.get_or_build_community_risk_result',
                        unexpected_cache_access)
    for prefix in ('/api', '/api/v1'):
        response = admin_client.post(
            prefix + '/community/risk-map-v2',
            json={'weather': {'data_source': 'QWeather', 'humidity': 55}},
            headers={'X-CSRF-Token': 'test-csrf-token'},
        )
        assert response.status_code == 503
        assert response.get_json()['error'] == 'weather_unavailable'
