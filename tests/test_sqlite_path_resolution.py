import gzip
import importlib.util
import os
import shutil
import sqlite3
from contextlib import closing
import subprocess
import sys
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.config import resolve_database_uri, resolve_sqlite_db_path


def _load_reset_admin_module():
    module_path = ROOT_DIR / "scripts" / "reset_admin.py"
    spec = importlib.util.spec_from_file_location("reset_admin_module", module_path)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_resolve_sqlite_db_path_matches_instance_path():
    db_path = resolve_sqlite_db_path("sqlite:///health_weather.db", ROOT_DIR)
    assert db_path == (ROOT_DIR / "instance" / "health_weather.db").resolve()


def test_resolve_database_uri_defaults_to_relative_instance_database(monkeypatch):
    monkeypatch.delenv("DATABASE_URI", raising=False)
    assert resolve_database_uri() in {
        "sqlite:///health_weather.db",
        f"sqlite:///{(ROOT_DIR / 'storage' / 'health_weather.db').as_posix()}",
        f"sqlite:///{(ROOT_DIR / 'instance' / 'health_weather.db').as_posix()}",
    }


def test_reset_admin_resolves_default_database_uri_to_instance(monkeypatch):
    module = _load_reset_admin_module()
    monkeypatch.setenv("DATABASE_URI", "sqlite:///health_weather.db")
    resolved = module._resolve_db_path(None)
    expected = (Path(module.ROOT_DIR) / "instance" / "health_weather.db").resolve()
    assert resolved == expected


def test_backup_script_parses_relative_sqlite_uri_to_instance_path():
    script_path = ROOT_DIR / "scripts" / "backup.sh"
    command = (
        f"source '{script_path}' >/dev/null 2>&1; "
        f"PROJECT_DIR='{ROOT_DIR}'; "
        "parse_sqlite_path 'sqlite:///health_weather.db'"
    )
    result = subprocess.run(
        ["bash", "-lc", command],
        check=True,
        capture_output=True,
        text=True,
    )
    expected = str((ROOT_DIR / "instance" / "health_weather.db").resolve())
    assert result.stdout.strip() == expected


def _backup_env(**overrides):
    env = os.environ.copy()
    for key in ("DATABASE_URI", "DEFAULT_DB_FILE", "ENV_FILE", "BACKUP_DIR"):
        env.pop(key, None)
    env.update({key: str(value) for key, value in overrides.items()})
    return env


def test_backup_project_dir_does_not_follow_external_env_file(tmp_path):
    script_path = ROOT_DIR / "scripts" / "backup.sh"
    env_file = tmp_path / "external" / ".env"
    result = subprocess.run(
        ["bash", "-c", f"source '{script_path}'; printf '%s' \"$PROJECT_DIR\""],
        check=True,
        capture_output=True,
        text=True,
        env=_backup_env(ENV_FILE=env_file),
    )
    assert result.stdout == str(ROOT_DIR)


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("sqlite:///health_weather.db", "/srv/case/instance/health_weather.db"),
        ("sqlite:///storage/live.db?mode=ro", "/srv/case/storage/live.db"),
        ("sqlite:////var/lib/case/live.db", "/var/lib/case/live.db"),
        ("sqlite+pysqlite:///health_weather.db", "/srv/case/instance/health_weather.db"),
        ("sqlite+pysqlite:////var/lib/case/live.db?timeout=10", "/var/lib/case/live.db"),
    ],
)
def test_backup_script_sqlite_uri_matrix(uri, expected):
    script_path = ROOT_DIR / "scripts" / "backup.sh"
    command = f"source '{script_path}'; PROJECT_DIR=/srv/case; parse_sqlite_path '{uri}'"
    result = subprocess.run(["bash", "-c", command], check=True, capture_output=True, text=True)
    assert result.stdout.strip() == expected


def test_backup_script_rejects_non_sqlite_uri(tmp_path):
    script_path = ROOT_DIR / "scripts" / "backup.sh"
    env_file = tmp_path / ".env"
    env_file.write_text("DATABASE_URI=postgresql://db.example/live\n", encoding="utf-8")
    result = subprocess.run(
        ["bash", str(script_path), "--if-present"],
        capture_output=True,
        text=True,
        env=_backup_env(PROJECT_DIR=tmp_path, ENV_FILE=env_file),
    )
    assert result.returncode == 2
    assert "仅支持 sqlite" in result.stderr


def test_backup_script_missing_source_fails_unless_if_present(tmp_path):
    script_path = ROOT_DIR / "scripts" / "backup.sh"
    env_file = tmp_path / ".env"
    env_file.write_text("DATABASE_URI='sqlite:///missing.db' # 首次部署\n", encoding="utf-8")
    env = _backup_env(PROJECT_DIR=tmp_path, ENV_FILE=env_file)

    required = subprocess.run(["bash", str(script_path)], capture_output=True, text=True, env=env)
    optional = subprocess.run(
        ["bash", str(script_path), "--if-present"], capture_output=True, text=True, env=env
    )

    assert required.returncode == 3
    assert "拒绝创建空备份" in required.stderr
    assert optional.returncode == 0
    assert "按 --if-present 跳过备份" in optional.stdout
    assert not (tmp_path / "backups").exists()


@pytest.mark.skipif(not shutil.which("sqlite3"), reason="需要 SQLite 命令行")
@pytest.mark.parametrize(
    ("sources", "override", "expected"),
    [
        (("storage",), "", "storage"),
        (("instance", "storage"), "", "storage"),
        (("instance", "storage"), "instance", "instance"),
    ],
)
def test_backup_selects_live_database_without_uri(tmp_path, sources, override, expected):
    for source in sources:
        directory = tmp_path / source
        directory.mkdir()
        with closing(sqlite3.connect(directory / "health_weather.db")) as connection, connection:
            connection.execute("CREATE TABLE marker (name TEXT)")
            connection.execute("INSERT INTO marker VALUES (?)", (source,))
    env = _backup_env(PROJECT_DIR=tmp_path)
    if override:
        env["DEFAULT_DB_FILE"] = str(tmp_path / override / "health_weather.db")
    result = subprocess.run(
        ["bash", str(ROOT_DIR / "scripts/backup.sh"), "--if-present"],
        capture_output=True, text=True, env=env,
    )
    assert result.returncode == 0, result.stderr
    archive, = (tmp_path / "backups").glob("*.gz")
    restored = tmp_path / "restored.db"
    restored.write_bytes(gzip.decompress(archive.read_bytes()))
    with closing(sqlite3.connect(restored)) as db:
        assert db.execute("SELECT name FROM marker").fetchone() == (expected,)


@pytest.mark.parametrize("uri", ["sqlite:///:memory:", "postgresql://db.example/live", "sqlite:///"])
def test_maintenance_never_falls_back_from_an_explicit_non_file_uri(tmp_path, monkeypatch, uri):
    module = _load_reset_admin_module()
    monkeypatch.setattr(module, "ROOT_DIR", tmp_path)
    monkeypatch.setenv("DATABASE_URI", uri)
    with pytest.raises(RuntimeError, match="sqlite|SQLite"):
        module._resolve_db_path(None)
    assert module._resolve_db_path(tmp_path / "explicit.db") == tmp_path / "explicit.db"
    result = subprocess.run(
        ["bash", str(ROOT_DIR / "scripts/backup.sh"), "--if-present"],
        capture_output=True, text=True, env=_backup_env(PROJECT_DIR=tmp_path, DATABASE_URI=uri),
    )
    assert result.returncode == 2
    assert uri not in result.stderr


def test_maintenance_respects_config_file_then_process_override(tmp_path, monkeypatch):
    module = _load_reset_admin_module()
    monkeypatch.setattr(module, "ROOT_DIR", tmp_path)
    monkeypatch.delenv("DATABASE_URI", raising=False)
    monkeypatch.delenv("ENV_FILE", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "DATABASE_URI=sqlite:///old.db\n"
        "DATABASE_URI = 'sqlite+pysqlite:///storage/a#b.db?timeout=10' # 新库\n",
        encoding="utf-8",
    )
    expected = tmp_path / "storage" / "a#b.db"
    assert module._resolve_db_path(None) == expected
    result = subprocess.run(
        ["bash", str(ROOT_DIR / "scripts/backup.sh"), "--if-present"],
        capture_output=True, text=True, env=_backup_env(PROJECT_DIR=tmp_path),
    )
    assert result.returncode == 0 and str(expected) in result.stdout
    monkeypatch.setenv("DATABASE_URI", "sqlite:///process.db")
    assert module._resolve_db_path(None) == tmp_path / "instance" / "process.db"


@pytest.mark.parametrize("configured", [
    "", "'sqlite:///open.db", '"sqlite:///bad.db" suffix',
    "sqlite:///first.db\nDATABASE_URI",
    'sqlite:///first.db\nOTHER="multiline\nDATABASE_URI=sqlite:///hidden.db\nlast"',
])
def test_broken_uri_never_allows_optional_backup_to_skip(tmp_path, configured):
    (tmp_path / ".env").write_text("DATABASE_URI=" + configured, encoding="utf-8")
    result = subprocess.run(
        ["bash", str(ROOT_DIR / "scripts/backup.sh"), "--if-present"],
        capture_output=True, text=True, env=_backup_env(PROJECT_DIR=tmp_path),
    )
    assert result.returncode == 2
    assert not (tmp_path / "backups").exists()


def test_maintenance_resolves_relative_project_root_and_external_env(tmp_path, monkeypatch):
    from scripts.sqlite_path import maintenance_db_path

    root = tmp_path / "project"
    (root / "storage").mkdir(parents=True)
    database = root / "storage" / "health_weather.db"
    database.touch()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URI", raising=False)
    assert maintenance_db_path(Path("project"), root / ".env") == database
    env_file = tmp_path / "outside.env"
    env_file.write_text("export  DATABASE_URI = sqlite:///live.db\t# 外置配置\n", encoding="utf-8")
    monkeypatch.setenv("ENV_FILE", str(env_file))
    module = _load_reset_admin_module()
    monkeypatch.setattr(module, "ROOT_DIR", root)
    assert module._resolve_db_path(None) == root / "instance/live.db"
    # dotenv 不会用文件中的值替换已存在的空进程变量。
    monkeypatch.setenv("DATABASE_URI", "")
    assert module._resolve_db_path(None) == database


@pytest.mark.parametrize("uri", [
    "sqlite:///file:live.db?mode=memory&uri=true",
    "sqlite:///file::memory:?cache=shared&uri=true",
    "sqlite:///file:live.db?uri=true&mode=memory",
    "sqlite:///${DATA_DIR}/live.db",
])
def test_unsafe_or_nonfile_targets_are_rejected_even_if_optional(tmp_path, uri):
    (tmp_path / ".env").write_text("DATABASE_URI=" + uri, encoding="utf-8")
    result = subprocess.run(
        ["bash", str(ROOT_DIR / "scripts/backup.sh"), "--if-present"],
        capture_output=True, text=True, env=_backup_env(PROJECT_DIR=tmp_path),
    )
    assert result.returncode == 2
    assert uri not in result.stderr


def test_sqlite_file_uri_points_to_the_instance_file(tmp_path):
    assert resolve_sqlite_db_path("sqlite:///file:live.db?uri=true", tmp_path) == tmp_path / "instance/live.db"
    assert resolve_sqlite_db_path("sqlite:///live.db?mode=memory", tmp_path) == tmp_path / "instance/live.db"
