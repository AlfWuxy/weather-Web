# -*- coding: utf-8 -*-
from datetime import date


def test_community_risk_api_reuses_cached_result(admin_client, monkeypatch):
    from services.community_risk_cache import clear_local_community_risk_cache

    clear_local_community_risk_cache()
    app = admin_client.application
    app.config['COMMUNITY_RISK_CACHE_TTL_SECONDS'] = 600

    calls = {'risk': 0, 'init': 0}

    class FakeCommunityService:
        def __init__(self):
            calls['init'] += 1

        def generate_community_risk_map(self, weather_data, target_date=None, window_days=None, disease_filter=None):
            calls['risk'] += 1
            return {
                'map_data': {'ok': True},
                'rankings': [{'community_name': '甲村', 'risk_index': 42.5}],
                'summary': {'window_days': window_days, 'weather_temperature': weather_data.get('temperature')},
                'macro_weather': {'temperature': weather_data.get('temperature')},
                'layers': {'risk_index': []},
                'impact_likelihood_matrix': {'impact_levels': [], 'likelihood_levels': []},
                'equity_stratification': {'quartiles': []},
                'methodology': ['cached-test'],
                'management_suggestions': ['keep-watch'],
            }

    def fake_get_weather_with_cache(city):
        return ({'temperature': 30.0, 'humidity': 65, 'aqi': 45, 'data_source': 'QWeather', 'is_mock': False}, True)

    monkeypatch.setattr('blueprints.api.community.get_weather_with_cache', fake_get_weather_with_cache)
    monkeypatch.setattr('services.community_risk_service.get_community_service', lambda: FakeCommunityService())

    payload = {
        'analysis_date': '2025-10-30',
        'window_days': 30,
        'disease': '呼吸系统',
        'city': '都昌',
    }
    headers = {'X-CSRF-Token': 'test-csrf-token'}

    response1 = admin_client.post('/api/community/risk-map-v2', json=payload, headers=headers)
    response2 = admin_client.post('/api/community/risk-map-v2', json=payload, headers=headers)

    assert response1.status_code == 200
    assert response2.status_code == 200
    assert response1.get_json()['cache_hit'] is False
    assert response2.get_json()['cache_hit'] is True
    assert calls == {'risk': 1, 'init': 1}

    clear_local_community_risk_cache()


def test_community_risk_api_recomputes_for_different_payload(admin_client, monkeypatch):
    from services.community_risk_cache import clear_local_community_risk_cache

    clear_local_community_risk_cache()

    calls = {'risk': 0}

    class FakeCommunityService:
        def generate_community_risk_map(self, weather_data, target_date=None, window_days=None, disease_filter=None):
            calls['risk'] += 1
            return {
                'map_data': {},
                'rankings': [{'community_name': disease_filter or '全部', 'risk_index': 30.0}],
                'summary': {'window_days': window_days},
                'macro_weather': {},
                'layers': {},
                'impact_likelihood_matrix': {},
                'equity_stratification': {},
                'methodology': [],
                'management_suggestions': [],
            }

    monkeypatch.setattr(
        'blueprints.api.community.get_weather_with_cache',
        lambda city: ({'temperature': 29.0, 'humidity': 60, 'aqi': 40, 'data_source': 'QWeather', 'is_mock': False}, True),
    )
    monkeypatch.setattr('services.community_risk_service.get_community_service', lambda: FakeCommunityService())

    headers = {'X-CSRF-Token': 'test-csrf-token'}
    payload_a = {'analysis_date': '2025-10-30', 'window_days': 30, 'disease': '呼吸系统', 'city': '都昌'}
    payload_b = {'analysis_date': '2025-10-30', 'window_days': 30, 'disease': '循环系统', 'city': '都昌'}

    response_a = admin_client.post('/api/community/risk-map-v2', json=payload_a, headers=headers)
    response_b = admin_client.post('/api/community/risk-map-v2', json=payload_b, headers=headers)

    assert response_a.status_code == 200
    assert response_b.status_code == 200
    assert calls['risk'] == 2

    clear_local_community_risk_cache()


def test_precompute_cache_is_reused_by_risk_map_api(admin_client, monkeypatch):
    from services.community_risk_cache import clear_local_community_risk_cache
    from services.pipelines.precompute_community_risk import precompute_community_risk

    clear_local_community_risk_cache()
    app = admin_client.application
    app.config['COMMUNITY_RISK_CACHE_TTL_SECONDS'] = 600

    calls = {'risk': 0}
    weather = {
        'temperature': 31.0,
        'temperature_max': 34.0,
        'temperature_min': 25.0,
        'humidity': 70,
        'aqi': 60,
        'wind_speed': 1.8,
        'weather_condition': '晴',
        'data_source': 'QWeather',
        'is_mock': False,
    }

    class FakeCommunityService:
        def generate_community_risk_map(self, weather_data, target_date=None, window_days=None, disease_filter=None):
            calls['risk'] += 1
            return {
                'map_data': {'precomputed': True},
                'rankings': [],
                'summary': {'window_days': window_days},
                'macro_weather': {'temperature': weather_data.get('temperature')},
                'layers': {},
                'impact_likelihood_matrix': {},
                'equity_stratification': {},
                'methodology': [],
                'management_suggestions': [],
            }

    monkeypatch.setattr('services.pipelines.precompute_community_risk.get_weather_with_cache', lambda city: (weather, True))
    monkeypatch.setattr('blueprints.api.community.get_weather_with_cache', lambda city: (weather, True))
    monkeypatch.setattr('services.pipelines.precompute_community_risk.get_community_service', lambda: FakeCommunityService())
    monkeypatch.setattr('services.community_risk_service.get_community_service', lambda: FakeCommunityService())

    precompute_community_risk(
        app=app,
        locations=['都昌'],
        window_days_list=[30],
        disease_filters=['呼吸系统'],
        analysis_date=date(2025, 10, 30),
    )

    response = admin_client.post(
        '/api/community/risk-map-v2',
        json={'analysis_date': '2025-10-30', 'window_days': 30, 'disease': '呼吸系统', 'city': '都昌'},
        headers={'X-CSRF-Token': 'test-csrf-token'}
    )

    assert response.status_code == 200
    assert response.get_json()['cache_hit'] is True
    assert calls['risk'] == 1

    clear_local_community_risk_cache()


def test_community_risk_api_recomputes_for_different_lag_temperatures(admin_client, monkeypatch):
    from services.community_risk_cache import clear_local_community_risk_cache

    clear_local_community_risk_cache()

    calls = {'risk': 0}

    class FakeCommunityService:
        def generate_community_risk_map(self, weather_data, target_date=None, window_days=None, disease_filter=None):
            calls['risk'] += 1
            return {
                'map_data': {},
                'rankings': [],
                'summary': {'lag_temperatures': weather_data.get('lag_temperatures')},
                'macro_weather': {},
                'layers': {},
                'impact_likelihood_matrix': {},
                'equity_stratification': {},
                'methodology': [],
                'management_suggestions': [],
            }

    monkeypatch.setattr('services.community_risk_service.get_community_service', lambda: FakeCommunityService())
    headers = {'X-CSRF-Token': 'test-csrf-token'}
    base_payload = {
        'analysis_date': '2025-10-30',
        'window_days': 30,
        'disease': '呼吸系统',
        'city': '都昌',
    }

    response_a = admin_client.post(
        '/api/community/risk-map-v2',
        json={**base_payload, 'weather': {'temperature': 30, 'humidity': 60, 'aqi': 40, 'lag_temperatures': [30, 29, 28], 'data_source': 'QWeather', 'is_mock': False}},
        headers=headers
    )
    response_b = admin_client.post(
        '/api/community/risk-map-v2',
        json={**base_payload, 'weather': {'temperature': 30, 'humidity': 60, 'aqi': 40, 'lag_temperatures': [30, 12, 10], 'data_source': 'QWeather', 'is_mock': False}},
        headers=headers
    )

    assert response_a.status_code == 200
    assert response_b.status_code == 200
    assert calls['risk'] == 2

    clear_local_community_risk_cache()


def test_community_risk_api_rejects_mock_weather(admin_client, monkeypatch):
    monkeypatch.setattr(
        'blueprints.api.community.get_weather_with_cache',
        lambda city: ({'temperature': 37, 'humidity': 70, 'aqi': 90, 'is_mock': True, 'data_source': 'Demo'}, False),
    )

    response = admin_client.post(
        '/api/community/risk-map-v2',
        json={'analysis_date': '2025-10-30', 'window_days': 30, 'disease': '', 'city': '都昌'},
        headers={'X-CSRF-Token': 'test-csrf-token'}
    )

    assert response.status_code == 503
    payload = response.get_json()
    assert payload['error'] == 'weather_unavailable'
    assert payload['is_mock'] is True


def test_query_and_precompute_preserve_input_aliases_and_window_error_policies():
    from services.community_risk_cache import build_community_risk_cache_params
    from services.pipelines.precompute_community_risk import _resolve_disease_filters, _resolve_window_days_list

    assert _resolve_disease_filters(['全部', 'all', ' 呼吸 ', '']) == ['', '呼吸']
    assert _resolve_window_days_list(['bad', 0, 150]) == [7, 120]
    params = build_community_risk_cache_params(window_days='bad', disease_filter=' 全部 ')
    assert params['window_days'] == 30 and params['disease_filter'] == ''


def test_local_results_are_owned_by_the_application():
    from flask import Flask
    from services.community_risk_cache import get_or_build_community_risk_result

    params = {'test': '同一键的两个数据库'}
    for name in ('app-a', 'app-b'):
        app = Flask(name)
        with app.app_context():
            assert get_or_build_community_risk_result(params, lambda: name) == (name, False)
            assert get_or_build_community_risk_result(params, lambda: None) == (name, True)


def test_slow_builder_preserves_newer_data_and_lease(app, isolated_redis_client):
    import json
    from services.community_risk_cache import _build_cache_key, get_or_build_community_risk_result

    params = {'test': '超时任务'}
    cache_key = _build_cache_key(params)
    lock_key = cache_key + ':lock'
    client = isolated_redis_client
    app.extensions['redis_client'] = client

    def finish_after_another_worker():
        # 模拟原租约到期后，新 worker 已取得租约并发布较新结果。
        client.set(lock_key, 'new-owner', ex=10)
        client.setex(cache_key, 60, json.dumps({'version': 2}))
        return {'version': 1}

    with app.app_context():
        assert get_or_build_community_risk_result(params, finish_after_another_worker) == ({'version': 1}, False)
        assert client.get(lock_key) == 'new-owner'
        assert json.loads(client.get(cache_key)) == {'version': 2}
        assert get_or_build_community_risk_result(params, lambda: None) == ({'version': 2}, True)


def test_previous_worker_finishes_just_before_lease_acquisition(app, isolated_redis_client, monkeypatch):
    from services.community_risk_cache import _build_cache_key, get_or_build_community_risk_result

    params = {'test': '刚写入的结果'}
    client = isolated_redis_client
    cache_key = _build_cache_key(params)
    app.extensions['redis_client'] = client
    original_set = client.set

    def acquire_after_publish(*args, **kwargs):
        client.setex(cache_key, 60, '"first"')
        return original_set(*args, **kwargs)

    monkeypatch.setattr(client, 'set', acquire_after_publish)
    with app.app_context():
        assert get_or_build_community_risk_result(params, lambda: 'second') == ('first', True)
        assert client.get(cache_key + ':lock') is None


def test_expired_lease_can_publish_when_no_worker_has_taken_over(app, isolated_redis_client):
    from services.community_risk_cache import _build_cache_key, get_or_build_community_risk_result

    params = {'test': '独占慢任务'}
    client = isolated_redis_client
    cache_key = _build_cache_key(params)
    app.extensions['redis_client'] = client

    def finish_after_expiry():
        client.delete(cache_key + ':lock')
        return 'slow'

    with app.app_context():
        assert get_or_build_community_risk_result(params, finish_after_expiry) == ('slow', False)
        assert client.get(cache_key) == '"slow"'
        assert get_or_build_community_risk_result(params, lambda: None) == ('slow', True)


def test_failed_second_read_cannot_overwrite_previous_result(app, isolated_redis_client, monkeypatch):
    from redis.exceptions import TimeoutError
    from services.community_risk_cache import _build_cache_key, get_or_build_community_risk_result

    params = {'test': '取锁后读取超时'}
    client = isolated_redis_client
    cache_key = _build_cache_key(params)
    app.extensions['redis_client'] = client
    original_get = client.get
    reads = 0

    def read_with_one_timeout(key):
        nonlocal reads
        reads += 1
        if reads == 2:
            client.setex(cache_key, 60, '"first"')
            raise TimeoutError('模拟读取超时')
        return original_get(key)

    monkeypatch.setattr(client, 'get', read_with_one_timeout)
    with app.app_context():
        assert get_or_build_community_risk_result(params, lambda: 'second') == ('second', False)
        assert client.get(cache_key) == '"first"'
        assert client.get(cache_key + ':lock') is None


def test_factory_applies_deployment_cache_settings(monkeypatch):
    from core.app import create_app
    from services import community_risk_cache as cache

    settings = {'COMMUNITY_RISK_CACHE_TTL_SECONDS': '1500', 'COMMUNITY_RISK_CACHE_LOCK_SECONDS': '43',
                'COMMUNITY_RISK_CACHE_WAIT_SECONDS': '2.75'}
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    app = create_app(register_blueprints=False)
    with app.app_context():
        assert cache._cache_ttl_seconds() == 1500
        assert cache._cache_lock_seconds() == 43
        assert cache._cache_wait_seconds() == 2.75
        app.config.update(dict.fromkeys(settings, '无效'))
        assert (cache._cache_ttl_seconds(), cache._cache_lock_seconds(), cache._cache_wait_seconds()) == (600, 20, 1.2)
