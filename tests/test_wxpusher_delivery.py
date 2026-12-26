"""使用合成 HTTP 响应验证 WxPusher 客户端。"""
import json
import logging
from unittest.mock import Mock

import pytest
import requests

from services.push import wxpusher


PRIVATE = '合成地址-WX_TEST_PRIVATE_TOKEN'


def response(status, body):
    result = requests.Response()
    result.status_code = status
    result._content = body.encode('utf-8')
    result.encoding = 'utf-8'
    return result


@pytest.fixture
def configured(app):
    app.config.update(WXPUSHER_APP_TOKEN='synthetic-token', WXPUSHER_API_BASE='https://push.example.invalid/api/')
    with app.app_context():
        yield


@pytest.mark.parametrize('status,body,reason', [
    (200, json.dumps([PRIVATE]), 'invalid_response'),
    (200, 'null', 'invalid_response'),
    (200, '非 JSON ' + PRIVATE, 'invalid_response'),
    (200, '', 'invalid_response'),
    (200, json.dumps({'msg': PRIVATE}), 'invalid_response'),
    (503, json.dumps({'code': 1000, 'msg': PRIVATE}), 'http_error'),
    (403, '上游错误 ' + PRIVATE, 'http_error'),
    (200, json.dumps({'code': 4001, 'msg': PRIVATE}), 'provider_rejected'),
])
def test_failures_return_only_a_bounded_reason(configured, monkeypatch, caplog, status, body, reason):
    post = Mock(return_value=response(status, body))
    monkeypatch.setattr(wxpusher.requests, 'post', post)
    with caplog.at_level(logging.DEBUG):
        result = wxpusher.send('UID_TEST', '合成标题', '合成正文')
    assert result == {'ok': False, 'error': reason}
    assert PRIVATE not in caplog.text
    post.assert_called_once()


def test_transport_exception_does_not_leak_its_message(configured, monkeypatch, caplog):
    post = Mock(side_effect=requests.Timeout(PRIVATE))
    monkeypatch.setattr(wxpusher.requests, 'post', post)
    with caplog.at_level(logging.DEBUG):
        result = wxpusher.send('UID_TEST', '合成标题', '合成正文')
    assert PRIVATE not in caplog.text
    assert result == {'ok': False, 'error': 'transport_error'}
    post.assert_called_once()


def test_response_read_error_cannot_interrupt_dispatch(configured, monkeypatch, caplog):
    reply = Mock(status_code=200)
    reply.json.side_effect = requests.exceptions.ChunkedEncodingError(PRIVATE)
    monkeypatch.setattr(wxpusher.requests, 'post', Mock(return_value=reply))
    with caplog.at_level(logging.DEBUG):
        assert wxpusher.send('UID_TEST', '', '') == {'ok': False, 'error': 'invalid_response'}
    assert PRIVATE not in caplog.text


@pytest.mark.parametrize('code,details,expected_id', [
    (1000, [{'messageId': 812, 'msgId': 7, 'uid': PRIVATE}], '812'),
    ('1000', [{'msgId': 'id-7', 'code': 4001}], 'id-7'),
    (1000, [], None),
    (1000, ['未知明细'], None),
])
def test_success_keeps_payload_message_id_and_raw(configured, monkeypatch, caplog, code, details, expected_id):
    raw = {'code': code, 'data': details, 'msg': PRIVATE}
    post = Mock(return_value=response(200, json.dumps(raw)))
    monkeypatch.setattr(wxpusher.requests, 'post', post)
    with caplog.at_level(logging.DEBUG):
        result = wxpusher.send(' UID_TEST ', '题' * 90, '合成正文', url='https://site.example.invalid/t/test')
    assert result == {'ok': True, 'msg_id': expected_id, 'raw': raw}
    assert PRIVATE not in caplog.text
    post.assert_called_once_with('https://push.example.invalid/api/send/message', timeout=10, json={
        'appToken': 'synthetic-token', 'content': '合成正文', 'summary': '题' * 80,
        'contentType': 1, 'uids': ['UID_TEST'], 'url': 'https://site.example.invalid/t/test',
    })


@pytest.mark.parametrize('uid,token,reason', [
    ('  ', 'synthetic-token', 'missing uid'),
    ('UID_TEST', '', 'missing WXPUSHER_APP_TOKEN'),
])
def test_missing_input_keeps_fixed_reason_without_request(app, monkeypatch, uid, token, reason):
    app.config['WXPUSHER_APP_TOKEN'] = token
    post = Mock()
    monkeypatch.setattr(wxpusher.requests, 'post', post)
    with app.app_context():
        assert wxpusher.send(uid, '', '') == {'ok': False, 'error': reason}
    post.assert_not_called()
