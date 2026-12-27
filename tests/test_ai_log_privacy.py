"""用合成响应核对问答日志、重试和知识库回退。"""
import json
import logging
from itertools import count
from types import SimpleNamespace
from unittest.mock import Mock, call, mock_open

import pytest
from requests.exceptions import ConnectionError, ReadTimeout

from services import ai_question_service as ai


PRIVATE = 'synthetic-private-ai-6d2e'
QUESTION = f'{PRIVATE}-question'


def _warnings(caplog, expected):
    records = [row for row in caplog.records if row.name == ai.__name__]
    assert [(row.levelno, row.getMessage()) for row in records] == [
        (logging.WARNING, message) for message in expected
    ]
    assert all(not (row.exc_info or row.exc_text or row.stack_info) for row in records)
    assert PRIVATE not in caplog.text


@pytest.fixture
def provider(monkeypatch):
    service = ai.AIQuestionService(f'{PRIVATE}-key', f'https://ai.invalid/{PRIVATE}', ['model'], retries=2)
    calls = Mock()
    monkeypatch.setattr(ai.AIQuestionService, '_knowledge_cache', [])
    monkeypatch.setattr(ai, 'reserve', calls.reserve)
    monkeypatch.setattr(ai.requests, 'post', calls.post)
    monkeypatch.setattr(ai, '_record_external_api_timing', calls.timing)
    monkeypatch.setattr(ai, 'time', SimpleNamespace(perf_counter=count(0, 0.25).__next__, sleep=calls.sleep))
    return service, calls


def _response(status):
    return Mock(status_code=status, headers={'X-Request-Id': f'{PRIVATE}-upstream-id'})


@pytest.mark.parametrize(('status', 'action', 'error', 'attempts'), [
    (401, 'AI鉴权失败', 'AI鉴权失败，请检查API密钥', 1),
    (403, 'AI鉴权失败', 'AI鉴权失败，请检查API密钥', 1),
    (400, 'AI请求失败', 'AI服务暂不可用', 1),
    *((code, 'AI服务暂不可用', 'AI服务暂不可用', 3) for code in (429, 500, 502, 503, 504)),
])
def test_http_failure_keeps_status_and_retry_policy(provider, caplog, status, action, error, attempts):
    service, calls = provider
    calls.post.return_value = _response(status)
    with pytest.raises(RuntimeError) as raised:
        service.ask(QUESTION, 'model', user_id=7)
    assert str(raised.value) == error
    assert calls.reserve.call_count == calls.post.call_count == attempts
    assert calls.timing.call_args_list == [call('ai_chat', 250.0, status)] * attempts
    assert calls.sleep.call_args_list == [call(1.5 * i) for i in range(1, attempts)]
    _warnings(caplog, [f'{action}: status={status} duration_ms=250.0'] * attempts)


@pytest.mark.parametrize(('error_type', 'action', 'message'), [
    (ReadTimeout, 'AI请求超时', 'AI请求超时'),
    (ConnectionError, 'AI请求异常', 'AI请求失败'),
    (ValueError, 'AI响应解析失败', 'AI响应解析失败'),
])
def test_request_and_decoding_failures_keep_fixed_messages(provider, caplog, error_type, action, message):
    service, calls = provider
    failure = error_type(f'https://ai.invalid/{PRIVATE}-upstream-body')
    failure.__cause__ = OSError(f'{PRIVATE}-cause')
    decoding = error_type is ValueError
    if decoding:
        calls.post.return_value = _response(200)
        calls.post.return_value.json.side_effect = failure
    else:
        calls.post.side_effect = failure
    with pytest.raises(RuntimeError) as raised:
        service.ask(QUESTION, 'model', user_id=7)
    assert str(raised.value) == message
    attempts = 1 if decoding else 3
    assert calls.post.call_count == calls.reserve.call_count == attempts
    assert calls.sleep.call_args_list == ([] if decoding else [call(1.5), call(3.0)])
    assert calls.timing.call_args_list == ([call('ai_chat', 250.0, 200)] if decoding else [])
    suffix = ' status=200 duration_ms=250.0' if decoding else ''
    _warnings(caplog, [f'{action}: {error_type.__name__}{suffix}'] * attempts)


def test_retry_recovery_preserves_answer_and_budget_order(provider, caplog):
    service, calls = provider
    good = _response(200)
    good.json.return_value = {'choices': [{'message': {'content': ' 合成答复 '}}]}
    calls.post.side_effect = [_response(503), ReadTimeout(PRIVATE), good]
    assert service.ask(QUESTION, 'model', user_id=7) == '合成答复'
    assert [entry[0] for entry in calls.mock_calls] == [
        'reserve', 'post', 'timing', 'sleep', 'reserve', 'post', 'sleep', 'reserve', 'post', 'timing',
    ]
    payload = calls.post.call_args.kwargs['json']
    units = len(json.dumps(payload['messages'], ensure_ascii=False).encode()) + 4096 + service.max_tokens
    assert calls.reserve.call_args_list == [call('AI', units=units, user_id=7)] * 3
    assert calls.sleep.call_args_list == [call(1.5), call(3.0)]
    _warnings(caplog, ['AI服务暂不可用: status=503 duration_ms=250.0', 'AI请求超时: ReadTimeout'])


@pytest.mark.parametrize(('error_type', 'action'), [
    (FileNotFoundError, '知识库文件不存在'),
    (json.JSONDecodeError, '知识库JSON解析失败'),
    (PermissionError, '知识库读取失败'),
])
def test_knowledge_failure_logs_once_and_caches_empty(monkeypatch, caplog, error_type, action):
    service = ai.AIQuestionService('', '', [])
    monkeypatch.setattr(ai.AIQuestionService, '_knowledge_cache', None)
    monkeypatch.setattr(ai.os.path, 'exists', lambda path: True)
    opener = mock_open(read_data=f'{{"{PRIVATE}":}}')
    if error_type is not json.JSONDecodeError:
        opener.side_effect = error_type(2, PRIVATE, f'/synthetic/{PRIVATE}-path')
    monkeypatch.setattr(ai, 'open', opener, raising=False)
    assert service._build_knowledge_context(QUESTION) == service._build_knowledge_context(QUESTION) == ''
    opener.assert_called_once()
    _warnings(caplog, [f'{action}: {error_type.__name__}'])
