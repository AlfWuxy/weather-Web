# -*- coding: utf-8 -*-
"""空数据库初始化链路回归测试。"""
import io
import logging
import os
import shutil
import subprocess
import sys
from argparse import Namespace
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from flask import Flask
from sqlalchemy import URL, create_engine, event, inspect


ROOT_DIR = Path(__file__).resolve().parents[1]


@pytest.fixture
def make_test_app(monkeypatch, request):
    """为每个临时 SQLite 应用登记独立的引擎清理。"""
    monkeypatch.setenv('SECRET_KEY', 'database-bootstrap-test-secret-key')
    monkeypatch.setenv('PAIR_TOKEN_PEPPER', 'database-bootstrap-test-pair-pepper')
    monkeypatch.setenv('DEBUG', 'true')
    monkeypatch.setenv('DEMO_MODE', '1')
    monkeypatch.setenv('RATE_LIMIT_STORAGE_URI', 'memory://')
    monkeypatch.setenv('REDIS_URL', '')
    monkeypatch.setenv('QWEATHER_KEY', '')
    monkeypatch.setenv('QWEATHER_API_BASE', '')
    monkeypatch.setenv('AMAP_KEY', '')
    monkeypatch.setenv('SILICONFLOW_API_KEY', '')
    monkeypatch.setenv('SENTRY_DSN', '')
    monkeypatch.delenv('DEFAULT_ADMIN_USERNAME', raising=False)
    monkeypatch.delenv('DEFAULT_ADMIN_PASSWORD', raising=False)

    from core.app import create_app
    from core.extensions import db

    def make(database_path):
        monkeypatch.setenv('DATABASE_URI', f'sqlite:///{database_path.as_posix()}')
        app = create_app()
        with app.app_context():
            request.addfinalizer(db.engine.dispose)
        return app

    return make


def _assert_schema_is_at_head(app):
    """确认模型表已经创建，且 Alembic 版本位于当前 head。"""
    from core.extensions import db

    alembic_config = Config(str(ROOT_DIR / 'alembic.ini'))
    alembic_config.set_main_option('script_location', str(ROOT_DIR / 'migrations'))
    expected_head = ScriptDirectory.from_config(alembic_config).get_current_head()

    with app.app_context():
        actual_tables = set(inspect(db.engine).get_table_names())
        expected_tables = set(db.metadata.tables)
        assert expected_tables <= actual_tables

        with db.engine.connect() as connection:
            current_revision = MigrationContext.configure(connection).get_current_revision()
        assert current_revision == expected_head


def test_init_db_bootstraps_fresh_database_and_is_idempotent(make_test_app, tmp_path):
    """全新数据库应能初始化，并允许安全重复执行。"""
    app = make_test_app(tmp_path / 'fresh.db')
    runner = app.test_cli_runner()

    first_result = runner.invoke(args=['init-db'])
    assert first_result.exit_code == 0, first_result.output
    assert 'Database initialized.' in first_result.output
    _assert_schema_is_at_head(app)
    assert app.test_client().get('/register').status_code == 200

    from core.db_models import User
    from core.extensions import db

    # 第二次初始化必须走已有数据库升级路径，并保留原有业务数据。
    with app.app_context():
        user = User(username='bootstrap-existing-user')
        user.set_password('bootstrap-test-password')
        db.session.add(user)
        db.session.commit()

    second_result = runner.invoke(args=['init-db'])
    assert second_result.exit_code == 0, second_result.output
    _assert_schema_is_at_head(app)
    with app.app_context():
        assert User.query.filter_by(username='bootstrap-existing-user').count() == 1


def test_init_db_recovers_empty_alembic_version_shell(make_test_app, tmp_path):
    """此前失败只留下版本表时，初始化应能重新完成。"""
    app = make_test_app(tmp_path / 'retry.db')

    from core.extensions import db

    with app.app_context():
        with db.engine.begin() as connection:
            connection.exec_driver_sql(
                'CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)'
            )

    result = app.test_cli_runner().invoke(args=['init-db'])
    assert result.exit_code == 0, result.output
    _assert_schema_is_at_head(app)


def test_each_application_initializes_its_own_database(make_test_app, tmp_path):
    from core.app import ensure_db_ready
    from core.db_models import User
    from core.extensions import db

    for name in ('first', 'second'):
        instance = make_test_app(tmp_path / f'{name}.db')
        instance.config.update(DEFAULT_ADMIN_USERNAME=name, DEFAULT_ADMIN_PASSWORD='fixture-password')
        with instance.app_context():
            # 空库首次探测后仍可重试，另一个实例的成功不能屏蔽本次初始化。
            ensure_db_ready(instance)
            db.create_all()
            ensure_db_ready()
            ensure_db_ready(instance)
            assert User.query.filter_by(username=name).count() == 1


@pytest.mark.parametrize('uri', [
    'sqlite:///health_weather.db',
    'sqlite:///:memory:',
    'sqlite:///literal%name.db',
    URL.create('sqlite+pysqlite', database='object%name.db'),
])
def test_init_db_uses_the_bound_application_engine(monkeypatch, request, tmp_path, uri):
    from core.app import register_cli
    from core.extensions import db

    monkeypatch.chdir(tmp_path)
    instance = Flask(__name__, instance_path=str(tmp_path / 'instance'))
    instance.config['SQLALCHEMY_DATABASE_URI'] = uri
    db.init_app(instance)
    with instance.app_context():
        request.addfinalizer(db.engine.dispose)
    register_cli(instance)
    # 模拟另一应用之后配置了不同数据库；调用方的引擎仍应生效。
    other = tmp_path / 'other.db'
    monkeypatch.setenv('DATABASE_URI', f'sqlite:///{other}')
    for _ in range(2):
        result = instance.test_cli_runner().invoke(args=['init-db'])
        assert result.exit_code == 0, result.exception
        _assert_schema_is_at_head(instance)
    assert not other.exists()
    assert not (tmp_path / 'health_weather.db').exists()


@pytest.mark.parametrize('binding', ['current_app', 'engine', 'connection', 'connection_in_transaction'])
def test_alembic_honors_app_or_explicit_bind(make_test_app, monkeypatch, request, tmp_path, binding):
    from core.extensions import db

    app = make_test_app(tmp_path / 'app.db')
    decoy = tmp_path / 'unrelated.db'
    monkeypatch.setenv('DATABASE_URI', f'sqlite:///{decoy}')
    config = Config(str(ROOT_DIR / 'alembic.ini'))
    config.set_main_option('script_location', str(ROOT_DIR / 'migrations'))
    with app.app_context():
        if binding == 'current_app':
            engine = db.engine
        else:
            engine = create_engine('sqlite://')
            request.addfinalizer(engine.dispose)
        caller_pool = engine.pool
        with engine.connect() as connection:
            if binding == 'engine':
                config.attributes['engine'] = engine
            elif binding.startswith('connection'):
                config.attributes['connection'] = connection
            if binding == 'connection_in_transaction':
                transaction = connection.begin()
            with pytest.raises(CommandError, match='missing_revision'):
                command.stamp(config, 'missing_revision')
            assert engine.pool is caller_pool and not connection.closed
            if binding == 'connection_in_transaction':
                assert transaction.is_active
            command.stamp(config, 'head')
            assert engine.pool is caller_pool
            assert MigrationContext.configure(connection).get_current_revision() == (
                ScriptDirectory.from_config(config).get_current_head()
            )
            if binding != 'current_app':
                assert not (tmp_path / 'app.db').exists()
            if binding == 'connection_in_transaction':
                transaction.rollback()
        if binding == 'connection_in_transaction':
            assert inspect(engine).get_table_names() == []
    assert not decoy.exists()


@pytest.mark.parametrize('revision', ['head', 'missing_revision'])
def test_standalone_migration_closes_connections_on_success_and_failure(
    make_test_app, monkeypatch, tmp_path, revision,
):
    from core.extensions import db

    app = make_test_app(tmp_path / 'owned.db')
    monkeypatch.setattr('core.app.create_app', lambda *, register_blueprints: app)
    with app.app_context():
        engine = db.engine
    opened, closed = [], []
    event.listen(engine, 'connect', lambda connection, _: opened.append(id(connection)))
    event.listen(engine, 'close', lambda connection, _: closed.append(id(connection)))

    config = Config(str(ROOT_DIR / 'alembic.ini'))
    config.set_main_option('script_location', str(ROOT_DIR / 'migrations'))
    if revision == 'head':
        command.stamp(config, revision)
    else:
        with pytest.raises(CommandError, match=revision):
            command.stamp(config, revision)

    # 在测试夹具回收前核对底层实际连接，而非仅检查会话或 SQLAlchemy 包装对象。
    assert opened and sorted(closed) == sorted(opened)


def test_standalone_offline_sql_uses_flask_url_without_connecting(monkeypatch, tmp_path):
    target = tmp_path / 'offline%db.sqlite'
    monkeypatch.setenv('DATABASE_URI', f'sqlite:///{target}')
    output = io.StringIO()
    config = Config(str(ROOT_DIR / 'alembic.ini'), output_buffer=output)
    config.set_main_option('script_location', str(ROOT_DIR / 'migrations'))
    command.stamp(config, 'head', sql=True)
    assert 'INSERT INTO alembic_version' in output.getvalue()
    assert ScriptDirectory.from_config(config).get_current_head() in output.getvalue()
    command.upgrade(config, '0001_feature_extensions', sql=True)
    assert 'ALTER TABLE health_risk_assessments' in output.getvalue()
    assert not target.exists()


def test_interrupted_sqlite_bootstrap_rolls_back_before_retry(make_test_app, monkeypatch, tmp_path):
    from core.extensions import db

    app = make_test_app(tmp_path / 'interrupted.db')

    def interrupt_stamp(*args, **kwargs):
        raise RuntimeError('合成的版本写入失败')

    with monkeypatch.context() as patch:
        patch.setattr(command, 'stamp', interrupt_stamp)
        first = app.test_cli_runner().invoke(args=['init-db'])
        assert isinstance(first.exception, RuntimeError)
    with app.app_context():
        assert inspect(db.engine).get_table_names() == []
    retry = app.test_cli_runner().invoke(args=['init-db'])
    assert retry.exit_code == 0, retry.exception
    _assert_schema_is_at_head(app)


@pytest.fixture
def migration_checkout(tmp_path):
    # 复制运行代码到临时部署目录，外部进程产生的 instance/ 和数据库均与仓库隔离。
    checkout = tmp_path / 'checkout'
    for folder in ('core', 'blueprints', 'migrations', 'models', 'services', 'utils'):
        shutil.copytree(ROOT_DIR / folder, checkout / folder, ignore=shutil.ignore_patterns('__pycache__'))
    (checkout / 'scripts').mkdir()
    shutil.copy2(ROOT_DIR / 'scripts/server_migrate.sh', checkout / 'scripts')
    shutil.copy2(ROOT_DIR / 'alembic.ini', checkout)
    shutil.copy2(ROOT_DIR / 'app.py', checkout)
    (checkout / 'instance').mkdir()
    return checkout


def run_checkout(checkout, uri, *args):
    env = {**os.environ, 'DATABASE_URI': uri, 'VENV_PY': sys.executable}
    env.pop('PYTHONPATH', None)
    result = subprocess.run(args, cwd=checkout, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_server_migrate_and_standalone_share_relative_instance_database(migration_checkout):
    from core.db_models import LocationCache

    checkout = migration_checkout
    target = checkout / 'instance' / 'health_weather.db'
    engine = create_engine(URL.create('sqlite', database=str(target)))
    try:
        with engine.begin() as connection:
            LocationCache.__table__.create(connection)
            connection.exec_driver_sql(
                "INSERT INTO location_cache (query, location_code, raw_json) "
                "VALUES ('synthetic', 'preserved', 'prior payload')"
            )

        uri = 'sqlite:///health_weather.db'
        first = run_checkout(checkout, uri, 'bash', 'scripts/server_migrate.sh')
        assert 'adopted unversioned schema through 0002_schema_fixes' in first
        second = run_checkout(checkout, uri, 'bash', 'scripts/server_migrate.sh')
        assert 'skip stamp' in second and 'OK: pilot tables present' in second
        cli_output = run_checkout(checkout, uri, sys.executable, '-m', 'flask', '--app', 'app', 'init-db')
        assert 'Database initialized.' in cli_output
        with engine.connect() as connection:
            # 0011 迁移会清理旧 raw_json；直接标记 head 会留下这个值。
            row = connection.exec_driver_sql('SELECT location_code, raw_json FROM location_cache').one()
            assert row == ('preserved', None)
            head = MigrationContext.configure(connection).get_current_revision()
    finally:
        engine.dispose()
    assert head in run_checkout(checkout, uri, sys.executable, '-m', 'alembic', 'current')
    assert not (checkout / 'health_weather.db').exists()


@pytest.mark.parametrize('uri', ['sqlite:///fresh%name.db', 'sqlite:///:memory:'])
def test_server_migrate_bootstraps_new_database_in_one_process(migration_checkout, uri):
    output = run_checkout(migration_checkout, uri, 'bash', 'scripts/server_migrate.sh')
    assert 'OK: pilot tables present' in output
    assert not (migration_checkout / 'fresh%name.db').exists()


@pytest.mark.parametrize('entry,empty_version', [('cli', False), ('server', False), ('server', True)])
def test_unversioned_legacy_audit_data_is_readable_after_adoption(migration_checkout, entry, empty_version):
    from core.db_models import AuditLog
    from sqlalchemy.orm import Session

    path = migration_checkout / 'instance' / 'legacy-audit.db'
    engine = create_engine(URL.create('sqlite', database=str(path)))
    try:
        with engine.begin() as connection:
            AuditLog.__table__.create(connection)
            connection.exec_driver_sql('ALTER TABLE audit_logs RENAME COLUMN extra_data TO metadata')
            connection.exec_driver_sql(
                "INSERT INTO audit_logs (action, metadata) VALUES ('synthetic', 'preserved')"
            )
            if empty_version:
                connection.exec_driver_sql('CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)')
        command = ('bash', 'scripts/server_migrate.sh') if entry == 'server' else (
            sys.executable, '-m', 'flask', '--app', 'app', 'init-db')
        run_checkout(migration_checkout, 'sqlite:///legacy-audit.db', *command)
        with Session(engine) as session:
            assert session.query(AuditLog).filter_by(action='synthetic').one().extra_data == 'preserved'
    finally:
        engine.dispose()


def test_previously_stamped_database_reports_missing_columns(make_test_app, tmp_path):
    from core.extensions import db

    app = make_test_app(tmp_path / 'wrongly-stamped.db')
    runner = app.test_cli_runner()
    assert runner.invoke(args=['init-db']).exit_code == 0
    with app.app_context(), db.engine.begin() as connection:
        connection.exec_driver_sql('ALTER TABLE audit_logs RENAME COLUMN extra_data TO metadata')
    result = runner.invoke(args=['init-db'])
    assert result.exit_code != 0
    assert 'audit_logs' in str(result.exception) and 'extra_data' in str(result.exception)


@pytest.mark.parametrize('caller', ['flask', 'alembic_options'])
def test_in_process_migration_preserves_host_logging(make_test_app, tmp_path, caplog, caller):
    app = make_test_app(tmp_path / 'logging.db')
    audit_logger = logging.getLogger('core.audit')
    handlers = list(logging.getLogger().handlers)
    with caplog.at_level(logging.WARNING, logger='core.audit'):
        audit_logger.warning('migration-before')
        if caller == 'flask':
            result = app.test_cli_runner().invoke(args=['init-db'])
            assert result.exit_code == 0, result.exception
        else:
            config = Config(str(ROOT_DIR / 'alembic.ini'), cmd_opts=Namespace(x=['mode=local']))
            config.set_main_option('script_location', str(ROOT_DIR / 'migrations'))
            command.stamp(config, 'head')
        audit_logger.warning('migration-after')
    assert logging.getLogger().handlers == handlers
    assert 'migration-before' in caplog.messages and 'migration-after' in caplog.messages
