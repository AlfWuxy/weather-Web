"""只在内存库测试从旧档案到闭码、预报版本升级，绝不访问实际资料。"""
from importlib import import_module
from datetime import date

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa


def test_0017_upgrade_twice_repair_index_and_downgrade(monkeypatch):
    migration = import_module('migrations.versions.0017_holistic_prep_and_vintage')
    engine = sa.create_engine('sqlite:///:memory:')
    with engine.begin() as conn:
        conn.execute(sa.text('CREATE TABLE family_member_profiles (id integer PRIMARY KEY, anchor integer)'))
        conn.execute(sa.text('INSERT INTO family_member_profiles VALUES (1, 13)'))
        monkeypatch.setattr(migration, 'op', Operations(MigrationContext.configure(conn)))
        migration.upgrade()
        names = [col for col, _field in migration.NEW_PROFILE_COLUMNS]
        assert len(names) == 6
        fields = {c['name']: c for c in sa.inspect(conn).get_columns('family_member_profiles')}
        assert all(fields[name]['nullable'] for name in names)
        row = conn.execute(sa.text('SELECT * FROM family_member_profiles')).mappings().one()
        assert row['anchor'] == 13 and all(row[name] is None for name in names)
        vintage = sa.Table('forecast_vintages', sa.MetaData(), autoload_with=conn)
        version = dict(location='都昌县', issue_date=date(2026, 7, 27), target_date=date(2026, 7, 27),
                       lead_day=0, source='QWeather', vintage_sha256='a' * 64, payload_json='{}')
        conn.execute(vintage.insert().values(**version))
        conn.execute(vintage.insert().values(**dict(version, vintage_sha256='b' * 64)))
        with pytest.raises(sa.exc.IntegrityError), conn.begin_nested():
            conn.execute(vintage.insert().values(**version))
        conn.execute(sa.text('DROP INDEX ix_forecast_vintages_target_date'))
        migration.upgrade()
        assert conn.scalar(sa.select(sa.func.count()).select_from(vintage)) == 2
        indexes = {i['name'] for i in sa.inspect(conn).get_indexes('forecast_vintages')}
        assert indexes == {'ix_forecast_vintages_' + name for name in ('source', 'sha256', 'issue_date', 'target_date')}
        migration.downgrade()
        assert 'forecast_vintages' not in sa.inspect(conn).get_table_names()
        assert conn.execute(sa.text('SELECT * FROM family_member_profiles')).one() == (1, 13)
        assert [c['name'] for c in sa.inspect(conn).get_columns('family_member_profiles')] == ['id', 'anchor']
        migration.upgrade()
        assert conn.scalar(sa.select(sa.func.count()).select_from(vintage)) == 0
    engine.dispose()
