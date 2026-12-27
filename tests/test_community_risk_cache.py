# -*- coding: utf-8 -*-
from datetime import date
from functools import partial

import pytest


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


@pytest.mark.parametrize('initial,stored', [(None, '"first"'), ('broken', 'broken')])
def test_failed_second_read_cannot_overwrite_previous_result(app, isolated_redis_client, monkeypatch, initial, stored):
    from redis.exceptions import TimeoutError
    from services.community_risk_cache import _build_cache_key, get_or_build_community_risk_result

    params = {'test': '取锁后读取超时'}
    client = isolated_redis_client
    cache_key = _build_cache_key(params)
    app.extensions['redis_client'] = client
    if initial is not None:
        client.setex(cache_key, 60, initial)
    original_get = client.get
    reads = 0

    def read_with_one_timeout(key):
        nonlocal reads
        reads += 1
        if reads == 2:
            client.setex(cache_key, 60, stored)
            raise TimeoutError('模拟读取超时')
        return original_get(key)

    monkeypatch.setattr(client, 'get', read_with_one_timeout)
    with app.app_context():
        assert get_or_build_community_risk_result(params, lambda: 'second') == ('second', False)
        assert client.get(cache_key) == stored
        assert client.get(cache_key + ':lock') is None


@pytest.fixture
def shared_result_cache(app, isolated_redis_client):
    from services import community_risk_cache as cache

    app.config['COMMUNITY_RISK_CACHE_TTL_SECONDS'] = 120
    app.extensions['redis_client'] = isolated_redis_client
    params = {'test': '共享结果'}
    with app.app_context():
        yield isolated_redis_client, cache._build_cache_key(params), partial(cache.get_or_build_community_risk_result, params)


@pytest.mark.parametrize(('failure', 'reads', 'locks', 'waits'), [
    ('first_read', 1, 0, 0), ('wait_read', 2, 1, 1), ('other_reader', 1, 1, 1),
])
def test_disconnect_stops_polling_and_preserves_the_lease(
        shared_result_cache, monkeypatch, caplog, failure, reads, locks, waits):
    from types import SimpleNamespace
    from unittest.mock import Mock, call
    from services import community_risk_cache as cache

    client, key, get_or_build = shared_result_cache
    client.setex(key + ':lock', 120, 'other-owner')
    client.setex(key, 120, 'damaged')
    original_get = client.get
    now = [1000.0]

    def get(name):
        if name == 'other-reader' or failure == 'first_read' or (failure == 'wait_read' and now[0] > 1000):
            raise TimeoutError('synthetic-private-cache-url')
        return original_get(name)

    def advance(seconds):
        if failure == 'other_reader' and now[0] == 1000:
            # 等待期间另一请求的读取失败，当前等待者也应遵守同一冷却。
            cache.redis_cache.read_json(client, 'other-reader')
        now[0] += seconds

    clock = SimpleNamespace(time=lambda: now[0], sleep=Mock(side_effect=advance))
    monkeypatch.setattr(cache, 'time', clock)
    monkeypatch.setattr(cache.redis_cache, 'time', clock)
    monkeypatch.setattr(client, 'get', Mock(side_effect=get))
    monkeypatch.setattr(client, 'set', Mock(wraps=client.set))
    monkeypatch.setattr(client, 'eval', Mock(wraps=client.eval))
    build = Mock(return_value='temporary')
    assert get_or_build(build) == ('temporary', False)
    build.assert_called_once()
    assert client.get.call_args_list.count(call(key)) == reads
    assert client.set.call_count == locks and clock.sleep.call_count == waits
    client.eval.assert_not_called()
    assert original_get(key) == 'damaged' and original_get(key + ':lock') == 'other-owner'
    assert caplog.text.count('Redis 读取失败') == 1 and 'synthetic-private-cache-url' not in caplog.text

    # 失联和冷却期间的计算都不能遮住其他任务发布的结果。
    assert cache.redis_cache.get_client() is None
    now[0] += 1
    assert get_or_build(lambda: 'during-cooldown') == ('during-cooldown', False)
    assert client.get.call_args_list.count(call(key)) == reads and client.set.call_count == locks
    now[0] += 61
    assert cache.redis_cache.get_client() is client
    monkeypatch.setattr(client, 'get', original_get)
    client.setex(key, 120, '[]')
    assert get_or_build(lambda: pytest.fail('应读取另一任务的结果')) == ([], True)


@pytest.mark.parametrize(('primary', 'fallback', 'selected'), [
    (' redis://primary.invalid ', 'redis://secondary.invalid', 'redis://primary.invalid'),
    ('', ' redis://secondary.invalid ', 'redis://secondary.invalid'),
])
def test_cold_start_outage_keeps_configured_cache_available_after_cooldown(
        app, isolated_redis_client, monkeypatch, primary, fallback, selected):
    from types import SimpleNamespace
    from unittest.mock import Mock, call
    from services import community_risk_cache as cache

    app.config.update(WEATHER_CACHE_REDIS_URL=primary, REDIS_URL=fallback)
    now = [1000]
    monkeypatch.setattr(cache.redis_cache, 'time', SimpleNamespace(time=lambda: now[0]))
    connect = Mock(side_effect=[OSError('synthetic'), isolated_redis_client])
    monkeypatch.setattr('redis.Redis.from_url', connect)
    with app.app_context():
        params = {'test': '初始化失败后恢复'}
        get_or_build = partial(cache.get_or_build_community_risk_result, params)
        assert get_or_build(lambda: 'first') == ('first', False)
        now[0] += 1
        assert get_or_build(lambda: 'second') == ('second', False)
        connect.assert_called_once_with(selected, decode_responses=True)
        isolated_redis_client.setex(cache._build_cache_key(params), 120, '[]')
        now[0] += 61
        assert get_or_build(lambda: pytest.fail('应重试共享缓存')) == ([], True)
        assert connect.call_args_list == [call(selected, decode_responses=True)] * 2


@pytest.mark.parametrize('raw', ['{', '', 'null'])
def test_rebuild_replaces_corrupt_value_seen_under_lease(shared_result_cache, monkeypatch, raw):
    from services.community_risk_cache import clear_local_community_risk_cache

    client, key, get_or_build = shared_result_cache
    client.set(key, 'first-invalid')
    acquire = client.set

    def acquire_with_changed_data(*args, **kwargs):
        acquired = acquire(*args, **kwargs)
        client.setex(key, 30, raw)
        return acquired

    monkeypatch.setattr(client, 'set', acquire_with_changed_data)
    assert get_or_build(lambda: 'repaired') == ('repaired', False)
    assert client.get(key) == '"repaired"'
    assert 90 < client.ttl(key) <= 120
    assert client.get(key + ':lock') is None
    clear_local_community_risk_cache()
    assert get_or_build(lambda: pytest.fail('共享结果不应重复计算')) == ('repaired', True)


@pytest.mark.parametrize('raw,value', [('{}', {}), ('[]', []), ('false', False), ('0', 0), ('""', '')])
def test_valid_empty_shared_values_are_hits(shared_result_cache, raw, value):
    client, key, get_or_build = shared_result_cache
    client.set(key, raw)
    result, hit = get_or_build(lambda: pytest.fail('合法空值不应重建'))
    assert hit and result == value and type(result) is type(value)
    assert client.get(key) == raw and client.ttl(key) == -1


@pytest.mark.parametrize('next_owner', [None, 'other-owner'])
def test_expired_lease_cannot_repair_existing_data(shared_result_cache, next_owner):
    client, key, get_or_build = shared_result_cache
    lock = key + ':lock'
    client.set(key, 'broken')

    def build_after_expiry():
        client.pexpire(lock, 0)
        if next_owner:
            client.set(lock, next_owner, ex=60)
        return 'slow'

    assert get_or_build(build_after_expiry) == ('slow', False)
    assert client.get(key) == 'broken' and client.get(lock) == next_owner


@pytest.mark.parametrize('replacement', ['"published"', 'new-invalid'])
def test_changed_data_survives_corrupt_repair(shared_result_cache, replacement):
    client, key, get_or_build = shared_result_cache
    client.set(key, 'broken')

    def build_while_data_changes():
        client.setex(key, 30, replacement)
        return 'older'

    assert get_or_build(build_while_data_changes) == ('older', False)
    assert client.get(key) == replacement and client.get(key + ':lock') is None


@pytest.mark.parametrize('initial', [None, 'broken'])
def test_none_result_leaves_shared_cache_untouched(shared_result_cache, initial):
    client, key, get_or_build = shared_result_cache
    if initial is not None:
        client.set(key, initial)
    assert get_or_build(lambda: None) == (None, False)
    assert client.get(key) == initial and client.get(key + ':lock') is None


def test_none_result_does_not_evict_local_data(app, monkeypatch):
    from services import community_risk_cache as cache

    app.extensions['redis_client'] = None
    monkeypatch.setattr(cache, '_LOCAL_CACHE_MAX_ITEMS', 1)
    with app.app_context():
        assert cache.get_or_build_community_risk_result({'key': 1}, lambda: 'ok') == ('ok', False)
        assert cache.get_or_build_community_risk_result({'key': 2}, lambda: None) == (None, False)
        assert cache.get_or_build_community_risk_result({'key': 1}, lambda: 'again') == ('ok', True)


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
