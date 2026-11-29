"""跨修复组验证迁移顺序和后台任务的预算归属。"""
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect


def test_migrations_have_a_single_head():
    migrations = Path(__file__).resolve().parents[1] / 'migrations'
    heads = ScriptDirectory(str(migrations)).get_heads()
    assert len(heads) == 1, f'发布前需将迁移归并为唯一 head，当前为 {heads}'


@pytest.mark.parametrize('starting_revision', [
    '0010_action_token_hardening', '0011_security_identity', '0011_security_budgets',
])
def test_security_upgrade_paths_preserve_users(monkeypatch, tmp_path, starting_revision):
    from tests.test_database_bootstrap import _create_test_app
    from core.app import run_migrations
    from core.extensions import db

    app = _create_test_app(monkeypatch, tmp_path / 'security-upgrade.db')
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / 'alembic.ini'))
    config.set_main_option('script_location', str(root / 'migrations'))
    config.set_main_option('sqlalchemy.url', app.config['SQLALCHEMY_DATABASE_URI'])
    with app.app_context():
        db.create_all()
        # 模拟完整的旧模型库，移除本轮新增表和字段。
        with db.engine.begin() as conn:
            conn.exec_driver_sql('DROP TABLE resource_leases')
            conn.exec_driver_sql('DROP TABLE resource_budgets')
            conn.exec_driver_sql('ALTER TABLE users DROP COLUMN authorized_community')
            conn.exec_driver_sql('ALTER TABLE api_tokens DROP COLUMN expires_at')
            conn.exec_driver_sql("INSERT INTO users (username, password_hash) VALUES ('preserved-owner', 'unused')")
            conn.exec_driver_sql("INSERT INTO api_tokens (user_id, token_hash) VALUES (1, 'synthetic-token-hash')")
        command.stamp(config, '0010_action_token_hardening')
        command.upgrade(config, starting_revision)
        with db.engine.begin() as conn:
            inspector = inspect(conn)
            assert MigrationContext.configure(conn).get_current_revision() == starting_revision
            assert ('resource_budgets' in inspector.get_table_names()) == (
                starting_revision == '0011_security_budgets')
            assert ('expires_at' in {c['name'] for c in inspector.get_columns('api_tokens')}) == (
                starting_revision == '0011_security_identity')
            if starting_revision == '0011_security_budgets':
                conn.exec_driver_sql("INSERT INTO resource_budgets (key, used, expires_at) "
                                     "VALUES ('synthetic-quota', 7, '2030-01-01')")
            if starting_revision == '0011_security_identity':
                conn.exec_driver_sql("UPDATE users SET authorized_community = 'approved-community'")
        run_migrations(app)
        run_migrations(app)
        with db.engine.connect() as conn:
            head = ScriptDirectory.from_config(config).get_current_head()
            assert MigrationContext.configure(conn).get_current_revision() == head
            assert conn.exec_driver_sql('SELECT username FROM users').scalar() == 'preserved-owner'
            expected_scope = 'approved-community' if starting_revision == '0011_security_identity' else None
            assert conn.exec_driver_sql('SELECT authorized_community FROM users').scalar() == expected_scope
            assert conn.exec_driver_sql('SELECT expires_at FROM api_tokens').scalar() is not None
            assert {'resource_budgets', 'resource_leases'} <= set(inspect(conn).get_table_names())
            if starting_revision == '0011_security_budgets':
                assert conn.exec_driver_sql("SELECT used FROM resource_budgets WHERE key='synthetic-quota'").scalar_one() == 7
        db.session.remove()
        db.engine.dispose()


def test_push_geocoding_uses_each_pair_owner(app, db_session, monkeypatch):
    from core.db_models import Pair, User
    from services.push import dispatch
    users = [User(username=f'budget-owner-{i}', password_hash='unused', push_enabled=True,
                  wxpusher_uid=f'UID_{i}') for i in range(2)]
    db_session.add_all(users)
    db_session.flush()
    for index, user in enumerate(users):
        db_session.add(Pair(caregiver_id=user.id, community_code='合成地点',
                            location_query=f'合成地点{index}', elder_code=f'budget-elder-{index}',
                            short_code=f'budget-short-{index}', status='active'))
    db_session.commit()
    seen = []
    def resolve(query, *, user_id):
        seen.append(user_id)
        return {'provider': 'fallback'}
    monkeypatch.setattr(dispatch, 'resolve_location', resolve)
    dispatch.dispatch_alerts()
    assert seen == [user.id for user in users]
