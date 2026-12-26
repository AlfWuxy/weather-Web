"""前台缓存与调用方事务的边界，覆盖真实应用和工作台备用源。"""
import json
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.pool import SingletonThreadPool, StaticPool

from core import weather
from core.extensions import db
from core.db_models import ForecastCache, User, WeatherCache, WeatherData
from core.time_utils import today_local, utcnow
from services import heat_risk_workbench_forecast as workbench
from services.pipelines import sync_weather_cache as warmer


@pytest.fixture
def source(app, db_session, monkeypatch):
    app.config['DEMO_MODE'] = False
    app.extensions['redis_client'] = None
    current = {'data_source': 'QWeather', 'temperature': 0, 'humidity': 70}
    days = [
        {'date': (today_local() + timedelta(days=i)).isoformat(),
         'data_source': 'QWeather', 'temperature_max': 8, 'temperature_min': 0,
         'temperature_mean': 4, 'humidity': 75} for i in range(7)
    ]
    provider = Mock()
    provider.get_current_weather.return_value = current
    provider.get_weather_forecast.return_value = days
    provider.get_qweather_daily_forecast.return_value = {'success': True, 'daily': days}
    weather.register_weather_fetcher(provider)
    provider.openmeteo.return_value = [{**day, 'data_source': 'Open-Meteo'} for day in days]
    monkeypatch.setattr(workbench, '_fetch_openmeteo', provider.openmeteo)
    return provider


@pytest.mark.parametrize('reader, attribute, table, key', [
    (weather.get_weather_with_cache, 'get_current_weather', WeatherCache, '都昌县'),
    (weather.get_forecast_with_cache, 'get_weather_forecast', ForecastCache, '都昌县'),
    (weather.get_qweather_forecast_with_cache, 'get_qweather_daily_forecast', ForecastCache, 'qweather-only:都昌县'),
    (workbench.get_openmeteo_forecast_with_cache, 'openmeteo', ForecastCache, 'heat-workbench-openmeteo:都昌县'),
])
def test_read_through_cache_does_not_commit_business_changes(db_session, source, reader, attribute, table, key):
    actor = User(username='uncommitted', role='caregiver', password_hash='unused')
    db_session.add(actor)
    first = reader('都昌县')
    assert first[0] and (not isinstance(first, tuple) or not first[1])
    db_session.rollback()
    assert User.query.filter_by(username='uncommitted').count() == 0
    assert table.query.one().location == key
    second = reader('都昌县')
    assert second[0] == first[0] and (not isinstance(second, tuple) or second[1])
    assert getattr(source, attribute).call_count == 1


def test_already_flushed_sqlite_write_is_not_committed_or_rolled_back(db_session, source):
    actor = User(username='pending', role='caregiver', password_hash='unused')
    db_session.add(actor)
    db_session.flush()
    before = actor.id
    assert weather.get_weather_with_cache('都昌县')[0]['temperature'] == 0
    assert db_session.get(User, before) is actor
    db_session.rollback()
    assert db_session.get(User, before) is None


def test_bad_cache_write_does_not_rollback_business_changes(db_session, source):
    actor = User(username='kept', role='caregiver', password_hash='unused')
    db_session.add(actor)
    source.get_current_weather.return_value['uncacheable'] = object()
    assert weather.get_weather_with_cache('都昌县')[0]['temperature'] == 0
    db_session.commit()
    assert User.query.filter_by(username='kept').count() == 1
    assert WeatherCache.query.count() == 0


def test_latest_row_wins_and_only_that_row_is_refreshed(db_session, source):
    old = json.dumps([{'temperature_max': 41}])
    fetched = utcnow() - timedelta(hours=5)
    for payload in (old, '[]'):
        db_session.add(ForecastCache(location='都昌县', days=7, fetched_at=fetched, payload=payload))
    db_session.commit()
    fresh, hit = weather.get_forecast_with_cache('都昌县')
    assert not hit and fresh == source.get_weather_forecast.return_value
    first, second = ForecastCache.query.order_by(ForecastCache.id).all()
    assert first.payload == old and json.loads(second.payload) == fresh


def test_background_refresh_rolls_back_cache_with_observation(app, db_session, source, monkeypatch):
    monkeypatch.setattr(warmer, 'WeatherService', lambda: source)

    observed = []

    def fail_after_flush(*args):
        db_session.flush()
        observed.append(WeatherCache.query.one().location)
        raise RuntimeError('合成日报写入失败')

    monkeypatch.setattr(warmer, 'write_daily_observation', fail_after_flush)
    result = warmer.sync_weather_cache(['都昌县'], app=app)
    assert observed == ['都昌县']
    assert result['updated'] == 0
    assert WeatherCache.query.count() == 0


def test_forecast_without_days_cannot_replace_current_observation(app, db_session, source):
    cache = Mock()
    cache.get.return_value = None
    app.extensions['redis_client'] = cache
    current, _ = weather.get_weather_with_cache('都昌县')
    source.get_weather_forecast.return_value = []
    weather.get_forecast_with_cache('都昌县', days=None)
    assert json.loads(WeatherCache.query.one().payload) == current
    assert cache.get.call_args_list[1].args == ('weather:forecast:都昌县',)


def test_refresh_during_redis_read_is_not_future_weather(app, db_session, source):
    cache = Mock()
    app.extensions['redis_client'] = cache

    def refresh(key):
        db_session.add(WeatherCache(
            location='都昌县', payload=json.dumps(source.get_current_weather.return_value), fetched_at=utcnow(),
        ))
        db_session.commit()

    cache.get.side_effect = refresh
    assert weather.get_weather_with_cache('都昌县') == (source.get_current_weather.return_value, True)
    source.get_current_weather.assert_not_called()


def test_workbench_rejects_out_of_range_temperature_and_fetches(db_session, source):
    invalid = [dict(day, temperature_max=10**450) for day in source.openmeteo.return_value]
    db_session.add(ForecastCache(location='heat-workbench-openmeteo:都昌县', days=7,
                                 fetched_at=utcnow(), payload=json.dumps(invalid)))
    db_session.commit()
    assert workbench.get_openmeteo_forecast_with_cache('都昌县')[0]['temperature_max'] == 8
    source.openmeteo.assert_called_once()


@contextmanager
def _cache_database(monkeypatch, url, **options):
    # 只在当前用例内换池，让外层夹具仍能清理原数据库和连接。
    with monkeypatch.context() as patch:
        engine = create_engine(url, **options)
        try:
            patch.setitem(db.engines, None, engine)
            db.create_all()
            yield engine
        finally:
            db.session.remove()
            engine.dispose()


@pytest.mark.parametrize('pool', [StaticPool, SingletonThreadPool])
def test_cache_does_not_release_an_external_sqlite_transaction(db_session, source, monkeypatch, pool):
    with _cache_database(monkeypatch, 'sqlite://', poolclass=pool) as engine:
        with engine.begin() as conn:
            conn.execute(User.__table__.insert().values(username='external', role='caregiver', password_hash='unused'))
            assert weather.get_weather_with_cache('都昌县')[0]['temperature'] == 0
            assert conn.scalar(select(User.username)) == 'external'
            assert conn.connection.driver_connection.in_transaction


def test_pending_objects_do_not_reserve_the_last_connection(tmp_path, db_session, source, monkeypatch):
    with _cache_database(monkeypatch, f'sqlite:///{tmp_path / "one.db"}', pool_size=1, max_overflow=0, pool_timeout=0.1) as engine:
        db_session.add(User(username='pending', role='caregiver', password_hash='unused'))
        borrowed = []

        def observe(location):
            borrowed.append(engine.pool.checkedout())
            return {'temperature': 0, 'data_source': 'QWeather'}

        source.get_current_weather.side_effect = observe
        assert weather.get_weather_with_cache('都昌县')[0]['temperature'] == 0
        db_session.rollback()
        assert borrowed == [0]
        assert WeatherCache.query.count() == 1
        assert User.query.count() == 0


def test_shared_sqlite_cache_never_checks_out_the_callers_connection(db_session, source, monkeypatch):
    with _cache_database(monkeypatch, 'sqlite://', poolclass=StaticPool) as engine:
        checked_out = []
        event.listen(engine, 'checkout', lambda *args: checked_out.append(True))
        assert weather.get_weather_with_cache('都昌县')[0]['temperature'] == 0
        assert checked_out == []


def test_delayed_response_does_not_overwrite_concurrent_refresh(app, db_session, source):
    cache = app.extensions['redis_client'] = Mock()
    cache.get.return_value = None
    newer = {'data_source': 'QWeather', 'temperature': 22}

    def late_result(location):
        db_session.add(WeatherCache(location=location, payload=json.dumps(newer), fetched_at=utcnow()))
        db_session.commit()
        return {'data_source': 'QWeather', 'temperature': 12}

    source.get_current_weather.side_effect = late_result
    assert weather.get_weather_with_cache('都昌县')[0]['temperature'] == 12
    assert json.loads(WeatherCache.query.one().payload) == newer
    cache.setex.assert_not_called()
    cache.eval.assert_not_called()


def test_failed_cache_write_after_select_does_not_leave_a_write_lock(db_session, source):
    with db.engine.begin() as setup:
        setup.exec_driver_sql(
            "CREATE TRIGGER refuse BEFORE INSERT ON weather_cache BEGIN SELECT RAISE(ABORT, 'stop'); END"
        )
    reader = db_session.connection()
    reader.execute(select(User.username))
    assert weather.get_weather_with_cache('都昌县')[0]['temperature'] == 0
    with db.engine.begin() as other:
        other.exec_driver_sql('PRAGMA busy_timeout = 10')
        other.execute(User.__table__.insert().values(username='other', role='caregiver', password_hash='unused'))
    assert db_session.scalar(select(User.username)) == 'other'


def test_rejected_sqlite_commit_does_not_leave_the_callers_connection_locked(db_session, source):
    reader = db_session.connection()
    reader.exec_driver_sql('PRAGMA busy_timeout = 10')
    reader.execute(select(User.username)).all()
    db_session.add(User(username='pending', role='caregiver', password_hash='unused'))
    with db.engine.connect() as other:
        other.exec_driver_sql('BEGIN')
        other.execute(select(User.username)).all()
        assert weather.get_weather_with_cache('都昌县')[0]['temperature'] == 0
    with db.engine.begin() as third:
        third.exec_driver_sql('PRAGMA busy_timeout = 10')
        third.execute(User.__table__.insert().values(username='another', role='caregiver', password_hash='unused'))
    db_session.commit()
    assert set(db_session.scalars(select(User.username))) == {'pending', 'another'}


def test_foreground_insert_losing_a_unique_conflict_does_not_publish(app, db_session, source, isolated_redis_client):
    cache = app.extensions['redis_client'] = isolated_redis_client
    newer = {'data_source': 'QWeather', 'temperature': 22}

    def insert_before_old_result(conn, cursor, statement, *args):
        if not statement.startswith('INSERT INTO weather_cache') or conn.info.get('other'):
            return
        with db.engine.begin() as other:
            other.info['other'] = True
            other.execute(WeatherCache.__table__.insert().values(
                location='都昌县', fetched_at=utcnow(), payload=json.dumps(newer),
            ))

    event.listen(db.engine, 'before_cursor_execute', insert_before_old_result)
    try:
        assert weather.get_weather_with_cache('都昌县')[0]['temperature'] == 0
    finally:
        event.remove(db.engine, 'before_cursor_execute', insert_before_old_result)
    assert json.loads(WeatherCache.query.one().payload) == newer
    assert cache.get('weather:current:都昌县') is None


def test_delayed_redis_publication_keeps_the_intervening_result(app, db_session, source, isolated_redis_client):
    from core.weather_cache import WeatherCacheEntry

    cache = app.extensions['redis_client'] = isolated_redis_client
    entry = WeatherCacheEntry('都昌县')
    assert list(entry.candidates(10)) == []
    key = 'weather:current:都昌县'
    newer = json.dumps({'data_source': 'QWeather', 'temperature': 22})
    cache.setex(key, 600, newer)
    entry.publish(source.get_current_weather.return_value, utcnow(), 60)
    assert cache.get(key) == newer
    assert cache.ttl(key) > 500


def test_future_observation_does_not_block_valid_replacement(db_session, source):
    db_session.add(WeatherCache(
        location='都昌县', payload='{"temperature":22,"data_source":"QWeather"}',
        fetched_at=utcnow() + timedelta(days=7),
    ))
    db_session.commit()
    assert weather.get_weather_with_cache('都昌县') == (source.get_current_weather.return_value, False)
    assert weather.get_weather_with_cache('都昌县') == (source.get_current_weather.return_value, True)
    source.get_current_weather.assert_called_once()


@pytest.mark.parametrize('damaged', ['{', '', 'null'])
def test_real_redis_replaces_invalid_value(app, db_session, source, isolated_redis_client, damaged):
    cache = app.extensions['redis_client'] = isolated_redis_client
    key = 'weather:current:都昌县'
    cache.set(key, damaged)
    assert weather.get_weather_with_cache('都昌县') == (source.get_current_weather.return_value, False)
    assert json.loads(cache.get(key)) == source.get_current_weather.return_value
    assert cache.ttl(key) > 0


def test_redis_cache_errors_do_not_print_connection_details(app, caplog, monkeypatch):
    from core import redis_cache

    secret = 'synthetic-cache-canary'
    failure = ValueError('redis://:' + secret + '@invalid.local')
    with app.app_context():
        app.config['WEATHER_CACHE_REDIS_URL'] = 'redis://invalid.local'
        app.extensions.pop('redis_client', None)
        monkeypatch.setattr('redis.Redis.from_url', Mock(side_effect=failure))
        assert redis_cache.get_client() is None
        client = Mock()
        client.get.side_effect = failure
        client.eval.side_effect = failure
        assert redis_cache.read_json(client, 'k') is None
        redis_cache.write_json_if_unchanged(client, 'k', 60, {}, None)
    assert caplog.text.count('ValueError') >= 3
    assert secret not in caplog.text


@pytest.mark.parametrize('newest_first', [False, True])
def test_two_misses_keep_the_newest_observation_in_both_caches(
    app, db_session, source, isolated_redis_client, newest_first
):
    from core.weather_cache import WeatherCacheEntry

    cache = app.extensions['redis_client'] = isolated_redis_client
    old, new = WeatherCacheEntry('都昌县'), WeatherCacheEntry('都昌县')
    assert list(old.candidates(10)) == list(new.candidates(10)) == []
    now = utcnow()
    newer = {'temperature': 22, 'data_source': 'QWeather'}
    jobs = [(old, {'temperature': 12, 'data_source': 'QWeather'}, now - timedelta(seconds=1)), (new, newer, now)]
    for entry, payload, fetched_at in reversed(jobs) if newest_first else jobs:
        entry.publish(payload, fetched_at, 600)
    assert json.loads(WeatherCache.query.one().payload) == newer
    assert json.loads(cache.get('weather:current:都昌县')) == newer
    assert weather.get_weather_with_cache('都昌县') == (newer, True)
    source.get_current_weather.assert_not_called()


def test_refresh_rechecks_the_row_changed_after_select(app, db_session, source, isolated_redis_client):
    from core.weather_cache import WeatherCacheEntry

    cache = app.extensions['redis_client'] = isolated_redis_client
    key = 'weather:current:都昌县'
    now = utcnow()
    db_session.add(WeatherCache(location='都昌县', fetched_at=now - timedelta(hours=4), payload='{}'))
    db_session.commit()
    current = WeatherCacheEntry('都昌县')
    assert list(current.candidates(10)) == []
    prior = {'temperature': 12, 'data_source': 'QWeather'}
    latest = {'temperature': 22, 'data_source': 'QWeather'}
    interleaved = []

    def replace_before_write(conn, cursor, statement, *args):
        if not statement.startswith('UPDATE weather_cache') or interleaved:
            return
        interleaved.append(True)
        with db.engine.begin() as other:
            other.execute(WeatherCache.__table__.update().values(
                fetched_at=now - timedelta(seconds=1), payload=json.dumps(prior, ensure_ascii=False),
            ))
        cache.setex(key, 600, json.dumps(prior, ensure_ascii=False))

    event.listen(db.engine, 'before_cursor_execute', replace_before_write)
    try:
        current.publish(latest, now, 600)
    finally:
        event.remove(db.engine, 'before_cursor_execute', replace_before_write)
    assert interleaved
    assert json.loads(WeatherCache.query.one().payload) == json.loads(cache.get(key)) == latest


@pytest.mark.parametrize('observation', [
    {'temperature': 30, 'data_source': 'Mock', 'is_mock': True},
    {'temperature': 30, 'data_source': 'QWeather', 'is_demo': True},
    {'temperature': 30, 'data_source': 'QWeather', 'is_mock': True},
    {'temperature': 30, 'source': 'Mock'},
    {'temperature': 30}, {'temperature': False, 'data_source': 'Open-Meteo'},
])
def test_unverified_weather_cannot_enter_real_pages_or_daily_data(
    app, client, db_session, source, observation, monkeypatch
):
    source.get_current_weather.return_value = observation
    for prefix in ('/api', '/api/v1'):
        payload = client.get(prefix + '/weather/current').get_json()
        assert payload == {'success': False, 'message': '暂无天气数据'}
    monkeypatch.setattr(warmer, 'WeatherService', lambda: source)
    assert warmer.sync_weather_cache(['都昌县'], app=app)['updated'] == 0
    assert WeatherCache.query.count() == WeatherData.query.count() == 0


@pytest.mark.parametrize('provider', ['QWeather', 'Open-Meteo'])
def test_old_mock_cache_does_not_hide_a_live_zero_reading(app, db_session, source, provider):
    cache = app.extensions['redis_client'] = Mock()
    cache.get.return_value = json.dumps({'data_source': 'Mock', 'temperature': 20})
    db_session.add(WeatherCache(location='都昌县', payload='{"data_source":"QWeather","temperature":38}',
                                fetched_at=utcnow(), is_mock=True))
    db_session.commit()
    source.get_current_weather.return_value = {'source': provider, 'temperature': 0}
    observation, hit = weather.get_weather_with_cache('都昌县')
    assert not hit and observation == source.get_current_weather.return_value
    assert weather.is_qweather_online_weather(observation) == (provider == 'QWeather')
    assert WeatherCache.query.one().is_mock is False


def test_explicit_demo_skips_all_current_weather_storage(app, db_session, source):
    app.config['DEMO_MODE'] = True
    observation, hit = weather.get_weather_with_cache('都昌县')
    assert not hit and observation['is_demo'] and observation['is_mock']
    source.get_current_weather.assert_not_called()
    assert WeatherCache.query.count() == WeatherData.query.count() == 0


@pytest.mark.parametrize('fields, expected', [
    ({'data_source': 'Open-Meteo', 'aqi': 0, 'pm25': 0, 'aqi_estimated': True}, (None, None)),
    ({'data_source': 'QWeather', 'aqi': 501, 'pm25': -1}, (None, None)),
    ({'data_source': 'QWeather', 'aqi': 0, 'pm25': 0}, (0, 0)),
])
def test_air_quality_on_fresh_cache_and_prewarm_paths(
    client, app, db_session, source, monkeypatch, fields, expected
):
    observation = {'temperature': 0, 'humidity': 50, **fields}
    source.get_current_weather.return_value = observation.copy()
    for prefix, hit in (('/api', False), ('/api/v1', True)):
        data = client.get(prefix + '/weather/current').get_json()['data']
        assert data['from_cache'] is hit
        assert (data['aqi'], data['pm25']) == expected
    # 旧缓存可能已经保存了占位值，读取时仍要检查，不能修改供应商返回对象。
    cache = app.extensions['redis_client'] = Mock()
    cache.get.return_value = json.dumps(observation)
    cached, hit = weather.get_weather_with_cache('都昌县')
    assert hit and (cached['aqi'], cached['pm25']) == expected
    monkeypatch.setattr(warmer, 'WeatherService', lambda: source)
    assert warmer.sync_weather_cache(['都昌县'], app=app)['updated'] == 1
    daily = WeatherData.query.one()
    assert (daily.aqi, daily.pm25) == expected
    assert source.get_current_weather.return_value == observation


@pytest.mark.parametrize('reader, key, method', [
    (weather.get_forecast_with_cache, '都昌县', 'get_weather_forecast'),
    (weather.get_qweather_forecast_with_cache, 'qweather-only:都昌县', 'get_qweather_daily_forecast'),
])
def test_mock_database_flag_rejects_even_an_otherwise_valid_forecast(db_session, source, reader, key, method):
    payload = getattr(source, method).return_value
    db_session.add(ForecastCache(
        location=key, days=7, fetched_at=utcnow(), payload=json.dumps(payload), is_mock=True,
    ))
    db_session.commit()
    data, hit, *_ = reader('都昌县')
    assert not hit and data == source.get_weather_forecast.return_value
    getattr(source, method).assert_called_once()
    assert ForecastCache.query.one().is_mock is False
