# -*- coding: utf-8 -*-
"""Comprehensive regression tests for security fixes."""
import importlib
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

import pytest


def _reload_config():
    if 'core.config' in sys.modules:
        return importlib.reload(sys.modules['core.config'])
    import core.config as config
    return config


def _set_env(env_updates):
    original = {key: os.environ.get(key) for key in env_updates}
    for key, value in env_updates.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    return original


def _restore_env(original):
    for key, value in original.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def _nested_dict(levels):
    data = {}
    current = data
    for _ in range(max(levels - 1, 0)):
        current['child'] = {}
        current = current['child']
    return data


def test_db_models_no_datetime_utcnow():
    content = Path('core/db_models.py').read_text(encoding='utf-8')
    assert 'datetime.utcnow' not in content
    assert 'datetime.now(timezone.utc)' in content


def test_utcnow_naive_returns_naive():
    from core.time_utils import utcnow_naive

    now = utcnow_naive()
    assert now.tzinfo is None


def test_from_json_filter_size_limit(app):
    filter_fn = app.jinja_env.filters['from_json']
    # 引号占两个字节，其余字符每个占两个 UTF-8 字节。
    text = 'é' * ((10 * 1024 - 2) // 2)
    payload = json.dumps(text, ensure_ascii=False)
    assert len(payload.encode('utf-8')) == 10 * 1024
    assert filter_fn(payload) == text
    assert filter_fn(payload + ' ') == []


def test_from_json_filter_preserves_values_and_input_types(app, caplog):
    filter_fn = app.jinja_env.filters['from_json']
    for raw, expected in (
        (None, []), (0, []), ('null', None), ('false', False),
        ('0', 0), ('""', ''), ('[]', []), ('{}', {}),
        (b'[1]', [1]), (bytearray(b'{"k": 2}'), {'k': 2}),
        (7, 7),
    ):
        result = filter_fn(raw)
        assert result == expected and type(result) is type(expected)
    assert not caplog.records


@pytest.mark.parametrize('raw', [
    '{"SYNTHETIC_FIELD":',
    b'SYNTHETIC_FIELD' + bytes([255]),
    'SYNTHETIC_FIELD' + chr(0xD800),
])
def test_from_json_filter_invalid_input_never_logs_field(app, caplog, raw):
    assert app.jinja_env.filters['from_json'](raw) == []
    assert any(record.name == 'core.hooks' for record in caplog.records)
    assert 'SYNTHETIC_FIELD' not in caplog.text


@pytest.mark.parametrize('error', [ValueError, RecursionError])
def test_from_json_filter_keeps_decoder_details_out_of_logs(app, caplog, error):
    from unittest.mock import patch

    # 模拟解码器携带字段内容的异常，避免依赖解释器的递归上限。
    with patch('json.loads', side_effect=error('SYNTHETIC_DECODER_DETAIL')):
        assert app.jinja_env.filters['from_json']('"SYNTHETIC_FIELD"') == []
    assert any(record.name == 'core.hooks' for record in caplog.records)
    assert 'SYNTHETIC_FIELD' not in caplog.text
    assert 'SYNTHETIC_DECODER_DETAIL' not in caplog.text


def test_from_json_filter_depth_limit(app):
    filter_fn = app.jinja_env.filters['from_json']
    payload = json.dumps(_nested_dict(6))
    assert filter_fn(payload) == []


def test_from_json_filter_valid_depth(app):
    filter_fn = app.jinja_env.filters['from_json']
    payload = json.dumps(_nested_dict(5))
    parsed = filter_fn(payload)
    assert isinstance(parsed, dict)
    assert 'child' in parsed


def test_api_post_requires_csrf(authenticated_client):
    response = authenticated_client.post(
        '/api/forecast/7day',
        json={'forecast_temps': [10, 11, 12, 13, 14, 15, 16]},
    )
    assert response.status_code == 400

    with authenticated_client.session_transaction() as session:
        session['_csrf_token'] = 'csrf-token'
    response = authenticated_client.post(
        '/api/forecast/7day',
        json={'forecast_temps': [10, 11, 12, 13, 14, 15, 16]},
        headers={'X-CSRF-Token': 'csrf-token'},
    )
    assert response.status_code == 200


def test_short_code_length_8(db_session):
    from services.pairing import _generate_short_code

    code = _generate_short_code()
    assert len(code) == 8
    assert code.isdigit()


def test_redeemed_at_only_set_once(db_session):
    from core.db_models import PairLink, User
    from core.extensions import db
    from core.security import hash_pair_token, hash_short_code
    from core.time_utils import utcnow_naive
    from services.public_actions import _resolve_pair

    caregiver = User(username='caregiver')
    caregiver.set_password('password123')
    db_session.add(caregiver)
    db_session.commit()

    short_code = '12345678'
    link = PairLink(
        caregiver_id=caregiver.id,
        short_code=short_code,
        short_code_hash=hash_short_code(short_code),
        token_hash=hash_pair_token('token'),
        community_code='test',
        status='active',
        redeemed_at=utcnow_naive() - timedelta(days=1)
    )
    db_session.add(link)
    db_session.commit()

    original_redeemed_at = link.redeemed_at
    pair, error = _resolve_pair(short_code, 'token')
    assert pair is None
    assert error is not None

    refreshed = db.session.get(PairLink, link.id)
    assert refreshed.redeemed_at == original_redeemed_at


def test_atomic_transaction_rolls_back(db_session):
    from core.db_models import User
    from utils.database import atomic_transaction

    with pytest.raises(RuntimeError):
        with atomic_transaction():
            user = User(username='rollback_user')
            user.set_password('password123')
            db_session.add(user)
            raise RuntimeError('force rollback')

    assert User.query.filter_by(username='rollback_user').first() is None


def test_pairlink_is_expired_property(db_session):
    from core.db_models import PairLink, User
    from core.time_utils import utcnow_naive

    caregiver = User(username='caregiver2')
    caregiver.set_password('password123')
    db_session.add(caregiver)
    db_session.commit()

    link = PairLink(
        caregiver_id=caregiver.id,
        short_code='87654321',
        short_code_hash='hash',
        token_hash='hash',
        community_code='test',
        status='active',
        expires_at=utcnow_naive() - timedelta(days=1)
    )
    db_session.add(link)
    db_session.commit()

    assert link.is_expired is True
    assert link.is_active is False


def test_pair_is_active_property(db_session):
    from core.db_models import Pair, User

    caregiver = User(username='caregiver3')
    caregiver.set_password('password123')
    db_session.add(caregiver)
    db_session.commit()

    pair = Pair(
        caregiver_id=caregiver.id,
        community_code='test',
        elder_code='elder123',
        short_code='11223344',
        short_code_hash='hash',
        status='active'
    )
    db_session.add(pair)
    db_session.commit()

    assert pair.is_active is True
    assert pair.is_expired is False


def test_validate_production_config_missing_secret_key(tmp_path):
    original = _set_env({
        'SECRET_KEY': None,
        'PAIR_TOKEN_PEPPER': 'pepper-1234567890pepper-1234567890',
        'DEBUG': 'false',
        'DATABASE_URI': f"sqlite:///{tmp_path/'prod.db'}",
    })
    try:
        config = _reload_config()
        with pytest.raises(RuntimeError):
            config.validate_production_config()
    finally:
        _restore_env(original)
        _reload_config()


def test_validate_production_config_short_secret_key(tmp_path):
    original = _set_env({
        'SECRET_KEY': 'short-key',
        'PAIR_TOKEN_PEPPER': 'pepper-1234567890pepper-1234567890',
        'DEBUG': 'false',
        'DATABASE_URI': f"sqlite:///{tmp_path/'prod.db'}",
    })
    try:
        config = _reload_config()
        with pytest.raises(RuntimeError):
            config.validate_production_config()
    finally:
        _restore_env(original)
        _reload_config()


def test_validate_production_config_weak_secret_key(tmp_path):
    original = _set_env({
        'SECRET_KEY': 'dev-secret-key-should-fail-1234567890',
        'PAIR_TOKEN_PEPPER': 'pepper-1234567890pepper-1234567890',
        'DEBUG': 'false',
        'DATABASE_URI': f"sqlite:///{tmp_path/'prod.db'}",
    })
    try:
        config = _reload_config()
        with pytest.raises(RuntimeError):
            config.validate_production_config()
    finally:
        _restore_env(original)
        _reload_config()


def test_validate_production_config_missing_pepper(tmp_path):
    original = _set_env({
        'SECRET_KEY': 'strongkey1234567890strongkey123456',
        'PAIR_TOKEN_PEPPER': None,
        'DEBUG': 'false',
        'DATABASE_URI': f"sqlite:///{tmp_path/'prod.db'}",
    })
    try:
        config = _reload_config()
        with pytest.raises(RuntimeError):
            config.validate_production_config()
    finally:
        _restore_env(original)
        _reload_config()


@pytest.fixture
def unbound_app():
    """只检查配置，无需创建数据库引擎或安装对应驱动。"""
    from flask import Flask

    return Flask(__name__)


def test_configure_app_binds_the_database_uri_it_validates(unbound_app, monkeypatch, tmp_path):
    from unittest.mock import Mock

    from core import config

    db_file = tmp_path / 'selected' / 'weather.db'
    selected_uri = f'sqlite:///{db_file}'
    resolver = Mock(side_effect=[selected_uri, 'sqlite:///:memory:'])
    monkeypatch.setattr(config, 'resolve_database_uri', resolver)
    config.configure_app(unbound_app, unbound_app.logger)

    resolver.assert_called_once_with()
    assert unbound_app.config['SQLALCHEMY_DATABASE_URI'] == selected_uri
    assert db_file.parent.is_dir() and not db_file.exists()


def test_configure_app_replaces_engine_options_when_database_changes(unbound_app, monkeypatch):
    from core import config

    unbound_app.config.update(
        SQLALCHEMY_DATABASE_URI='sqlite:///old.db',
        SQLALCHEMY_ENGINE_OPTIONS={'pool_size': 1},
    )
    monkeypatch.setenv('SQLALCHEMY_ENGINE_OPTIONS', '{"pool_size": 2}')
    uri = 'postgresql://db.invalid/synthetic'
    monkeypatch.setenv('DATABASE_URI', uri)
    config.configure_app(unbound_app, unbound_app.logger)
    assert unbound_app.config['SQLALCHEMY_DATABASE_URI'] == uri
    assert unbound_app.config['SQLALCHEMY_ENGINE_OPTIONS'] == {
        'pool_pre_ping': True, 'pool_size': 10, 'max_overflow': 20, 'pool_recycle': 3600,
    }

    sqlite_uri = 'sqlite+pysqlite:///:memory:'
    monkeypatch.setenv('DATABASE_URI', sqlite_uri)
    config.configure_app(unbound_app, unbound_app.logger)
    assert unbound_app.config['SQLALCHEMY_DATABASE_URI'] == sqlite_uri
    assert 'SQLALCHEMY_ENGINE_OPTIONS' not in unbound_app.config


@pytest.mark.parametrize(('secret', 'pepper', 'message'), [
    ('', '', 'SECRET_KEY 未设置'),
    ('k' * 40, '', 'PAIR_TOKEN_PEPPER 未设置'),
    ('k' * 40, 'p' * 40, '禁止使用 memory://'),
])
def test_configure_app_rejects_invalid_environment_before_database_lookup(
    unbound_app, monkeypatch, secret, pepper, message
):
    from core import config

    monkeypatch.setenv('DEBUG', 'false')
    monkeypatch.setenv('SECRET_KEY', secret)
    monkeypatch.setenv('PAIR_TOKEN_PEPPER', pepper)
    monkeypatch.setenv('RATE_LIMIT_STORAGE_URI', 'memory://')
    monkeypatch.setattr(config, 'resolve_database_uri', lambda: pytest.fail('无效配置先触发了数据库查找'))
    with pytest.raises(RuntimeError, match=message):
        config.configure_app(unbound_app, unbound_app.logger)


def test_sqlalchemy_engine_options_sqlite(tmp_path):
    original = _set_env({
        'DATABASE_URI': f"sqlite:///{tmp_path/'engine.db'}",
    })
    try:
        config = _reload_config()
        database_uri = config.resolve_database_uri()
        assert config.resolve_engine_options(database_uri) == {}
    finally:
        _restore_env(original)
        _reload_config()


def test_validate_production_config_rejects_memory_rate_limit(tmp_path):
    original = _set_env({
        'SECRET_KEY': 'strongkey1234567890strongkey123456',
        'PAIR_TOKEN_PEPPER': 'pepper-1234567890pepper-1234567890',
        'DEBUG': 'false',
        'DATABASE_URI': f"sqlite:///{tmp_path/'prod_rate_limit.db'}",
        'RATE_LIMIT_STORAGE_URI': 'memory://',
        'REDIS_URL': '',
    })
    try:
        config = _reload_config()
        with pytest.raises(RuntimeError, match='memory://'):
            config.validate_production_config()
    finally:
        _restore_env(original)
        _reload_config()


def test_validate_production_config_accepts_redis_rate_limit(tmp_path):
    original = _set_env({
        'SECRET_KEY': 'strongkey1234567890strongkey123456',
        'PAIR_TOKEN_PEPPER': 'pepper-1234567890pepper-1234567890',
        'DEBUG': 'false',
        'DATABASE_URI': f"sqlite:///{tmp_path/'prod_rate_limit_ok.db'}",
        'RATE_LIMIT_STORAGE_URI': 'redis://localhost:6379/0',
    })
    try:
        config = _reload_config()
        assert config.validate_production_config() is None
    finally:
        _restore_env(original)
        _reload_config()


def test_configure_app_sets_secure_cookie_defaults_for_production(tmp_path):
    original = _set_env({
        'SECRET_KEY': 'strongkey1234567890strongkey123456',
        'PAIR_TOKEN_PEPPER': 'pepper-1234567890pepper-1234567890',
        'DEBUG': 'false',
        'DATABASE_URI': f"sqlite:///{tmp_path/'prod_cookie.db'}",
        'RATE_LIMIT_STORAGE_URI': 'redis://localhost:6379/0',
        'PUBLIC_BASE_URL': 'https://yilaoweather.org',
    })
    try:
        from flask import Flask
        import logging

        config = _reload_config()
        app = Flask(__name__)
        config.configure_app(app, logging.getLogger(__name__))

        assert app.config['SESSION_COOKIE_SECURE'] is True
        assert app.config['REMEMBER_COOKIE_SECURE'] is True
        assert app.config['SESSION_COOKIE_HTTPONLY'] is True
        assert app.config['REMEMBER_COOKIE_HTTPONLY'] is True
        assert app.config['SESSION_COOKIE_SAMESITE'] == 'Lax'
        assert app.config['REMEMBER_COOKIE_SAMESITE'] == 'Lax'
        assert app.config['PREFERRED_URL_SCHEME'] == 'https'
    finally:
        _restore_env(original)
        _reload_config()


def test_error_handler_classification():
    from utils.error_handlers import classify_exception

    status, message = classify_exception(ValueError('bad'))
    assert status == 400
    assert message


def _unexpected_public_env_keys(text):
    from io import StringIO
    from itertools import groupby
    from urllib.parse import parse_qsl, urlsplit

    from dotenv.parser import parse_stream

    secrets = {
        'SECRET_KEY', 'PAIR_TOKEN_PEPPER', 'QWEATHER_KEY', 'AMAP_JS_API_KEY',
        'AMAP_SECURITY_JS_CODE', 'AMAP_WEB_SERVICE_KEY', 'SILICONFLOW_API_KEY', 'WXPUSHER_APP_TOKEN',
    }
    deployment = {'QWEATHER_API_BASE', 'PUBLIC_BASE_URL', 'DEPLOY_SERVER', 'DEPLOY_LOCAL_DIR'}
    connection_urls = {'DATABASE_URI', 'REDIS_URL', 'WEATHER_CACHE_REDIS_URL'}
    prefixes = ('your-', 'your_', 'change-me', 'example')
    # 按 dotenv 的绑定逐项处理，覆盖 export、引号及被后续同名键覆盖的值。
    samples = [text]
    for commented, lines in groupby(text.splitlines(keepends=True), lambda line: line.lstrip().startswith('#')):
        if commented:
            samples.append(''.join(line.lstrip()[1:] for line in lines))

    unexpected = set()
    for sample in samples:
        for binding in parse_stream(StringIO(sample)):
            key, value = binding.key, binding.value
            if not value:
                continue
            if key in deployment:
                unexpected.add(key)
            elif key in secrets and (len(value.splitlines()) != 1 or not value.lower().startswith(prefixes)):
                unexpected.add(key)
            elif key in connection_urls:
                try:
                    address = urlsplit(value)
                    query_password = any(name.lower() == 'password' and param for name, param in parse_qsl(address.query))
                    if address.password is not None or query_password:
                        unexpected.add(key)
                except ValueError:
                    unexpected.add(key)
    return unexpected


@pytest.mark.source_checkout
def test_public_environment_example_uses_placeholders():
    from dotenv import dotenv_values

    source = Path(__file__).resolve().parents[1] / '.env.example'
    assert {'SECRET_KEY', 'PAIR_TOKEN_PEPPER', 'DATABASE_URI'} <= dotenv_values(source, interpolate=False).keys()
    unexpected = _unexpected_public_env_keys(source.read_text(encoding='utf-8'))
    assert not unexpected, sorted(unexpected)


@pytest.mark.parametrize(('sample', 'key'), [
    ('export QWEATHER_KEY=synthetic-value', 'QWEATHER_KEY'),
    ("SECRET_KEY='your-placeholder\nsynthetic-value'", 'SECRET_KEY'),
    ('QWEATHER_KEY=synthetic-value\nQWEATHER_KEY=', 'QWEATHER_KEY'),
    ('# export DEPLOY_SERVER=example.invalid', 'DEPLOY_SERVER'),
    ("# PAIR_TOKEN_PEPPER='synthetic\n# second line'", 'PAIR_TOKEN_PEPPER'),
    ('DATABASE_URI=postgresql://user:synthetic@localhost/db', 'DATABASE_URI'),
    ('DATABASE_URI=postgresql://localhost/db?password=synthetic', 'DATABASE_URI'),
    ('REDIS_URL=redis://:synthetic@localhost/0', 'REDIS_URL'),
    ('# WEATHER_CACHE_REDIS_URL=rediss://user:synthetic@localhost/1', 'WEATHER_CACHE_REDIS_URL'),
])
def test_public_example_rejects_non_placeholder_bindings(sample, key):
    assert _unexpected_public_env_keys(sample) == {key}


def test_public_example_allows_placeholders_and_local_connections():
    sample = "export SECRET_KEY='change-me'\nDATABASE_URI=sqlite:///instance.db\n# REDIS_URL=redis://localhost/0"
    assert not _unexpected_public_env_keys(sample)
