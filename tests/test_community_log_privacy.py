"""用合成上游、数据库与缓存异常验证社区风险读取的回退和日志。"""
import logging
from unittest.mock import Mock

import pytest
from sqlalchemy.exc import OperationalError


PRIVATE = 'synthetic-private-community-filter-803f9'
SQL = 'SELECT private_fixture_column FROM synthetic_community'


def _check_log(caplog, action, level, error_name):
    record, = (row for row in caplog.records if row.getMessage().startswith(action))
    assert record.levelno == level
    assert PRIVATE not in caplog.text and SQL not in caplog.text
    assert not record.exc_info and not record.exc_text
    assert error_name in record.getMessage()


@pytest.mark.parametrize('prefix', ['/api', '/api/v1'])
def test_risk_map_weather_failure_keeps_503_and_private_request_out_of_logs(
        prefix, admin_client, monkeypatch, caplog):
    from blueprints.api import community

    weather = Mock(side_effect=OSError(f'https://forecast.invalid/now?key={PRIVATE}'))
    monkeypatch.setattr(community, 'get_weather_with_cache', weather)
    response = admin_client.post(
        prefix + '/community/risk-map-v2', json={'city': '10203040', 'disease': PRIVATE},
        headers={'X-CSRF-Token': 'test-csrf-token'},
    )
    assert response.status_code == 503 and response.json['error'] == 'weather_unavailable'
    assert response.json['is_mock'] is False
    weather.assert_called_once_with('10203040')
    _check_log(caplog, 'Community risk map weather unavailable', logging.WARNING, 'OSError')


@pytest.mark.parametrize(('read', 'path', 'result', 'action'), [
    ('all', '/api/v1/community/list', {'success': True, 'communities': []}, 'Community 表查询或档案加载失败'),
    ('first', '/api/community/vulnerability/sample', {'success': False, 'error': '社区未找到'},
     'Community 表单个档案读取失败'),
])
def test_profile_read_failure_keeps_empty_response_and_sql_out_of_logs(
        read, path, result, action, client, db_session, monkeypatch, caplog):
    from core.db_models import Community

    failure = OperationalError(SQL, (PRIVATE,), OSError(PRIVATE))
    failing_read = Mock(side_effect=failure)
    monkeypatch.setattr(type(Community.query), read, failing_read)
    response = client.get(path)
    assert response.status_code == 200 and response.json == result
    failing_read.assert_called_once()
    _check_log(caplog, action, logging.ERROR, 'OperationalError')


@pytest.fixture
def cache_client(app):
    client = Mock()
    client.get.return_value = None
    app.extensions['redis_client'] = client
    return client


@pytest.mark.parametrize('build_fails', [False, True], ids=['temporary-result', 'calculation-error'])
def test_lock_timeout_does_not_hide_another_workers_result(
        app, isolated_redis_client, monkeypatch, caplog, build_fails):
    from redis.exceptions import TimeoutError
    from services.community_risk_cache import _build_cache_key, get_or_build_community_risk_result

    client = app.extensions['redis_client'] = isolated_redis_client
    key = _build_cache_key({})

    def timeout_after_other_worker_publishes(lock, token, *, nx, ex):
        assert lock == key + ':lock' and nx and ex > 0
        client.setex(lock, 120, 'other-owner')
        client.setex(key, 120, '{"source":"winner"}')
        raise TimeoutError(f'redis://cache.invalid/?route={PRIVATE}')

    acquire = Mock(side_effect=timeout_after_other_worker_publishes)
    monkeypatch.setattr(client, 'set', acquire)
    monkeypatch.setattr(client, 'eval', Mock(wraps=client.eval))
    build = Mock(return_value={'source': 'temporary'})
    with app.app_context():
        if build_fails:
            build.side_effect = RuntimeError('synthetic-calculation-failure')
            with pytest.raises(RuntimeError) as raised:
                get_or_build_community_risk_result({}, build)
            assert raised.value is build.side_effect and raised.value.__context__ is None
        else:
            assert get_or_build_community_risk_result({}, build) == ({'source': 'temporary'}, False)
        assert get_or_build_community_risk_result({}, build) == ({'source': 'winner'}, True)
    build.assert_called_once_with()
    acquire.assert_called_once()
    client.eval.assert_not_called()
    assert client.get(key) == '{"source":"winner"}' and client.get(key + ':lock') == 'other-owner'
    _check_log(caplog, '社区风险缓存加锁失败', logging.WARNING, 'TimeoutError')


def test_unconfirmed_cache_publish_returns_result_and_allows_retry(
        app, cache_client, caplog):
    from services.community_risk_cache import get_or_build_community_risk_result

    cache_client.set.return_value = True
    cache_client.eval.side_effect = [TimeoutError(PRIVATE), OSError(PRIVATE), 1]
    build = Mock(side_effect=[{'revision': 1}, {'revision': 2}])
    caplog.set_level(logging.DEBUG, logger='services.community_risk_cache')
    with app.app_context():
        assert get_or_build_community_risk_result({}, build) == ({'revision': 1}, False)
        assert get_or_build_community_risk_result({}, build) == ({'revision': 2}, False)
        assert get_or_build_community_risk_result({}, build) == ({'revision': 2}, True)
    assert [call.args[1] for call in cache_client.eval.call_args_list] == [2, 1, 2]
    _check_log(caplog, '社区风险共享缓存写入未确认', logging.WARNING, 'TimeoutError')
    _check_log(caplog, '社区风险缓存解锁失败', logging.DEBUG, 'OSError')
