# -*- coding: utf-8 -*-
import json

import pytest


def _dummy_weather_payload():
    return {
        'temperature': 30,
        'temperature_max': 33,
        'temperature_min': 25,
        'humidity': 60,
        'pressure': 1008,
        'weather_condition': '晴',
        'wind_speed': 1.8,
        'pm25': 20,
        'aqi': 40,
        'is_mock': False,
        'data_source': 'QWeather'
    }


class DummyWeatherFetcher:
    def __init__(self):
        self.calls = 0
        self.forecast_calls = 0
        self.qweather_forecast_calls = 0

    def get_current_weather(self, location):
        self.calls += 1
        return _dummy_weather_payload()

    def get_weather_forecast(self, location, days=7):
        self.forecast_calls += 1
        return [
            {
                'forecast_date': f'2026-07-{idx + 1:02}',
                'data_source': 'QWeather',
                'temperature_max': 30,
                'temperature_min': 20,
                'is_mock': False
            }
            for idx in range(days)
        ]

    def get_qweather_daily_forecast(self, location, days=7):
        from datetime import timedelta

        from core.time_utils import today_local

        self.qweather_forecast_calls += 1
        start = today_local()
        return {
            'success': True,
            'daily': [
                {
                    'date': (start + timedelta(days=idx)).strftime('%Y-%m-%d'),
                    'temperature_max': 26,
                    'temperature_min': 18,
                    'temperature_mean': 22,
                    'humidity': 70,
                    'condition': '阴',
                    'data_source': 'QWeather',
                    'is_mock': False,
                }
                for idx in range(days)
            ],
            'meta': {
                'source': 'QWeather',
                'update_time': '2026-04-26T19:43+08:00',
            },
        }

    def get_short_term_nowcast(self, city="北京", hours=6):
        return {
            'available': True,
            'source': 'test',
            'timeline': [
                {
                    'time': '2026-02-13T10:00',
                    'precipitation_probability': 20.0,
                    'precipitation_mm': 0.0,
                    'temperature': 20.0,
                    'condition': '多云',
                    'risk_level': '低'
                }
            ][:hours]
        }


class FakeRedis:
    def __init__(self):
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def eval(self, script, count, key, ttl_seconds, value, *expected):
        # 这里只记录发布请求。原子条件另用临时 Redis 执行真实 Lua 脚本。
        self.setex(key, ttl_seconds, value)

    def setex(self, key, ttl_seconds, value):
        self.store[key] = value


def test_json_fallback_distinguishes_an_explicit_cache_miss():
    from unittest.mock import patch

    from utils.parsers import safe_json_loads

    for payload in ('{', b'\xff'):
        assert safe_json_loads(payload) == {}
        assert safe_json_loads(payload, None) is None
        assert safe_json_loads(payload, []) == []
    assert safe_json_loads('[]', None) == []
    # 递归深度随解释器和测试环境变化，直接模拟解码器拒绝过深的嵌套。
    with patch('utils.parsers.json.loads', side_effect=RecursionError):
        assert safe_json_loads('[[0]]', None) is None


@pytest.mark.parametrize('damaged', ['{', 'null', '[]', 'false', '{}', '{"temperature":true}'])
def test_corrupt_minute_cache_falls_back_to_valid_local_observation(app, db_session, damaged):
    from core.db_models import WeatherCache
    from core.time_utils import utcnow
    from core.weather import get_weather_with_cache, register_weather_fetcher

    app.config['DEMO_MODE'] = False
    client = app.extensions['redis_client'] = FakeRedis()
    client.store['weather:current:都昌县'] = damaged
    cached = {'data_source': 'QWeather', 'temperature': 0}
    db_session.add(WeatherCache(location='都昌县', fetched_at=utcnow(), payload=json.dumps(cached)))
    db_session.commit()
    fetcher = DummyWeatherFetcher()
    register_weather_fetcher(fetcher)
    assert get_weather_with_cache('都昌') == (cached, True)
    assert fetcher.calls == 0
    assert 'redis_unavailable' not in app.extensions


@pytest.mark.parametrize('damaged', ['{', 'null', '{}', '[1]', '["bad-day"]'])
def test_bad_redis_and_database_forecasts_are_replaced_once(app, db_session, damaged):
    from core.db_models import ForecastCache
    from core.time_utils import utcnow
    from core.weather import get_forecast_with_cache, register_weather_fetcher

    app.config['DEMO_MODE'] = False
    client = app.extensions['redis_client'] = FakeRedis()
    key = 'weather:forecast:都昌县:2'
    client.store[key] = damaged
    db_session.add(ForecastCache(location='都昌县', days=2, fetched_at=utcnow(), payload=damaged))
    db_session.commit()
    fetcher = DummyWeatherFetcher()
    register_weather_fetcher(fetcher)
    data, hit = get_forecast_with_cache('都昌', days=2)
    assert not hit and len(data) == 2
    assert get_forecast_with_cache('都昌', days=2) == (data, True)
    assert fetcher.forecast_calls == 1
    assert json.loads(ForecastCache.query.one().payload) == json.loads(client.store[key]) == data


def test_valid_empty_forecast_is_a_hit_in_both_layers(app, db_session):
    from core.db_models import ForecastCache
    from core.time_utils import utcnow
    from core.weather import get_forecast_with_cache, register_weather_fetcher

    app.config['DEMO_MODE'] = False
    client = app.extensions['redis_client'] = FakeRedis()
    fetcher = DummyWeatherFetcher()
    register_weather_fetcher(fetcher)
    key = 'weather:forecast:都昌县:2'
    client.store[key] = '[]'
    assert get_forecast_with_cache('都昌', days=2) == ([], True)
    del client.store[key]
    db_session.add(ForecastCache(location='都昌县', days=2, fetched_at=utcnow(), payload='[]'))
    db_session.commit()
    assert get_forecast_with_cache('都昌', days=2) == ([], True)
    assert fetcher.forecast_calls == 0


def test_qweather_cache_metadata_must_be_an_object(app, db_session):
    from core.weather import get_qweather_forecast_with_cache, register_weather_fetcher

    app.config['DEMO_MODE'] = False
    client = app.extensions['redis_client'] = FakeRedis()
    fetcher = DummyWeatherFetcher()
    register_weather_fetcher(fetcher)
    key = 'weather:qweather_forecast:都昌县:1'
    payload = DummyWeatherFetcher().get_qweather_daily_forecast('都昌', days=1)
    client.store[key] = json.dumps({**payload, 'meta': ['invalid']})
    data, hit, meta = get_qweather_forecast_with_cache('都昌', days=1)
    assert not hit and data == payload['daily'] and meta == payload['meta']
    client.store.clear()
    assert get_qweather_forecast_with_cache('都昌', days=1) == (data, True, meta)
    assert fetcher.qweather_forecast_calls == 1


@pytest.mark.parametrize('value', [None, {}, {'temperature': None}, {'temperature': True}, ['wrong']])
def test_invalid_current_observation_is_neither_published_nor_cached(
    client, app, db_session, monkeypatch, value
):
    from core.db_models import WeatherCache
    from core.weather import register_weather_fetcher

    app.config['DEMO_MODE'] = False
    redis = app.extensions['redis_client'] = FakeRedis()
    fetcher = DummyWeatherFetcher()
    monkeypatch.setattr(fetcher, 'get_current_weather', lambda _: value)
    register_weather_fetcher(fetcher)
    for prefix in ('/api', '/api/v1'):
        response = client.get(prefix + '/weather/current')
        assert response.get_json() == {'success': False, 'message': '暂无天气数据'}
    assert not redis.store and WeatherCache.query.count() == 0


def test_bad_provider_meta_cannot_bypass_forecast_expiry(app, db_session, monkeypatch):
    from core.db_models import ForecastCache
    from core.weather import get_qweather_forecast_with_cache, register_weather_fetcher

    app.config['DEMO_MODE'] = False
    redis = app.extensions['redis_client'] = FakeRedis()
    fetcher = DummyWeatherFetcher()
    payload = fetcher.get_qweather_daily_forecast('都昌', days=1)
    payload['meta'] = ['invalid']
    monkeypatch.setattr(fetcher, 'get_qweather_daily_forecast', lambda *a, **kw: payload)
    register_weather_fetcher(fetcher)
    data, hit, meta = get_qweather_forecast_with_cache('都昌', days=1)
    assert data == [] and not hit and meta.get('error') == 'qweather_data_incomplete'
    assert not redis.store and ForecastCache.query.count() == 0


def test_weather_cache_db_roundtrip(app, db_session):
    from core.weather import get_weather_with_cache, register_weather_fetcher

    with app.app_context():
        app.config['DEMO_MODE'] = False
        app.extensions['redis_client'] = None

        fetcher = DummyWeatherFetcher()
        register_weather_fetcher(fetcher)

        data_1, from_cache_1 = get_weather_with_cache('北京')
        data_2, from_cache_2 = get_weather_with_cache('北京')

        assert data_1
        assert data_2
        assert fetcher.calls == 1
        assert from_cache_1 is False
        assert from_cache_2 is True


def test_forecast_cache_prefers_redis(app, db_session):
    from core.weather import get_forecast_with_cache, register_weather_fetcher

    with app.app_context():
        app.config['DEMO_MODE'] = False
        fake_redis = FakeRedis()
        app.extensions['redis_client'] = fake_redis

        cached_forecast = [{
            'forecast_date': '2026-07-01',
            'data_source': 'Open-Meteo',
            'temperature_max': 28,
            'temperature_min': 18,
            'is_mock': False
        }]
        # 产品只使用都昌县天气；旧城市参数也必须命中同一份县级缓存。
        redis_key = 'weather:forecast:都昌县:3'
        fake_redis.setex(redis_key, 600, json.dumps(cached_forecast, ensure_ascii=False))

        fetcher = DummyWeatherFetcher()
        register_weather_fetcher(fetcher)

        data, from_cache = get_forecast_with_cache('北京', days=3)

        assert from_cache is True
        assert data == cached_forecast
        assert fetcher.forecast_calls == 0


def test_qweather_only_forecast_ignores_legacy_mock_cache(app, db_session):
    from core.db_models import ForecastCache
    from core.extensions import db
    from core.time_utils import utcnow
    from core.weather import get_qweather_forecast_with_cache, register_weather_fetcher

    with app.app_context():
        app.config['DEMO_MODE'] = False
        app.extensions['redis_client'] = None
        db.session.add(ForecastCache(
            location='都昌',
            days=7,
            fetched_at=utcnow(),
            payload=json.dumps([{
                'date': 'legacy',
                'temperature_max': 34,
                'temperature_min': 26,
                'is_mock': True,
                'data_source': 'Mock',
            }], ensure_ascii=False),
            is_mock=True,
        ))
        db.session.commit()

        fetcher = DummyWeatherFetcher()
        register_weather_fetcher(fetcher)

        data, from_cache, meta = get_qweather_forecast_with_cache('都昌', days=7)

        assert from_cache is False
        assert fetcher.qweather_forecast_calls == 1
        assert data[0]['data_source'] == 'QWeather'
        assert meta['source'] == 'QWeather'


@pytest.mark.parametrize('offset, cache_hit', [(-1, False), (0, True)])
def test_qweather_cache_requires_today_as_first_date(app, db_session, offset, cache_hit):
    from datetime import timedelta

    from core.db_models import ForecastCache
    from core.extensions import db
    from core.time_utils import today_local, utcnow
    from core.weather import get_qweather_forecast_with_cache, register_weather_fetcher

    with app.app_context():
        app.config['DEMO_MODE'] = False
        app.extensions['redis_client'] = None
        first_day = today_local() + timedelta(days=offset)
        daily = [
            {
                'date': (first_day + timedelta(days=idx)).strftime('%Y-%m-%d'),
                'temperature_max': 31,
                'temperature_min': 24,
                'temperature_mean': 27.5,
                'humidity': 65,
                'data_source': 'QWeather',
                'is_mock': False,
            }
            for idx in range(7)
        ]
        db.session.add(ForecastCache(
            location='qweather-only:都昌县',
            days=7,
            fetched_at=utcnow(),
            payload=json.dumps({'daily': daily, 'meta': {'source': 'QWeather'}}, ensure_ascii=False),
            is_mock=False,
        ))
        db.session.commit()

        fetcher = DummyWeatherFetcher()
        register_weather_fetcher(fetcher)

        data, from_cache, meta = get_qweather_forecast_with_cache('都昌', days=7)

        assert from_cache is cache_hit
        assert fetcher.qweather_forecast_calls == (0 if cache_hit else 1)
        assert data[0]['date'] == today_local().strftime('%Y-%m-%d')
        assert meta['source'] == 'QWeather'


def test_short_code_action_resolve_pair(app, db_session):
    from services import public_actions
    from core.db_models import PairLink, User
    from core.extensions import db
    from core.security import hash_pair_token, hash_short_code

    with app.app_context():
        app.config['PAIR_TOKEN_PEPPER'] = 'test-pepper'

        caregiver = User(username='caregiver')
        caregiver.set_password('password123')
        db_session.add(caregiver)
        db_session.commit()

        short_code = '12345678'
        token = 'token-123'
        link = PairLink(
            caregiver_id=caregiver.id,
            short_code=short_code,
            short_code_hash=hash_short_code(short_code),
            token_hash=hash_pair_token(token),
            community_code='test',
            status='active'
        )
        db_session.add(link)
        db_session.commit()

        with app.test_request_context('/'):
            pair, error = public_actions._resolve_pair(short_code, token)
        assert error is None
        assert pair is not None
        assert pair.short_code == short_code

        refreshed = db.session.get(PairLink, link.id)
        assert refreshed.status == 'redeemed'
        assert refreshed.redeemed_at is not None


def test_api_current_weather_structure(client):
    response = client.get('/api/weather/current')
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['success'] is True
    data = payload.get('data') or {}
    for key in ('temperature', 'humidity', 'data_source', 'from_cache'):
        assert key in data


def test_api_nowcast_structure(client):
    response = client.get('/api/weather/nowcast')
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['success'] is True
    data = payload.get('data') or {}
    assert 'available' in data
    assert 'timeline' in data


def test_api_forecast_structure(authenticated_client):
    with authenticated_client.session_transaction() as session:
        session['_csrf_token'] = 'csrf-token'

    response = authenticated_client.post(
        '/api/forecast/7day',
        json={'forecast_temps': [15, 16, 17, 18, 19, 20, 21]},
        headers={'X-CSRF-Token': 'csrf-token'}
    )
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['success'] is True
    assert 'forecasts' in payload
    assert 'summary' in payload
    forecasts = payload.get('forecasts') or []
    assert len(forecasts) >= 1
    first = forecasts[0]
    assert 'composite_exposure' in first
    assert 'cap_semantics' in first
    assert 'scenarios' in first
    assert 'p10' in (first.get('visits') or {})
    assert 'p50' in (first.get('visits') or {})
    assert 'p90' in (first.get('visits') or {})

    summary = payload.get('summary') or {}
    assert 'role_action_cards' in summary
    assert 'scenario_totals' in summary
    assert 'probability_products' in summary


def test_weather_provider_registration_belongs_to_its_app(monkeypatch):
    from flask import Flask
    from core import weather

    monkeypatch.setattr(weather, '_weather_fetcher', None)
    default, local = object(), object()
    weather.register_weather_fetcher(default)
    first, second = Flask('first'), Flask('second')
    with first.app_context():
        assert weather.register_weather_fetcher(local) is local
        with second.app_context():
            assert weather.get_weather_fetcher() is default
        assert weather.get_weather_fetcher() is local
        for override in (None, False):
            weather.register_weather_fetcher(override)
            assert weather.get_weather_fetcher() is override
    assert weather.get_weather_fetcher() is default


@pytest.mark.parametrize('invalid', [
    {'is_mock': True}, {'is_demo': True}, {'data_source': ''}, {'data_source': 'Unknown'},
    {'temperature_max': None}, {'temperature_min': False}, {'temperature_max': 'nan'},
    {'temperature_min': 32}, {'date': '2026-07-09'}, {'forecast_date': '不是日期'},
])
def test_generic_forecast_checks_every_day_in_both_caches_and_at_source(
    app, db_session, monkeypatch, invalid,
):
    from core.db_models import ForecastCache
    from core.time_utils import utcnow
    from core.weather import get_forecast_with_cache, register_weather_fetcher

    app.config['DEMO_MODE'] = False
    client = app.extensions['redis_client'] = FakeRedis()
    key = 'weather:forecast:都昌县:2'
    damaged = DummyWeatherFetcher().get_weather_forecast('都昌', 2)
    damaged[1].update(invalid)
    client.store[key] = json.dumps(damaged)
    db_session.add(ForecastCache(location='都昌县', days=2, fetched_at=utcnow(), payload=client.store[key]))
    db_session.commit()
    fetcher = DummyWeatherFetcher()
    monkeypatch.setattr(fetcher, 'get_weather_forecast', lambda *a, **kw: damaged)
    register_weather_fetcher(fetcher)
    assert get_forecast_with_cache('都昌', days=2) == ([], False)
    assert get_forecast_with_cache('都昌', days=2) == ([], True)
    assert json.loads(ForecastCache.query.one().payload) == json.loads(client.store[key]) == []


def test_generic_forecast_accepts_partial_windows_and_mean_only_data(app, db_session):
    from core.weather import get_forecast_with_cache

    app.config['DEMO_MODE'] = False
    client = app.extensions['redis_client'] = FakeRedis()
    data = [
        {'date': '2026-07-01', 'data_source': 'QWeather+Open-Meteo', 'temperature_ensemble_mean': 0},
        {'date': '2026-07-03', 'data_source': 'QWeather', 'temperature_mean': -1, 'temperature_ensemble_mean': None},
    ]
    client.store['weather:forecast:都昌县:7'] = json.dumps(data)
    assert get_forecast_with_cache('都昌') == (data, True)


@pytest.mark.parametrize('marker', [
    {'success': False}, {'is_mock': True}, {'is_demo': True},
    {'meta': {'is_demo': True}}, {'meta': {'source': 'Open-Meteo'}},
    {'data_source': 'Mock'}, {'meta': {'data_source': 'Mock'}}, {'meta': {'error': 'timeout'}},
    {'stale': True}, {'meta': {'stale': True}},
    {'expires_at': '2020-01-01T00:00:00Z'}, {'meta': {'expires_at': 'invalid'}},
])
def test_strict_forecast_never_relabels_failed_or_demo_payloads_as_real(
    app, db_session, monkeypatch, marker,
):
    from core.db_models import ForecastCache
    from core.weather import get_qweather_forecast_with_cache, register_weather_fetcher

    app.config['DEMO_MODE'] = False
    client = app.extensions['redis_client'] = FakeRedis()
    payload = {**DummyWeatherFetcher().get_qweather_daily_forecast('都昌', days=1), **marker}
    client.store['weather:qweather_forecast:都昌县:1'] = json.dumps(payload)
    fetcher = DummyWeatherFetcher()
    monkeypatch.setattr(fetcher, 'get_qweather_daily_forecast', lambda *a, **kw: payload)
    register_weather_fetcher(fetcher)
    data, hit, _ = get_qweather_forecast_with_cache('都昌', days=1)
    assert not hit and data == []
    assert ForecastCache.query.count() == 0


@pytest.mark.parametrize('form', ['array', 'no_meta', 'empty', 'absent', 'empty_with_alias'])
def test_qweather_legacy_provider_results_respect_explicit_empty_days(app, db_session, monkeypatch, form):
    from core.weather import get_qweather_forecast_with_cache, register_weather_fetcher

    app.config['DEMO_MODE'] = False
    app.extensions['redis_client'] = FakeRedis()
    fetcher = DummyWeatherFetcher()
    days = fetcher.get_qweather_daily_forecast('都昌', days=1)['daily']
    results = {
        'array': days, 'no_meta': {'success': True, 'daily': days, 'meta': None},
        'empty': [], 'absent': None, 'empty_with_alias': {'success': True, 'daily': [], 'forecast': days},
    }
    monkeypatch.setattr(fetcher, 'get_qweather_daily_forecast', lambda *a, **kw: results[form])
    register_weather_fetcher(fetcher)
    valid = form in ('array', 'no_meta')
    meta = {'source': 'QWeather'}
    if not valid:
        meta['error'] = 'qweather_data_incomplete'
    for hit in (False, valid):
        assert get_qweather_forecast_with_cache('都昌', days=1) == (days if valid else [], hit, meta)


@pytest.mark.parametrize('first_expiry', ['response', 'meta'])
def test_provider_expiry_beats_both_cache_ttls(app, db_session, monkeypatch, first_expiry):
    from datetime import timedelta

    from core import weather

    app.config['DEMO_MODE'] = False
    redis = app.extensions['redis_client'] = FakeRedis()
    fetcher = DummyWeatherFetcher()
    original = fetcher.get_qweather_daily_forecast
    start = weather.utcnow() - timedelta(minutes=2)
    now = start
    monkeypatch.setattr(weather, 'utcnow', lambda: now)

    def forecast(city, days):
        result = original(city, days)
        for name, section in [('response', result), ('meta', result['meta'])]:
            section['expires_at'] = (now + timedelta(minutes=1 if name == first_expiry else 5)).isoformat()
        return result

    monkeypatch.setattr(fetcher, 'get_qweather_daily_forecast', forecast)
    weather.register_weather_fetcher(fetcher)
    read = weather.get_qweather_forecast_with_cache
    assert not read('都昌', days=1)[1]
    now += timedelta(seconds=59)
    assert read('都昌', days=1)[1]
    saved = redis.store.copy()
    redis.store.clear()
    assert read('都昌', days=1)[1]
    assert fetcher.qweather_forecast_calls == 1
    redis.store.update(saved)
    now += timedelta(seconds=1)
    assert not read('都昌', days=1)[1]
    assert read('都昌', days=1)[1]
    assert fetcher.qweather_forecast_calls == 2
