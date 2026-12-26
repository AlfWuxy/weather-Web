"""验证 WSGI、直接执行和开发服务器函数的应用实例归属。"""
from pathlib import Path
import runpy
from unittest.mock import Mock

import pytest


ENTRYPOINT = Path(__file__).resolve().parents[1] / 'app.py'


@pytest.fixture
def startup(monkeypatch):
    monkeypatch.setattr('dotenv.load_dotenv', lambda: False)
    from core import app as application

    server = Mock(config={'DEBUG': True})
    factory = Mock(return_value=server)
    prepare = Mock()
    monkeypatch.setattr(application, 'create_app', factory)
    monkeypatch.setattr(application, 'ensure_db_ready', prepare)
    monkeypatch.setenv('FLASK_HOST', '127.0.0.1')
    monkeypatch.setenv('FLASK_PORT', '5012')
    return application, server, factory, prepare


def test_wsgi_import_exposes_app_without_starting_server(startup):
    from core import db_models

    application, server, factory, prepare = startup
    exports = runpy.run_path(str(ENTRYPOINT), run_name='app')

    factory.assert_called_once_with()
    assert exports['app'] is server
    assert exports['db'] is application.db
    assert exports['init_db'] is application.init_db
    assert exports['main'] is application.main
    model_names = set(exports['__all__']) - {'app', 'db', 'init_db', 'main'}
    for name in model_names:
        assert exports[name] is getattr(db_models, name)
    prepare.assert_not_called()
    server.run.assert_not_called()


@pytest.mark.parametrize('entry', ['app.py', 'core.app.main'])
def test_development_server_uses_one_application(startup, entry):
    application, server, factory, prepare = startup
    if entry == 'app.py':
        runpy.run_path(str(ENTRYPOINT), run_name='__main__')
    else:
        application.main()

    factory.assert_called_once_with()
    prepare.assert_called_once_with(server)
    server.run.assert_called_once_with(debug=True, host='127.0.0.1', port=5012)
