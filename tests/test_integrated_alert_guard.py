"""推送并发保护。SQLite 使用真实临时目录，PostgreSQL 仅核验会话锁协议。"""

from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_sqlite_file_lock_is_local_to_application_and_auto_releases(app, monkeypatch, tmp_path):
    pytest.importorskip("fcntl")
    from services.push.dispatch_guard import _sqlite_slot

    monkeypatch.setattr(app, "instance_path", str(tmp_path / "instance"))
    with app.app_context():
        with ExitStack() as first, ExitStack() as second:
            assert _sqlite_slot(first, ":memory:")
            assert not (tmp_path / "instance").exists()
            assert _sqlite_slot(first, "local.db")
            assert not _sqlite_slot(second, "local.db")
            assert set((tmp_path / "instance").iterdir()) == {tmp_path / "instance" / "weather-dispatch.lock"}
        with ExitStack() as again:
            assert _sqlite_slot(again, "local.db")


def test_dispatch_respects_an_existing_sqlite_slot_before_reading_recipients(app, db_session, monkeypatch):
    fcntl = pytest.importorskip("fcntl")
    from services.push import dispatch
    from services.push.dispatch_guard import dispatch_slot

    app.config.update(DEMO_MODE=False, QWEATHER_CANONICAL_LOCATION="116.20,29.27")
    monkeypatch.setattr(dispatch, "wxpusher_send", lambda *a, **kw: pytest.fail("互斥期间不得调用发送通道"))
    directory = Path(app.instance_path)
    directory.mkdir(exist_ok=True)
    with (directory / "weather-dispatch.lock").open("a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = dispatch.dispatch_alerts()
        assert result["skipped"] == "dispatcher_busy"
        assert result["pairs"] == result["sent"] == 0
    with dispatch_slot() as blocked:
        assert blocked is None


def test_unsupported_database_and_reentry_block_delivery(monkeypatch):
    from services.push import dispatch_guard as guard

    engine = SimpleNamespace(dialect=SimpleNamespace(name="other"))
    monkeypatch.setattr(guard, "db", SimpleNamespace(engine=engine))
    with guard.dispatch_slot() as result:
        assert result == "dispatcher_lock_unavailable"
    engine.dialect.name = "sqlite"
    engine.url = SimpleNamespace(database=":memory:")
    with guard.dispatch_slot() as first, guard.dispatch_slot() as second:
        assert first is None and second == "dispatcher_busy"


@pytest.mark.parametrize("acquired, released", [(True, True), (True, False), (False, False)])
def test_pg_releases_only_owned_lock_or_evicts_session(monkeypatch, acquired, released):
    from services.push import dispatch_guard as guard

    calls = []

    class Connection:
        def execution_options(self, **options):
            assert options["isolation_level"] == "AUTOCOMMIT"
            return self

        def scalar(self, stmt, values):
            assert values == {"key": guard._SLOT_ID}
            if "try_advisory_lock" in str(stmt):
                calls.append("try")
                return acquired
            assert "advisory_unlock" in str(stmt)
            calls.append("unlock")
            return released

        def invalidate(self):
            calls.append("invalidate")

    engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"), connect=lambda: nullcontext(Connection()))
    monkeypatch.setattr(guard, "db", SimpleNamespace(engine=engine))
    with guard.dispatch_slot() as result:
        assert result == (None if acquired else "dispatcher_busy")
    expected = ["try"] + (["unlock"] if acquired else []) + (["invalidate"] if acquired and not released else [])
    assert calls == expected
