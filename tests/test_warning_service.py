# -*- coding: utf-8 -*-

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask


@pytest.fixture(autouse=True)
def isolate_warning_backends(monkeypatch):
    from services import warning_service

    monkeypatch.setattr(warning_service, "get_qweather_redis_client", lambda: None)
    monkeypatch.setattr(warning_service, "reserve_qweather_request", lambda _endpoint: True)


def test_warning_service_no_key_returns_empty(app):
    from services.warning_service import get_qweather_warnings

    with app.app_context():
        app.config["QWEATHER_KEY"] = ""
        warnings = get_qweather_warnings("116.20,29.27")
        assert warnings == []


def test_warning_service_parses_payload(app, monkeypatch):
    from services.warning_service import get_qweather_warnings

    class FakeResp:
        status_code = 200

        def json(self):
            return {
                "code": "200",
                "warning": [
                    {
                        "title": "高温黄色预警",
                        "typeName": "高温",
                        "level": "黄色",
                        "text": "请注意防暑降温",
                        "startTime": "2026-02-09T08:00+08:00",
                        "endTime": "2026-02-09T20:00+08:00"
                    }
                ],
            }

    monkeypatch.setattr("services.warning_service.requests.get", lambda *args, **kwargs: FakeResp())

    with app.app_context():
        app.config["QWEATHER_KEY"] = "x"
        app.config["QWEATHER_API_BASE"] = "https://example.com/v7"

        warnings = get_qweather_warnings("116.20,29.27")
        assert len(warnings) == 1
        item = warnings[0]
        assert item["title"] == "高温黄色预警"
        assert item["type"] == "高温"
        assert "text" in item
        assert item["severity"] == "Minor"
        assert item["certainty"] == "Likely"
        assert item["urgency"] == "Expected"


def test_warning_service_reuses_duchang_cache_and_hides_key_from_url(app, monkeypatch):
    from services.warning_service import get_qweather_warnings

    calls = []

    class FakeResp:
        status_code = 200

        def json(self):
            return {"code": "200", "warning": []}

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return FakeResp()

    monkeypatch.setattr("services.warning_service.requests.get", fake_get)

    with app.app_context():
        app.config["QWEATHER_KEY"] = "secret-test-key"
        app.config["QWEATHER_API_BASE"] = "https://example.com/v7"
        app.config["QWEATHER_CANONICAL_LOCATION"] = "116.20,29.27"

        assert get_qweather_warnings("101010100") == []
        assert get_qweather_warnings("101020100") == []

    assert len(calls) == 1
    _url, kwargs = calls[0]
    assert kwargs["params"] == {"location": "116.20,29.27"}
    assert kwargs["headers"] == {"X-QW-Api-Key": "secret-test-key"}


def test_warning_service_uses_only_jwt_header(app, monkeypatch):
    from services import warning_service

    calls = []

    class FakeResp:
        status_code = 200

        def json(self):
            return {"code": "200", "warning": []}

    monkeypatch.setattr(
        warning_service,
        "get_qweather_request_headers",
        lambda **_kwargs: {"Authorization": "Bearer unit-test-token"},
    )
    monkeypatch.setattr(
        warning_service.requests,
        "get",
        lambda url, **kwargs: calls.append((url, kwargs)) or FakeResp(),
    )

    with app.app_context():
        app.config.update(
            QWEATHER_AUTH_MODE="jwt",
            QWEATHER_API_BASE="https://unit-test.qweatherapi.com/v7",
            QWEATHER_JWT_KID="KID1234567",
            QWEATHER_JWT_PROJECT_ID="PROJECT1234",
            QWEATHER_JWT_PRIVATE_KEY_PATH="/server-only/private.pem",
            QWEATHER_CANONICAL_LOCATION="116.20,29.27",
        )
        assert warning_service.get_qweather_warnings("任意村庄") == []

    assert len(calls) == 1
    assert calls[0][1]["headers"] == {"Authorization": "Bearer unit-test-token"}


def test_warning_auth_failure_does_not_use_budget_or_network(app, monkeypatch):
    from services import warning_service
    from services.qweather_auth import QWeatherAuthError

    budget_calls = []
    monkeypatch.setattr(
        warning_service,
        "get_qweather_request_headers",
        lambda **_kwargs: (_ for _ in ()).throw(QWeatherAuthError("qweather_jwt_sign_failed")),
    )
    monkeypatch.setattr(
        warning_service,
        "reserve_qweather_request",
        lambda endpoint: budget_calls.append(endpoint) or True,
    )
    monkeypatch.setattr(
        warning_service.requests,
        "get",
        lambda *_args, **_kwargs: pytest.fail("认证失败后不应发送网络请求"),
    )

    with app.app_context():
        app.config.update(
            QWEATHER_AUTH_MODE="jwt",
            QWEATHER_API_BASE="https://unit-test.qweatherapi.com/v7",
            QWEATHER_JWT_KID="KID1234567",
            QWEATHER_JWT_PROJECT_ID="PROJECT1234",
            QWEATHER_JWT_PRIVATE_KEY_PATH="/server-only/private.pem",
        )
        assert warning_service.get_qweather_warnings("116.20,29.27") == []

    assert budget_calls == []


def _warning_app(name):
    app = Flask(name)
    app.config.update(
        QWEATHER_AUTH_MODE='api_key', QWEATHER_KEY='test-key',
        QWEATHER_API_BASE='https://example.com/v7', QWEATHER_CANONICAL_LOCATION='都昌',
    )
    return app


@pytest.fixture
def warning_requests(monkeypatch):
    from services import warning_service

    calls = []

    def fetch(url, **kwargs):
        calls.append(kwargs['params']['location'])
        item = {'title': f'预警{len(calls)}', 'zones': [{'name': '北山'}]}
        return SimpleNamespace(status_code=200, json=lambda: {'code': '200', 'warning': [item]})

    monkeypatch.setattr(warning_service.requests, 'get', fetch)
    return calls


def test_two_apps_cache_county_warnings_independently(warning_requests):
    from services.warning_service import get_qweather_warnings

    first_app = _warning_app('first')
    second_app = _warning_app('second')
    with first_app.app_context():
        assert get_qweather_warnings('第一村')[0]['title'] == '预警1'
    with second_app.app_context():
        assert get_qweather_warnings('另一村')[0]['title'] == '预警2'
        assert get_qweather_warnings('第三村')[0]['title'] == '预警2'
    with first_app.app_context():
        assert get_qweather_warnings('另一村')[0]['title'] == '预警1'
    assert warning_requests == ['都昌', '都昌']


def test_fetch_and_cache_hits_return_independent_nested_warnings(warning_requests):
    from services.warning_service import get_qweather_warnings

    with _warning_app('copies').app_context():
        first = get_qweather_warnings('村庄')
        first[0]['raw']['zones'][0]['name'] = '调用方修改'
        first.append({'title': '本地添加'})
        hit = get_qweather_warnings('村庄')
        assert len(hit) == 1
        assert hit[0]['raw']['zones'] == [{'name': '北山'}]
        hit[0]['title'] = '另一次修改'
        hit[0]['raw']['zones'].clear()
        fresh_hit = get_qweather_warnings('村庄')
        assert fresh_hit[0]['title'] == '预警1'
        assert fresh_hit[0]['raw']['zones'] == [{'name': '北山'}]
    assert warning_requests == ['都昌']


def test_without_app_context_cannot_read_or_overwrite_an_apps_cache(warning_requests):
    from services import warning_service

    app = _warning_app('standalone')
    with app.app_context():
        expected = warning_service.get_qweather_warnings('村庄')
    assert warning_service.get_qweather_warnings('村庄') == []
    assert warning_service._get_cached_warnings('都昌') is warning_service._CACHE_MISS
    warning_service._set_cached_warnings('都昌', [])
    with app.app_context():
        assert warning_service.get_qweather_warnings('村庄') == expected
    assert warning_requests == ['都昌']


def test_local_cache_uses_monotonic_expiry_and_evicts_at_128_entries(monkeypatch):
    from services import warning_service

    now = 0
    monkeypatch.setattr(warning_service, 'time', SimpleNamespace(monotonic=lambda: now))
    app = _warning_app('limits')
    app.config['QWEATHER_WARNING_CACHE_TTL_MINUTES'] = 1
    with app.app_context():
        warning_service._set_cached_warnings('县', [])
        now = 599
        assert warning_service._get_cached_warnings('县') == []
        now = 600
        assert warning_service._get_cached_warnings('县') is warning_service._CACHE_MISS
        for index in range(129):
            now += 1
            warning_service._set_cached_warnings(str(index), [])
        assert warning_service._get_cached_warnings('0') is warning_service._CACHE_MISS
        assert warning_service._get_cached_warnings('1') == []
        assert warning_service._get_cached_warnings('128') == []


@pytest.mark.parametrize('invalid', [[None], [{'title': '部分预警'}, 7], {'warning': []}])
def test_invalid_redis_warning_list_falls_back_to_provider_then_local(monkeypatch, warning_requests, invalid):
    from services import warning_service

    client = Mock()
    client.get.return_value = json.dumps(invalid)
    monkeypatch.setattr(warning_service, 'get_qweather_redis_client', lambda: client)
    reserve = Mock(return_value=True)
    monkeypatch.setattr(warning_service, 'reserve_qweather_request', reserve)
    with _warning_app('redis-invalid').app_context():
        result = warning_service.get_qweather_warnings('村庄')
        assert result[0]['title'] == '预警1'
        assert warning_service.get_qweather_warnings('村庄') == result
    assert warning_requests == ['都昌']
    reserve.assert_called_once_with('warning_now')
    client.setex.assert_called_once_with('weather:qweather_warnings:都昌', 1800, json.dumps(result, ensure_ascii=False))


@pytest.mark.parametrize('expected', [[], [{'title': '缓存预警'}]])
def test_valid_redis_warning_list_hits_without_using_budget(monkeypatch, warning_requests, expected):
    from services import warning_service

    client = Mock()
    client.get.return_value = json.dumps(expected)
    monkeypatch.setattr(warning_service, 'get_qweather_redis_client', lambda: client)
    reserve = Mock(return_value=False)
    monkeypatch.setattr(warning_service, 'reserve_qweather_request', reserve)
    with _warning_app('redis-hit').app_context():
        assert warning_service.get_qweather_warnings('村庄') == expected
    assert warning_requests == []
    reserve.assert_not_called()
    client.get.assert_called_once_with('weather:qweather_warnings:都昌')
    client.setex.assert_not_called()


@pytest.mark.parametrize('fields', [
    {'warning': [None, 42]},
    {'warning': {}}, {'warning': False}, {'warning': 0}, {'warning': ''},
    {'warnings': {}}, {'warnings': False}, {'warnings': 0}, {'warnings': ''},
    {'warning': [], 'warnings': False}, {'warning': {}, 'warnings': None},
])
def test_malformed_provider_fields_do_not_cache_a_false_no_warning(monkeypatch, fields):
    from services import warning_service

    client = Mock()
    client.get.return_value = None
    monkeypatch.setattr(warning_service, 'get_qweather_redis_client', lambda: client)
    fetch = Mock(side_effect=[
        SimpleNamespace(status_code=200, json=lambda: {'code': '200', **fields}),
        SimpleNamespace(status_code=200, json=lambda: {'code': '200', 'warning': [{'title': '新预警'}]}),
    ])
    monkeypatch.setattr(warning_service.requests, 'get', fetch)
    with _warning_app('malformed-response').app_context():
        assert warning_service.get_qweather_warnings('村庄') == []
        client.setex.assert_not_called()
        assert warning_service.get_qweather_warnings('村庄')[0]['title'] == '新预警'
    assert fetch.call_count == 2
    assert client.setex.call_count == 1


@pytest.mark.parametrize(('fields', 'titles'), [
    ({}, []),
    ({'warning': None}, []),
    ({'warnings': None}, []),
    ({'warning': [], 'warnings': None}, []),
    ({'warnings': []}, []),
    ({'warning': [], 'warnings': [{'title': '兼容字段预警'}]}, ['兼容字段预警']),
    ({'warning': False, 'warnings': [{'title': '兼容字段预警'}]}, ['兼容字段预警']),
    ({'warning': [{'title': '首选'}], 'warnings': [{'title': '次选'}]}, ['首选']),
])
def test_provider_warning_alias_retains_cache_behavior(monkeypatch, fields, titles):
    from services import warning_service

    fetch = Mock(return_value=SimpleNamespace(status_code=200, json=lambda: {'code': '200', **fields}))
    monkeypatch.setattr(warning_service.requests, 'get', fetch)
    with _warning_app('alias-response').app_context():
        result = warning_service.get_qweather_warnings('第一村')
        assert [item['title'] for item in result] == titles
        assert warning_service.get_qweather_warnings('第二村') == result
    assert fetch.call_count == 1
