"""在临时 SQLite 与假供应商上验证地理编码租约的接管、发布与释放。"""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from threading import Event

import pytest

from core import resource_budget
from core.db_models import LocationCache
from core.extensions import db
from core.time_utils import utcnow
from services import location_resolver
from tests.test_resource_security import FakeGeocode


DEFAULT_CODE = '116.00,29.00'


@pytest.fixture
def geocode_app(app, db_session, monkeypatch):
    app.config.update(AMAP_WEB_SERVICE_KEY='fake-service', CITY_LOCATION_MAP={}, DEFAULT_LOCATION=DEFAULT_CODE)
    noon = utcnow().replace(hour=12, minute=0, second=0, microsecond=0)
    monkeypatch.setattr(resource_budget, 'utcnow', lambda: noon)
    return app


def _advance_lease_clock(monkeypatch):
    later = resource_budget.utcnow() + timedelta(seconds=21)
    monkeypatch.setattr(resource_budget, 'utcnow', lambda: later)


def _resolve_in_worker(app, query):
    with app.app_context():
        return location_resolver.resolve_location(query)


@pytest.mark.parametrize(('old_code', 'new_code'), [
    ('116.10,29.10', '116.20,29.20'),
    (None, '116.20,29.20'),
    ('116.10,29.10', None),
])
def test_takeover_keeps_new_positive_or_negative_cache(geocode_app, monkeypatch, old_code, new_code):
    query, other = '合成租约地点', '116.30,29.30'
    geocode_app.config['LOCATION_CACHE_MAX_ROWS'] = 2
    arrived, finish_old = Event(), Event()
    calls = []

    def request(*args, **kwargs):
        calls.append(kwargs['params']['address'])
        if len(calls) == 1:
            arrived.set()
            assert finish_old.wait(5)
            code = old_code
        else:
            code = new_code
        return FakeGeocode(data={'status': '1', 'geocodes': [{'location': code}] if code else []})

    monkeypatch.setattr(location_resolver.requests, 'get', request)
    assert location_resolver.resolve_location(other)['provider'] == 'raw'
    with ThreadPoolExecutor(max_workers=1) as pool:
        previous = pool.submit(_resolve_in_worker, geocode_app, query)
        try:
            assert arrived.wait(5)
            _advance_lease_clock(monkeypatch)
            winner = location_resolver.resolve_location(query)
            assert winner['location_code'] == (new_code or DEFAULT_CODE)
            # 失去发布权的请求也不能触发新的容量淘汰。
            geocode_app.config['LOCATION_CACHE_MAX_ROWS'] = 1
        finally:
            finish_old.set()
        assert previous.result(timeout=5)['location_code'] == (old_code or DEFAULT_CODE)

    cached = {row.query_text: (row.location_code, row.provider) for row in LocationCache.query.all()}
    assert cached == {
        query: (new_code or DEFAULT_CODE, 'amap' if new_code else 'negative'),
        other: (other, 'raw'),
    }
    assert location_resolver.resolve_location(query) == winner
    assert calls == [query, query]
    budget = resource_budget.ResourceBudget
    assert budget.query.filter(budget.key.like('GEOCODE:day:%')).one().used == 2


def test_old_request_cannot_write_or_release_a_live_replacement(geocode_app, monkeypatch):
    query, other = '尚在等待的合成地点', '其他槽位地点'
    replacement = None

    def request(*args, **kwargs):
        nonlocal replacement
        if kwargs['params']['address'] == query:
            _advance_lease_clock(monkeypatch)
            replacement = resource_budget.acquire_lease(query)
        return FakeGeocode()

    monkeypatch.setattr(location_resolver.requests, 'get', request)
    assert location_resolver.resolve_location(query)['provider'] == 'amap'
    assert replacement is not None and LocationCache.query.count() == 0
    assert location_resolver.resolve_location(other)['provider'] == 'amap'
    assert [row.query_text for row in LocationCache.query.all()] == [other]
    assert resource_budget.acquire_lease(query) is None
    resource_budget.release_lease(replacement)
    next_lease = resource_budget.acquire_lease(query)
    assert next_lease is not None and next_lease != replacement
    resource_budget.release_lease(next_lease)


@pytest.mark.parametrize('release_first', [False, True])
def test_unclaimed_expiry_and_explicit_release(geocode_app, monkeypatch, release_first):
    query = '慢速合成地点'
    acquired = []

    def capture(name):
        lease = resource_budget.acquire_lease(name)
        acquired.append(lease)
        return lease

    def request(*args, **kwargs):
        _advance_lease_clock(monkeypatch)
        if release_first:
            resource_budget.release_lease(acquired[0])
        return FakeGeocode()

    monkeypatch.setattr(location_resolver, 'acquire_lease', capture)
    monkeypatch.setattr(location_resolver.requests, 'get', request)
    assert location_resolver.resolve_location(query)['provider'] == 'amap'
    assert LocationCache.query.filter_by(query_text=query).count() == (0 if release_first else 1)


def test_publication_keeps_write_lock_after_owner_check(geocode_app, monkeypatch):
    checked, publish = Event(), Event()
    insert_ignore = resource_budget._insert_ignore

    def pause_before_capacity_lock(conn, table, values):
        if values['key'] == 'location-cache':
            checked.set()
            assert publish.wait(5)
        return insert_ignore(conn, table, values)

    monkeypatch.setattr(resource_budget, '_insert_ignore', pause_before_capacity_lock)
    monkeypatch.setattr(location_resolver.requests, 'get', lambda *args, **kwargs: FakeGeocode())
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(_resolve_in_worker, geocode_app, '合成事务地点')
        try:
            assert checked.wait(5)
            # 在发布事务尚未获取容量锁时，第二个 SQLite 连接已经无法接管租约。
            with closing(sqlite3.connect(db.engine.url.database, timeout=0)) as competing:
                with pytest.raises(sqlite3.OperationalError, match='locked'):
                    competing.execute('BEGIN IMMEDIATE')
        finally:
            publish.set()
        assert worker.result(timeout=5)['provider'] == 'amap'


def test_cache_write_failure_rolls_back_eviction_and_releases_slot(geocode_app, monkeypatch):
    expired, query = '合成过期地点', '合成重试地点'
    db.session.add(LocationCache(
        query_text=expired, provider='raw', location_code='116.30,29.30', updated_at=utcnow() - timedelta(days=31),
    ))
    db.session.commit()
    with db.engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TRIGGER reject_publication BEFORE INSERT ON location_cache "
            "BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END"
        )
    monkeypatch.setattr(location_resolver.requests, 'get', lambda *args, **kwargs: FakeGeocode())
    assert location_resolver.resolve_location(query)['provider'] == 'fallback'
    assert [row.query_text for row in LocationCache.query.all()] == [expired]
    with db.engine.begin() as conn:
        conn.exec_driver_sql('DROP TRIGGER reject_publication')
    assert location_resolver.resolve_location(query)['provider'] == 'amap'
    assert [row.query_text for row in LocationCache.query.all()] == [query]
