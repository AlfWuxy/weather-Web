"""离线验证显式归档。构造的日预报仅在临时测试库中存在。"""
from datetime import datetime, timedelta, timezone
import hashlib
import json

import pytest
from sqlalchemy import text

from core.constants import DEFAULT_CITY_LABEL
from core.db_models import ForecastCache, ForecastVintage
from core.heat_inputs import LOCAL
from services import forecast_batches as batches
from week_inputs import week

NOW = datetime(2026, 7, 18, 6, 30, tzinfo=LOCAL).astimezone(timezone.utc)
STAMP = NOW - timedelta(minutes=2)
SOURCE = f'qweather-only:{DEFAULT_CITY_LABEL}'


def _batch():
    rows, meta = week(at=STAMP - timedelta(minutes=5), start=NOW.astimezone(LOCAL).date())
    meta.update(fetched_at=STAMP.isoformat(), expires_at=(STAMP + timedelta(minutes=20)).isoformat())
    return {'meta': meta, 'daily': rows}


@pytest.fixture
def cli(app, db_session, monkeypatch):
    app.config.update(DEMO_MODE=False)
    monkeypatch.setattr(batches, 'utcnow', lambda: NOW)
    monkeypatch.setattr('requests.sessions.Session.request', lambda *a, **kw: pytest.fail('归档不得联网'))
    return app.test_cli_runner()


def _load(session, body, *, at=STAMP, place=SOURCE, mock=False):
    value = ForecastCache(location=place, days=7, fetched_at=at, is_mock=mock,
                          payload=body if isinstance(body, str) else json.dumps(body))
    session.add(value)
    session.commit()
    return value


def test_archive_cli_dry_run_duplicate_and_single_day_revision(cli, db_session):
    snapshot = _batch()
    cache = _load(db_session, snapshot)
    for row in snapshot['daily']:
        row.update(condition='小雨', condition_night='多云', wind_dir='北风', wind_speed_unit='km/h',
                   wind_speed=12, precip_probability=None, precip_probability_unit=None,
                   precip_probability_kind=None)
    cache.payload = json.dumps(snapshot)
    db_session.commit()
    result = cli.invoke(args=['archive-forecast'])
    assert result.exit_code == 0 and '只读检查' in result.output
    assert ForecastVintage.query.count() == 0
    for expected in (7, 0):
        result = cli.invoke(args=['archive-forecast', '--save'])
        assert result.exit_code == 0 and f'新增 {expected} 条' in result.output
    saved = ForecastVintage.query.order_by(ForecastVintage.target_date).all()
    assert [row.lead_day for row in saved] == list(range(7))
    for row in saved:
        assert hashlib.sha256(row.payload_json.encode()).hexdigest() == row.vintage_sha256
        assert set(json.loads(row.payload_json)) == {
            'version', 'source', 'origin_kind', 'updated_at', 'forecast_point_hash',
            'target_date', 'lead_day', 'temperature_unit', 'temperature_max', 'temperature_min',
        }
    # 再次取回相同版本不能重复计数，单独修订一天温度则保留两个版本。
    next_stamp = STAMP + timedelta(minutes=1)
    snapshot['meta']['fetched_at'] = next_stamp.isoformat()
    cache.fetched_at, cache.payload = next_stamp, json.dumps(snapshot)
    db_session.commit()
    assert '新增 0 条' in cli.invoke(args=['archive-forecast', '--save']).output
    snapshot['daily'][1].update(temperature_max=36, temperature_mean=30.5)
    cache.payload = json.dumps(snapshot)
    db_session.commit()
    assert '新增 1 条' in cli.invoke(args=['archive-forecast', '--save']).output
    assert ForecastVintage.query.count() == 8
    assert ForecastVintage.query.filter_by(lead_day=1).count() == 2


@pytest.mark.parametrize('fault', [
    'missing', 'private', 'fetched', 'malformed', 'duplicate', 'meta', 'point', 'truncated',
    'extra', 'mock', 'stale', 'legacy', 'demo', 'condition', 'wind', 'humidity', 'link',
    'unit', 'source', 'undated', 'unknown', 'string_temp', 'hour', 'mixed',
])
def test_unverified_cache_stops_without_fallback_or_private_output(cli, app, db_session, fault):
    x = _batch()
    meta, row = x['meta'], x['daily'][3]
    if fault == 'meta':
        meta['note'] = 'secret@example.invalid'
    elif fault == 'point':
        meta['location_code'] = 'other'
    elif fault == 'truncated':
        x['daily'].pop()
    elif fault == 'extra':
        row['note'] = 'secret@example.invalid'
    elif fault == 'stale':
        meta['expires_at'] = NOW.isoformat()
    elif fault == 'legacy':
        meta.pop('expires_at')
    elif fault == 'demo':
        app.config.update(DEMO_MODE=True)
    elif fault == 'condition':
        row['condition'] = 'secret@example.invalid'
    elif fault == 'wind':
        row['wind_speed_unit'] = 'm/s'
    elif fault == 'humidity':
        row['humidity'] = True
    elif fault == 'link':
        meta['fx_link'] = 'https://example.invalid/'
    elif fault == 'unit':
        row['temperature_unit'] = 'K'
    elif fault == 'source':
        row['data_source'] = 'Open-Meteo'
    elif fault == 'undated':
        meta.pop('fetched_at')
    elif fault == 'unknown':
        x['arbitrary'] = {}
    elif fault == 'string_temp':
        row['temperature_max'] = '36'
    elif fault == 'hour':
        row['sunrise'] = '33:10'
    elif fault == 'mixed':
        _load(db_session, _batch())
        row['update_time'] = NOW.isoformat()
    elif fault == 'duplicate':
        x = '{"daily":[],' + json.dumps(x)[1:]
    elif fault == 'malformed':
        x = '{'
    if fault != 'missing':
        _load(db_session, x, at=(STAMP - timedelta(minutes=1) if fault == 'fetched' else STAMP),
              place=('private' if fault == 'private' else SOURCE), mock=fault == 'mock')
    result = cli.invoke(args=['archive-forecast', '--save'])
    assert result.exit_code != 0 and '未能核验' in result.output
    assert 'secret@example.invalid' not in result.output
    assert ForecastVintage.query.count() == 0


def test_cache_cannot_be_written_from_web_or_incomplete_transaction(cli, app, db_session):
    x = _batch()
    _load(db_session, x)
    with app.test_request_context('/'):
        with pytest.raises(ValueError, match='archive_context'):
            batches.archive_cached_week(save=True)
        assert batches.persist_forecast_vintages(x['daily'], meta=x['meta']) == 0
    if db_session.get_bind().dialect.name == 'sqlite':
        db_session.execute(text("""
        CREATE TRIGGER stop_fourth BEFORE INSERT ON forecast_vintages WHEN NEW.lead_day = 3
        BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END
        """))
        db_session.commit()
        result = cli.invoke(args=['archive-forecast', '--save'])
        assert result.exit_code != 0 and 'synthetic failure' not in result.output
        assert ForecastVintage.query.count() == 0


def test_postgres_uses_returned_keys_even_if_bulk_rowcount_unknown():
    from types import SimpleNamespace
    from sqlalchemy.dialects import postgresql

    db_kind = postgresql.dialect()
    rows = _batch()
    records = batches._records(rows['daily'], rows['meta'])

    def execute(stmt):
        sql = str(stmt.compile(dialect=db_kind))
        assert 'DO NOTHING RETURNING forecast_vintages.id' in sql
        return SimpleNamespace(rowcount=-1, scalars=lambda: SimpleNamespace(all=lambda: [8, 11]))
    conn = SimpleNamespace(dialect=db_kind, execute=execute)
    assert batches._insert_count(conn, ForecastVintage.__table__, records) == 2


@pytest.mark.parametrize('fault', ['omitted', 'changed', 'preexisting'])
def test_silent_partial_batch_is_detected_even_if_caller_commits(cli, db_session, fault):
    if db_session.get_bind().dialect.name != 'sqlite':
        pytest.skip('本合成触发器限于临时 SQLite')
    snapshot = _batch()
    _load(db_session, snapshot)
    if fault == 'omitted':
        db_session.execute(text("""
            CREATE TRIGGER omit_day BEFORE INSERT ON forecast_vintages WHEN NEW.lead_day = 3
            BEGIN SELECT RAISE(IGNORE); END
        """))
    elif fault == 'changed':
        db_session.execute(text("""
            CREATE TRIGGER change_day AFTER INSERT ON forecast_vintages WHEN NEW.lead_day = 3
            BEGIN UPDATE forecast_vintages SET lead_day = 2 WHERE id = NEW.id; END
        """))
    else:
        original = batches._records(snapshot['daily'], snapshot['meta'])[3]
        db_session.add(ForecastVintage(**dict(original, payload_json='{}')))
    db_session.commit()
    with pytest.raises(ValueError, match='archive_mismatch'):
        batches.archive_cached_week(save=True)
    db_session.commit()
    assert ForecastVintage.query.count() == int(fault == 'preexisting')
    if fault == 'preexisting':
        assert ForecastVintage.query.one().payload_json == '{}'


def test_successful_archive_still_allows_outer_rollback(cli, db_session):
    _load(db_session, _batch())
    assert batches.archive_cached_week(save=True) == 7
    assert ForecastVintage.query.count() == 7
    db_session.rollback()
    assert ForecastVintage.query.count() == 0
