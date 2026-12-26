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
def cache_client(monkeypatch):
    from services.community_risk_cache import redis_cache

    client = Mock()
    client.get.return_value = None
    monkeypatch.setattr(redis_cache, 'get_client', lambda: client)
    return client


def test_cache_lock_failure_retains_local_hit_without_logging_connection(
        app, cache_client, caplog):
    from services.community_risk_cache import get_or_build_community_risk_result

    cache_client.set.side_effect = OSError(f'redis://cache.invalid/?route={PRIVATE}')
    build = Mock(return_value={'rankings': []})
    with app.app_context():
        assert get_or_build_community_risk_result({}, build) == ({'rankings': []}, False)
        assert get_or_build_community_risk_result({}, build) == ({'rankings': []}, True)
    build.assert_called_once_with()
    cache_client.eval.assert_not_called()
    _check_log(caplog, '社区风险缓存加锁失败', logging.WARNING, 'OSError')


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
