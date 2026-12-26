"""实况和预报共用缓存传输。调用方负责判断来源、日期与观测是否可用。"""
from contextlib import contextmanager
from datetime import timedelta
import json
import logging

from sqlalchemy import event, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import SingletonThreadPool, StaticPool

from core import redis_cache
from core.db_models import ForecastCache, WeatherCache
from core.extensions import db
from core.time_utils import ensure_utc_aware, utcnow
from utils.parsers import safe_json_loads

logger = logging.getLogger('core.weather')


_CURRENT = object()
_SQLITE_CONNECTION = 'weather_cache.sqlite_connection'


@event.listens_for(db.session.session_factory, 'after_begin')
def _remember_sqlite_connection(session, transaction, connection):
    # session.add() 也能开启逻辑事务，不能为了探测而向池中再借一个连接。
    if connection.dialect.name == 'sqlite' and not transaction.nested:
        session.info[_SQLITE_CONNECTION] = connection


@contextmanager
def _cache_connection(*, write=False):
    """前台只用短连接。SQLite 有业务连接时复用它的保存点，避免同库写锁。"""
    engine = db.engine
    if engine.dialect.name == 'sqlite':
        # 内存库可能在任意时刻把同一连接发给另一线程。借还它会提交或回滚对方的事务。
        if isinstance(engine.pool, (StaticPool, SingletonThreadPool)):
            yield None
            return
        active = db.session.info.get(_SQLITE_CONNECTION)
        if active is not None and not active.closed and active.engine is engine:
            if not write:
                yield active
                return
            # SQLite 的 SELECT 可能尚未开启物理事务。此时事务只包含本次缓存写入；
            # sqlite3 上下文会在提交被其他读者拒绝时自动回滚，不留下写锁。
            driver = active.connection.driver_connection
            with (active.begin_nested() if driver.in_transaction else driver):
                yield active
            return
    with (engine.begin() if write else engine.connect()) as connection:
        yield connection


class WeatherCacheEntry:
    """一次读取及其回填共用的键和行位置，不在请求间保存状态。"""

    def __init__(self, location, *, days=_CURRENT, source=None):
        # 沿用线上各类缓存的键、表和地点前缀，不让主源和备用源互相覆盖。
        if days is _CURRENT:
            self._redis_key = f'weather:current:{location.strip()}'
            self._table = WeatherCache.__table__
            self._identity = {'location': location}
        else:
            suffix = '' if days is None else f':{str(days).strip()}'
            if source == 'QWeather':
                self._redis_key = f'weather:qweather_forecast:{location.strip()}{suffix}'
                location = f'qweather-only:{location}'
            elif source == 'Open-Meteo':
                location = f'heat-workbench-openmeteo:{location}'
                self._redis_key = f'weather:{location}{suffix}'
            elif source is None:
                self._redis_key = f'weather:forecast:{location.strip()}{suffix}'
            else:
                raise ValueError('未知的预报缓存来源')
            self._table = ForecastCache.__table__
            self._identity = {'location': location, 'days': days}
        self._client = self._observed_raw = self._replaced_raw = None

    def _load(self, connection):
        table = self._table
        query = select(table).filter_by(**self._identity).order_by(
            table.c.fetched_at.desc(), table.c.id.desc()
        ).limit(1)
        return connection.execute(query).first()

    def candidates(self, ttl_minutes, *, allow_mock=True, allow_expired=None, clock=utcnow):
        """逐层交给调用方校验。只有未命中或调用方拒绝 Redis 内容时才查库。"""
        self._client = redis_cache.get_client()
        payload, self._observed_raw = redis_cache.read_json_with_raw(self._client, self._redis_key)
        if payload is not None:
            yield payload
        try:
            with _cache_connection() as connection:
                if connection is None:
                    return
                row = self._load(connection)
            if row is None or not row.fetched_at or (not allow_mock and row.is_mock):
                return
            payload = safe_json_loads(row.payload, None)
            if payload is None:
                return
            now = clock()
            age = now - ensure_utc_aware(row.fetched_at)
            if timedelta(0) <= age <= timedelta(minutes=ttl_minutes) or (
                allow_expired and allow_expired(payload, now)
            ):
                yield payload
        except Exception as exc:
            logger.warning('天气缓存读取失败，已跳过: %s', type(exc).__name__)

    def stage(self, connection, payload, fetched_at, *, is_mock=False):
        """在指定事务内写缓存行。后台预热须和对应日报一起提交或回滚。"""
        values = dict(payload=json.dumps(payload, ensure_ascii=False), fetched_at=fetched_at, is_mock=is_mock)
        table = self._table
        timestamp = table.c.fetched_at
        # 等待供应商期间预热可能已完成。只替换读过的版本，遇到并发变化最多再读一次。
        for _ in range(2):
            row = self._load(connection)
            if row is None:
                connection.execute(table.insert().values(**self._identity, **values))
                return True
            statement = table.update().where(
                table.c.id == row.id, table.c.payload == row.payload,
                or_(timestamp.is_(None), timestamp <= fetched_at, timestamp > utcnow()),
            )
            if connection.execute(statement.values(**values)).rowcount:
                self._replaced_raw = row.payload
                return True
        return False

    def publish(self, payload, fetched_at, ttl_seconds, *, is_mock=False):
        """前台缓存不得提交或回滚调用方的修改，也不在等待供应商时持有连接。"""
        try:
            with _cache_connection(write=True) as connection:
                if connection is not None and not self.stage(connection, payload, fetched_at, is_mock=is_mock):
                    return
        except IntegrityError:
            # 并发插入已抢先落库，不把当前响应发布到另一层。
            return
        except Exception as exc:
            self._replaced_raw = None
            logger.warning('天气缓存写入失败，已忽略: %s', type(exc).__name__)
        redis_cache.write_json_if_unchanged(
            self._client, self._redis_key, ttl_seconds, payload, self._observed_raw, self._replaced_raw,
        )
