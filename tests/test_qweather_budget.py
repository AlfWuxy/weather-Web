# -*- coding: utf-8 -*-
"""和风天气单地点缓存与月度预算保护测试。"""

import logging
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest

from flask import Flask


@pytest.fixture(autouse=True)
def isolated_local_budget(monkeypatch):
    from services import qweather_budget as budget

    # 测试结束后恢复进程原本使用的计数器。
    monkeypatch.setattr(budget, '_LOCAL_TOTALS', defaultdict(int))
    monkeypatch.setattr(budget, '_LOCAL_ENDPOINTS', defaultdict(lambda: defaultdict(int)))
    monkeypatch.setattr(budget, '_BLOCKED_LOGGED', set())


@pytest.fixture
def redis_budget(isolated_redis_client, monkeypatch):
    from services import qweather_budget as budget

    app = Flask(__name__)
    app.config.update(REDIS_URL='redis://test.invalid', QWEATHER_BUDGET_FAIL_CLOSED=True,
                      QWEATHER_MONTHLY_REQUEST_LIMIT=40000)
    app.extensions[budget._REDIS_CLIENT_EXTENSION_KEY] = isolated_redis_client
    monkeypatch.setattr(budget, 'now_local', lambda: datetime(2026, 12, 31, 12))
    return app, isolated_redis_client


def test_monthly_budget_blocks_after_safety_limit(app, monkeypatch):
    from services import qweather_budget as budget

    monkeypatch.setattr(budget, "get_qweather_redis_client", lambda: None)
    with app.app_context():
        app.config["REDIS_URL"] = ""
        app.config["WEATHER_CACHE_REDIS_URL"] = ""
        app.config["QWEATHER_MONTHLY_REQUEST_LIMIT"] = 2

        assert budget.reserve_qweather_request("weather_now") is True
        assert budget.reserve_qweather_request("air_now") is True
        assert budget.reserve_qweather_request("weather_7d") is False

        snapshot = budget.get_qweather_budget_snapshot()
        assert snapshot["used"] == 2
        assert snapshot["remaining"] == 0
        assert snapshot["endpoints"] == {"weather_now": 1, "air_now": 1}


def test_budget_fails_closed_when_configured_redis_is_unavailable(app, monkeypatch):
    from services import qweather_budget as budget

    monkeypatch.setattr(budget, "get_qweather_redis_client", lambda: None)
    with app.app_context():
        app.config["REDIS_URL"] = "redis://127.0.0.1:6379/0"
        app.config["QWEATHER_BUDGET_FAIL_CLOSED"] = True

        assert budget.reserve_qweather_request("weather_now") is False


def test_redis_initialization_failure_hides_connection_details(monkeypatch, caplog):
    from redis import Redis
    from services import qweather_budget as budget

    app = Flask(__name__)
    canary = 'synthetic-budget-init-marker'
    app.config.update(REDIS_URL=f'redis://fixture:{canary}@cache.invalid', QWEATHER_BUDGET_FAIL_CLOSED=True)

    def fail_initialization(url, **kwargs):
        raise ValueError(f'invalid connection parameters for {url}')

    monkeypatch.setattr(Redis, 'from_url', fail_initialization)
    with app.app_context(), caplog.at_level(logging.WARNING):
        assert budget.reserve_qweather_request('air_now') is False
    assert canary not in caplog.text
    assert 'Redis 初始化失败，异常类型=ValueError' in caplog.text
    assert 'backend=redis-unavailable' in caplog.text


def test_zero_budget_disables_qweather(app, monkeypatch):
    from services import qweather_budget as budget

    monkeypatch.setattr(budget, "get_qweather_redis_client", lambda: None)
    with app.app_context():
        app.config["REDIS_URL"] = ""
        app.config["QWEATHER_MONTHLY_REQUEST_LIMIT"] = 0

        assert budget.reserve_qweather_request("weather_now") is False


def _budget_deadlines(client, total_key, endpoint_key):
    # 同一事务读取毫秒余量和服务器时间，兼容早于 Redis 7 的版本。
    with client.pipeline(transaction=True) as pipe:
        clock, total_ttl, endpoint_ttl = pipe.time().pttl(total_key).pttl(endpoint_key).execute()
    now_ms = clock[0] * 1000 + clock[1] // 1000
    return tuple(now_ms + ttl if ttl >= 0 else ttl for ttl in (total_ttl, endpoint_ttl))


def test_legacy_provider_total_does_not_block_app_counter(redis_budget):
    from services import qweather_budget as budget

    app, client = redis_budget
    month = budget._month_key()
    legacy_key = f"qweather:budget:{month}:total"
    total_key, endpoint_key = budget._redis_budget_keys(month)
    client.set(legacy_key, 60000)

    with app.app_context():
        assert budget.reserve_qweather_request("weather_7d_forecast") is True
        snapshot = budget.get_qweather_budget_snapshot()

    assert client.get(legacy_key) == '60000'
    assert client.get(total_key) == '1'
    assert snapshot == {'month': '2026-12', 'used': 1, 'remaining': 39999, 'limit': 40000,
                        'backend': 'redis', 'endpoints': {'weather_7d_forecast': 1}}
    expected_ttl = (2 * 24 + 12) * 3600
    assert expected_ttl - 1 <= client.ttl(total_key) <= expected_ttl
    total_deadline, endpoint_deadline = _budget_deadlines(client, total_key, endpoint_key)
    assert total_deadline == endpoint_deadline > 0


def test_concurrent_reservations_count_only_accepted_endpoints(redis_budget):
    from services import qweather_budget as budget

    app, client = redis_budget
    app.config['QWEATHER_MONTHLY_REQUEST_LIMIT'] = 11
    endpoints = ['weather_now', 'air_now', 'weather_7d'] * 16

    def reserve(endpoint):
        with app.app_context():
            return budget.reserve_qweather_request(endpoint)

    with ThreadPoolExecutor(max_workers=8) as pool:
        accepted = list(pool.map(reserve, endpoints))
    expected = Counter(name for name, allowed in zip(endpoints, accepted) if allowed)
    with app.app_context():
        snapshot = budget.get_qweather_budget_snapshot()
    assert sum(accepted) == snapshot['used'] == 11
    assert snapshot['remaining'] == 0
    assert snapshot['endpoints'] == dict(expected)
    total_key, endpoint_key = budget._redis_budget_keys('2026-12')
    total_deadline, endpoint_deadline = _budget_deadlines(client, total_key, endpoint_key)
    assert total_deadline == endpoint_deadline > 0


@pytest.mark.parametrize('damaged', ['total-type', 'hash-type', 'fractional', 'leading-zero', 'negative', 'overflow'])
def test_damaged_redis_counters_leave_both_keys_untouched(redis_budget, damaged):
    from services import qweather_budget as budget

    app, client = redis_budget
    total_key, endpoint_key = budget._redis_budget_keys('2026-12')
    if damaged == 'total-type':
        client.rpush(total_key, '3')
        client.hset(endpoint_key, 'weather_now', 3)
    elif damaged == 'hash-type':
        client.set(total_key, 3)
        client.set(endpoint_key, 'broken')
    else:
        client.set(total_key, 3)
        value = {'fractional': '1.5', 'leading-zero': '01', 'negative': '-1', 'overflow': '9223372036854775807'}[damaged]
        client.hset(endpoint_key, 'weather_now', value)
    before_total, before_endpoints = client.dump(total_key), client.dump(endpoint_key)
    with app.app_context():
        assert budget.reserve_qweather_request('weather_now') is False
    assert (client.dump(total_key), client.dump(endpoint_key)) == (before_total, before_endpoints)
    assert client.ttl(total_key) == client.ttl(endpoint_key) == -1


@pytest.mark.parametrize('used', [2**53, 2**63 - 2])
def test_large_redis_counters_keep_exact_limit(redis_budget, used):
    from services import qweather_budget as budget

    app, client = redis_budget
    app.config['QWEATHER_MONTHLY_REQUEST_LIMIT'] = used + 1
    total_key, endpoint_key = budget._redis_budget_keys('2026-12')
    client.set(total_key, used)
    client.hset(endpoint_key, 'weather_now', used)
    with app.app_context():
        assert budget.reserve_qweather_request('weather_now') is True
        assert budget.reserve_qweather_request('weather_now') is False
    assert client.get(total_key) == client.hget(endpoint_key, 'weather_now') == str(used + 1)


@pytest.mark.parametrize('missing', ['total', 'endpoints'])
def test_incomplete_existing_counters_are_not_reconstructed(redis_budget, missing):
    from services import qweather_budget as budget

    app, client = redis_budget
    total_key, endpoint_key = budget._redis_budget_keys('2026-12')
    if missing == 'total':
        client.hset(endpoint_key, 'weather_now', 3)
    else:
        client.set(total_key, 3)
    before = client.dump(total_key), client.dump(endpoint_key)
    with app.app_context():
        assert budget.reserve_qweather_request('air_now') is False
    assert (client.dump(total_key), client.dump(endpoint_key)) == before


@pytest.mark.parametrize('denied_command', ['hincrby', 'pexpire'])
def test_redis_acl_rejects_before_writing_either_counter(redis_budget, denied_command, caplog):
    from redis import Redis
    from services import qweather_budget as budget

    app, client = redis_budget
    if int(client.info('server')['redis_version'].split('.')[0]) < 7:
        pytest.skip('逐命令脚本权限预检需要 Redis 7')
    grant = {'eval', 'get', 'hget', 'pttl', 'incr', 'hincrby', 'pexpire'} - {denied_command}
    client.acl_setuser('budget-test', enabled=True, nopass=True, keys=['qweather:budget:app:v2:*'],
                       commands=['+' + command for command in sorted(grant)])
    socket_path = client.connection_pool.connection_kwargs['path']
    with Redis(unix_socket_path=socket_path, username='budget-test', password='isolated', decode_responses=True) as limited:
        assert limited.eval('return 1', 0) == 1
        app.extensions[budget._REDIS_CLIENT_EXTENSION_KEY] = limited
        with app.app_context(), caplog.at_level(logging.ERROR):
            assert budget.reserve_qweather_request('weather_now') is False
    assert 'Redis 预占未确认，异常类型=NoPermissionError' in caplog.text
    assert 'budget reservation commands are not permitted' not in caplog.text
    assert client.exists(*budget._redis_budget_keys('2026-12')) == 0


def test_existing_month_keeps_expiration_and_repairs_missing_endpoint_ttl(redis_budget):
    from services import qweather_budget as budget

    app, client = redis_budget
    total_key, endpoint_key = budget._redis_budget_keys('2026-12')
    client.set(total_key, 2, ex=600)
    client.hset(endpoint_key, 'weather_now', 2)
    deadline, _ = _budget_deadlines(client, total_key, endpoint_key)
    with app.app_context():
        assert budget.reserve_qweather_request('air_now') is True
    assert client.get(total_key) == '3'
    assert client.hgetall(endpoint_key) == {'weather_now': '2', 'air_now': '1'}
    assert _budget_deadlines(client, total_key, endpoint_key) == (deadline, deadline)


@pytest.mark.parametrize(('limit', 'fail_closed'), [(3, True), (1, True), (3, False)])
def test_lost_reservation_reply_is_never_replayed_by_retrying_redis(
    redis_budget, monkeypatch, caplog, limit, fail_closed
):
    from redis.exceptions import TimeoutError
    from services import qweather_budget as budget

    app, observer = redis_budget
    socket_path = observer.connection_pool.connection_kwargs['path']
    canary = 'synthetic-budget-reservation-marker'
    app.extensions.pop(budget._REDIS_CLIENT_EXTENSION_KEY)
    app.config.update(
        REDIS_URL=f'unix://{socket_path}?retry_on_timeout=true', WEATHER_CACHE_REDIS_URL='',
        QWEATHER_BUDGET_FAIL_CLOSED=fail_closed, QWEATHER_MONTHLY_REQUEST_LIMIT=limit,
    )
    total_key, endpoint_key = budget._redis_budget_keys('2026-12')
    with app.app_context(), budget.get_qweather_redis_client() as client, caplog.at_level(logging.ERROR):
        parse_response = client.parse_response
        replies = {'EVAL': [], 'GET': []}

        def lose_first_reply(connection, command, **options):
            result = parse_response(connection, command, **options)
            if command in replies:
                replies[command].append(result)
                if len(replies[command]) == 1:
                    # 此时 Redis 已经执行完成，只让调用方丢失首次响应。
                    raise TimeoutError(f'lost reply from redis://fixture:{canary}@cache.invalid')
            return result

        monkeypatch.setattr(client, 'parse_response', lose_first_reply)
        assert budget.reserve_qweather_request('air_now') is (not fail_closed)
        assert replies['EVAL'] == [1]
        assert observer.get(total_key) == '1'
        assert observer.hgetall(endpoint_key) == {'air_now': '1'}
        assert budget._LOCAL_TOTALS.get('2026-12', 0) == int(not fail_closed)
        assert canary not in caplog.text
        assert 'Redis 预占未确认，异常类型=TimeoutError' in caplog.text
        assert 'backend=redis，' not in caplog.text

        # 同一客户端的幂等缓存读取继续使用 URL 指定的超时重试。
        assert client.get(total_key) == '1'
        assert replies['GET'] == ['1', '1']
        assert budget.reserve_qweather_request('weather_now') is (limit > 1)
        assert observer.get(total_key) == str(min(limit, 2))


def test_snapshot_reads_total_and_endpoints_from_one_reservation_state(redis_budget, monkeypatch):
    from services import qweather_budget as budget

    app, client = redis_budget
    original_get = client.get
    with app.app_context():
        assert budget.reserve_qweather_request('weather_now')

        def read_then_reserve(key):
            count = original_get(key)
            assert budget.reserve_qweather_request('air_now')
            return count

        # 两次独立查询之间插入真实预占可稳定复现旧快照的偏差。
        monkeypatch.setattr(client, 'get', read_then_reserve)
        snapshot = budget.get_qweather_budget_snapshot()
    assert snapshot['used'] == sum(snapshot['endpoints'].values())


def test_malformed_snapshot_hides_stored_counter_value(redis_budget, caplog):
    from services import qweather_budget as budget

    app, client = redis_budget
    canary = 'synthetic-budget-snapshot-marker'
    total_key, endpoint_key = budget._redis_budget_keys('2026-12')
    client.set(total_key, 1)
    client.hset(endpoint_key, 'weather_now', canary)
    with app.app_context(), caplog.at_level(logging.WARNING):
        assert budget.get_qweather_budget_snapshot()['backend'] == 'local'
    assert canary not in caplog.text
    assert '预算快照失败，异常类型=ValueError' in caplog.text


def test_cache_ttl_has_ten_minute_floor(monkeypatch):
    from core import config

    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.setenv("WEATHER_CACHE_TTL_MINUTES", "1")
    monkeypatch.setenv("FORECAST_CACHE_TTL_MINUTES", "2")
    monkeypatch.setenv("QWEATHER_WARNING_CACHE_TTL_MINUTES", "3")

    app = Flask(__name__)
    config.configure_app(app, logging.getLogger(__name__))

    assert app.config["WEATHER_CACHE_TTL_MINUTES"] == 10
    assert app.config["FORECAST_CACHE_TTL_MINUTES"] == 10
    assert app.config["QWEATHER_WARNING_CACHE_TTL_MINUTES"] == 10


def test_weather_cache_uses_one_duchang_key(app):
    from core.weather import _weather_cache_location

    with app.app_context():
        app.config["QWEATHER_CANONICAL_LOCATION"] = "116.20,29.27"

        assert _weather_cache_location("牛家垄周村") == "都昌县"
        assert _weather_cache_location("北京") == "都昌县"
        assert _weather_cache_location("都昌") == "都昌县"


def test_weather_sync_defaults_to_duchang_only(monkeypatch):
    from services.pipelines import sync_weather_cache

    monkeypatch.delenv("WEATHER_SYNC_LOCATIONS", raising=False)

    assert sync_weather_cache._resolve_locations(None) == ["都昌县"]


def test_weather_sync_allows_explicit_location_override(monkeypatch):
    from services.pipelines import sync_weather_cache

    monkeypatch.setenv("WEATHER_SYNC_LOCATIONS", "都昌县,九江")

    assert sync_weather_cache._resolve_locations(None) == ["都昌县", "九江"]
