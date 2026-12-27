"""用临时数据库、合成账号和故障验证公开入口的日志与页面回退。"""
from unittest.mock import Mock

import pytest

from blueprints import public
from services import public_service


ACCOUNT = 'synthetic_public_account'
PASSWORD = 'synthetic-public-password'
DETAIL = 'synthetic-private-diagnostic'


@pytest.fixture
def account_form(client):
    csrf = 'synthetic-public-csrf'
    with client.session_transaction() as session:
        session['_csrf_token'] = csrf
    return {'username': ACCOUNT, 'password': PASSWORD, 'csrf_token': csrf}


def _assert_logs(caplog, module, expected):
    records = [record for record in caplog.records if record.name == module.__name__]
    assert [(record.levelname, record.getMessage()) for record in records] == expected
    assert not any(record.exc_info or record.exc_text or record.stack_info for record in records)
    for marker in (ACCOUNT, PASSWORD, DETAIL):
        assert marker not in caplog.text
        assert all(marker not in repr(record.__dict__) for record in records)


def test_account_events_and_counter_write_failures(client, db_session, account_form, monkeypatch, caplog):
    redis = Mock()
    redis.get.return_value = 0
    redis.pipeline.return_value.execute.side_effect = OSError(DETAIL)
    redis.delete.side_effect = TimeoutError(DETAIL)
    monkeypatch.setattr(public_service.redis_cache, 'get_client', lambda: redis)
    for operation in ('_record_login_failure_db', '_clear_login_failures_db'):
        monkeypatch.setattr(public_service, operation, Mock(side_effect=ValueError(DETAIL)))

    caplog.set_level('INFO', logger=public_service.__name__)
    assert client.post('/register', data=account_form).location == '/login'
    failed = client.post('/login', data={**account_form, 'password': 'incorrect'})
    assert '用户名或密码错误' in failed.get_data(as_text=True)
    assert client.post('/login', data=account_form).location == '/dashboard'
    assert public_service.User.query.filter_by(username=ACCOUNT).one().last_login is not None

    _assert_logs(caplog, public_service, [
        ('INFO', '新用户注册'),
        ('WARNING', 'Redis 递增失败计数失败，回退数据库兜底: OSError'),
        ('WARNING', '数据库递增失败计数失败: ValueError'),
        ('WARNING', '登录失败'),
        ('WARNING', 'Redis 清除失败计数失败，回退数据库兜底: TimeoutError'),
        ('WARNING', '数据库清除失败计数失败: ValueError'),
        ('INFO', '用户登录成功'),
    ])


@pytest.mark.parametrize('backend', ['redis', 'db'])
def test_locked_account_keeps_wait_time_in_page_only(
    app, client, db_session, account_form, monkeypatch, caplog, backend,
):
    redis = Mock()
    redis.get.return_value = app.config['LOGIN_MAX_FAILURES']
    redis.ttl.return_value = 125
    monkeypatch.setattr(public_service.redis_cache, 'get_client', lambda: redis if backend == 'redis' else None)
    monkeypatch.setattr(public_service, '_get_login_lock_state_from_db', lambda *args: (True, 125))

    response = client.post('/login', data=account_form)
    assert '登录失败次数过多，请 3 分钟后再试' in response.get_data(as_text=True)
    _assert_logs(caplog, public_service, [('WARNING', f'账户被锁定({backend})')])


@pytest.mark.parametrize(('stage', 'action'), [
    ('connect', 'Redis 客户端初始化失败，登录锁定将回退数据库兜底'),
    ('read', 'Redis 锁定检查失败，回退数据库兜底'),
], ids=['connect', 'read'])
def test_counter_read_failures_log_only_types(client, db_session, account_form, monkeypatch, caplog, stage, action):
    connect = Mock()
    failed_call = connect if stage == 'connect' else connect.return_value.get
    failed_call.side_effect = TimeoutError(DETAIL)
    monkeypatch.setattr(public_service.redis_cache, 'get_client', connect)
    monkeypatch.setattr(public_service, '_get_login_lock_state_from_db', Mock(side_effect=OSError(DETAIL)))

    response = client.post('/login', data=account_form)
    assert '用户名或密码错误' in response.get_data(as_text=True)
    _assert_logs(caplog, public_service, [
        ('WARNING', f'{action}: TimeoutError'),
        ('WARNING', '数据库锁定检查失败: OSError'),
        ('WARNING', '登录失败'),
    ])


def test_cooling_weather_failure_hides_temperature(client, db_session, monkeypatch, caplog):
    weather = Mock(side_effect=RuntimeError(DETAIL))
    monkeypatch.setattr(public_service, 'get_weather_with_cache', weather)
    monkeypatch.setattr(public, '_public_cooling_candidates', lambda: [])

    response = client.get('/cooling', query_string={'location': '987654321'})
    weather.assert_called_once_with('987654321')
    assert response.status_code == 200
    assert 'data-fx="thermometer"' not in response.get_data(as_text=True)
    _assert_logs(caplog, public_service, [('WARNING', '避暑资源页天气读取失败，已隐藏室外温度计: RuntimeError')])


def test_wxoa_event_failure_still_renders_landing_page(client, db_session, monkeypatch, caplog):
    event = Mock(side_effect=ValueError(DETAIL))
    monkeypatch.setattr(public, 'log_usage_event', event)
    caplog.set_level('DEBUG', logger=public.__name__)

    response = client.get('/wxoa', query_string={'from': ACCOUNT, 'article': DETAIL})
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '为什么要家人参与' in body
    assert ACCOUNT not in body and DETAIL not in body
    event.assert_called_once_with('wxoa_land', user_id=None, source='web', meta={'from': ACCOUNT, 'article': DETAIL})
    _assert_logs(caplog, public, [('DEBUG', 'wxoa_land 埋点写入失败: ValueError')])
