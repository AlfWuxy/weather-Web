"""Windows 启动命令只能初始化新本地库，普通 init-db 仍可用于人工迁移。"""
from contextlib import closing
import ctypes
import ntpath
import os
from pathlib import Path, PureWindowsPath
import shlex
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest
from flask import Flask
from sqlalchemy.engine import make_url


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def launch(tmp_path, monkeypatch):
    # 直接执行批处理实际传给 Flask 的参数，所有库均放在本轮测试目录。
    lines = (ROOT / 'scripts/start.bat').read_text(encoding='utf-8').splitlines()
    line, = [line for line in lines if ' -m flask ' in line]
    command = shlex.split(line)
    assert command[:5] == ['%APP_PYTHON%', '-m', 'flask', '--app', 'app']
    assert lines.index(line) < lines.index('"%APP_PYTHON%" app.py')
    assert all('import_data' not in line for line in lines)

    import dotenv
    monkeypatch.setattr(dotenv, 'load_dotenv', lambda *args, **kwargs: False)
    monkeypatch.delenv('DEFAULT_ADMIN_USERNAME', raising=False)
    monkeypatch.delenv('DEFAULT_ADMIN_PASSWORD', raising=False)
    from core.app import register_cli
    from core.extensions import db

    app = Flask(__name__, instance_path=str(tmp_path))
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///自选数据库.db'
    db.init_app(app)
    register_cli(app)
    with app.app_context():
        yield app.test_cli_runner(), command[5:], db
        db.engine.dispose()


def test_first_start_creates_only_the_configured_schema(launch, tmp_path):
    runner, args, db = launch
    target = tmp_path / '自选数据库.db'
    assert not target.exists()
    result = runner.invoke(args=args)
    assert result.exit_code == 0, result.output
    with closing(sqlite3.connect(target)) as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert set(db.metadata.tables) <= tables
        assert conn.execute('SELECT version_num FROM alembic_version').fetchone()[0]
        assert conn.execute('SELECT count(*) FROM medical_records').fetchone()[0] == 0
    before = target.read_bytes()
    result = runner.invoke(args=args)
    assert result.exit_code == 0, result.output
    assert target.read_bytes() == before


def test_windows_start_preserves_historical_database_bytes(launch, tmp_path):
    runner, args, _ = launch
    target = tmp_path / '自选数据库.db'
    with closing(sqlite3.connect(target)) as conn:
        conn.execute('CREATE TABLE legacy (value TEXT)')
        conn.execute("INSERT INTO legacy VALUES ('synthetic')")
        conn.commit()
    before = target.read_bytes()
    result = runner.invoke(args=args)
    assert result.exit_code == 0, result.output
    assert target.read_bytes() == before


def test_windows_start_rechecks_schema_in_the_transaction(launch, tmp_path, monkeypatch):
    from core import app as application

    runner, args, _ = launch
    target = tmp_path / '自选数据库.db'
    claim = application._claim_new_sqlite_file

    def create_view_after_claim(app):
        assert claim(app)
        with closing(sqlite3.connect(target)) as conn:
            conn.execute('CREATE VIEW prior_view AS SELECT 1')
            conn.commit()
        return True

    monkeypatch.setattr(application, '_claim_new_sqlite_file', create_view_after_claim)
    result = runner.invoke(args=args)
    assert result.exit_code == 0, result.output
    with closing(sqlite3.connect(target)) as conn:
        assert conn.execute('SELECT name FROM sqlite_master').fetchall() == [('prior_view',)]


@pytest.mark.parametrize('url', ['postgresql://db.invalid/site', 'sqlite:///:memory:',
                                 'sqlite:///file:special.db?uri=true&mode=ro'])
def test_windows_start_skips_other_database_targets_without_connecting(launch, monkeypatch, url):
    runner, args, db = launch
    # 占位对象只提供 URL，没有数据库连接方法。
    with monkeypatch.context() as patch:
        patch.setitem(db.engines, None, SimpleNamespace(url=make_url(url)))
        result = runner.invoke(args=args)
    assert result.exit_code == 0, result.output


def test_windows_start_does_not_treat_an_existing_empty_file_as_ready(launch, tmp_path):
    runner, args, _ = launch
    target = tmp_path / '自选数据库.db'
    target.touch()
    result = runner.invoke(args=args)
    assert result.exit_code != 0 and '为空' in result.output
    assert target.read_bytes() == b''


def test_windows_start_checks_the_actual_type_of_mapped_drive_letters(launch, monkeypatch):
    from core import app as application

    drives = {'C:\\': 3, 'Z:\\': 4, 'X:\\': 0}
    kernel = SimpleNamespace(GetDriveTypeW=drives.__getitem__)
    monkeypatch.setattr(ctypes, 'windll', SimpleNamespace(kernel32=kernel), raising=False)
    monkeypatch.setattr(application, 'os', SimpleNamespace(name='nt'))
    assert application._is_local_database_path(PureWindowsPath('C:/local/site.db'))
    for path in ('Z:/share/site.db', 'X:/unknown/site.db', '//host/share/site.db'):
        assert not application._is_local_database_path(PureWindowsPath(path))


def test_windows_dependency_probe_detects_partial_install_without_an_index(tmp_path):
    script = (ROOT / 'scripts/start.bat').read_text(encoding='utf-8')
    active = script.index('set "APP_PYTHON=python"')
    ready = script.index('if not errorlevel 1 goto :database')
    fallback = script.index('if errorlevel 1 set "APP_PYTHON=.venv\\Scripts\\python.exe"')
    project_env = script.index('\nset "APP_PYTHON=.venv\\Scripts\\python.exe"')
    assert active < script.index('"%APP_PYTHON%" --version >nul 2>&1') < fallback
    assert fallback < script.index('call :check_deps') < ready < project_env
    line, = [line for line in script.splitlines() if '--dry-run' in line]
    args = shlex.split(line.partition(' >nul')[0])[1:]
    assert '--no-index' in args and '--isolated' in args
    repair, = [line for line in script.splitlines() if ' -m pip ' in line and '--dry-run' not in line]
    repair_args = shlex.split(repair)[1:] + ['--dry-run', '--no-index']
    assert '--isolated' in repair_args
    assert script.index('setlocal') < script.index(f'set "PIP_CONFIG_FILE={ntpath.devnull}"') < active
    packages = tmp_path / 'packages'
    metadata = packages / 'windows_start_probe-1.0.dist-info'
    metadata.mkdir(parents=True)
    (metadata / 'METADATA').write_text('Metadata-Version: 2.1\nName: windows-start-probe\nVersion: 1.0\n',
                                       encoding='utf-8')
    env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'WINDIR') if key in os.environ}
    env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path), PYTHONNOUSERSITE='1', PYTHONPATH=str(packages))
    bad_target = tmp_path / 'outside-project'
    bad_config = tmp_path / 'pip.ini'
    bad_config.write_text(f'[install]\ntarget = {bad_target}\n', encoding='utf-8')

    def accepts(options, config):
        result = subprocess.run([sys.executable, '-B', *options], cwd=tmp_path, capture_output=True,
                                env={**env, 'PIP_CONFIG_FILE': str(config)}, timeout=30)
        return result.returncode == 0

    # --isolated 单独使用时仍会读取显式配置。以当前平台的空设备重现批处理覆盖后的效果。
    manifest = tmp_path / 'requirements.txt'
    manifest.write_text('windows-start-probe==1.0', encoding='utf-8')
    assert not accepts(repair_args, bad_config)
    assert accepts(repair_args, os.devnull)
    for requirements, accepted in [('windows-start-probe==1.0', True),
                                   ('windows-start-probe==1.0\nmissing-windows-start-fixture==1', False)]:
        manifest.write_text(requirements, encoding='utf-8')
        assert accepts(args, os.devnull) == accepted
    assert not bad_target.exists()
