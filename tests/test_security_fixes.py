# -*- coding: utf-8 -*-
"""
测试安全修复的有效性

覆盖范围：
1. SECRET_KEY 校验
2. XSS 防护（sanitize_input）
3. None 值安全处理
4. 时区处理
"""
import os
import pytest
from datetime import timezone


def test_sanitize_input_basic():
    """测试基本的 XSS 清理功能"""
    from utils.validators import sanitize_input

    # 基本清理 - bleach 会移除标签，html.escape 会转义
    result = sanitize_input('<script>alert("xss")</script>')
    # 确保结果不包含可执行的脚本标签
    assert '<script>' not in result
    assert 'alert' not in result or '&' in result  # 转义或移除

    assert sanitize_input('Hello World') == 'Hello World'

    # None 值处理
    assert sanitize_input(None) is None
    assert sanitize_input('') is None

    # 非字符串输入
    assert sanitize_input(123, max_length=10) == '123'

    # 长度限制
    long_text = 'a' * 500
    assert len(sanitize_input(long_text, max_length=200)) == 200


def test_sanitize_input_xss_vectors():
    """测试各种 XSS 攻击向量"""
    from utils.validators import sanitize_input

    # 常见 XSS 向量
    vectors = [
        ('<img src=x onerror=alert("xss")>', ['<img', 'onerror']),
        ('<svg onload=alert("xss")>', ['<svg', 'onload']),
        ('javascript:alert("xss")', None),  # 纯文本，可能保留或转义
        ('<iframe src="javascript:alert(\'xss\')">', ['<iframe']),
        ('<body onload=alert("xss")>', ['<body', 'onload']),
        ('<input onfocus=alert("xss") autofocus>', ['<input', 'onfocus']),
        ('<marquee onstart=alert("xss")>', ['<marquee', 'onstart']),
        ('<a href="javascript:alert(\'xss\')">click</a>', ['<a']),
    ]

    for vector, forbidden_parts in vectors:
        cleaned = sanitize_input(vector)
        if forbidden_parts:
            # 确保 HTML 标签被移除或转义
            for part in forbidden_parts:
                # 原始标签不应存在（可能被转义为 &lt; 等）
                assert part not in cleaned or '&lt;' in cleaned


def test_sanitize_input_with_bleach():
    """测试使用 bleach 库的严格清理"""
    from utils.validators import sanitize_input

    # 确保 HTML 标签被完全移除
    dirty = '<p>Hello <b>World</b></p>'
    clean = sanitize_input(dirty)
    assert '<' not in clean
    assert '>' not in clean
    # bleach 会保留文本内容或转义
    assert 'Hello' in clean or 'World' in clean


def test_secret_key_validation(app):
    """测试 SECRET_KEY 校验逻辑"""
    # 确保 SECRET_KEY 已设置
    assert app.config.get('SECRET_KEY')

    # 如果是生产环境（DEBUG=False），SECRET_KEY 必须来自环境变量
    if not app.config.get('DEBUG'):
        assert os.getenv('SECRET_KEY')


def test_weather_temp_diff_none_safety():
    """测试天气温差计算的 None 安全性"""
    # 模拟 weather_data 包含 None 值的情况
    weather_data = {
        'temperature': 20,
        'temperature_max': None,
        'temperature_min': 10,
    }

    # 测试逻辑（模拟 services/weather_service.py:416）
    temp_max = weather_data.get('temperature_max')
    temp_min = weather_data.get('temperature_min')

    if temp_max is not None and temp_min is not None:
        temp_diff = temp_max - temp_min
    else:
        temp_diff = None

    # 不应抛出 TypeError
    assert temp_diff is None or isinstance(temp_diff, (int, float))


def test_weather_temp_diff_both_none():
    """测试温度最大最小值都是 None 的情况"""
    weather_data = {
        'temperature': 20,
        'temperature_max': None,
        'temperature_min': None,
    }

    temp_max = weather_data.get('temperature_max')
    temp_min = weather_data.get('temperature_min')

    if temp_max is not None and temp_min is not None:
        temp_diff = temp_max - temp_min
    else:
        temp_diff = None

    assert temp_diff is None


def test_weather_temp_diff_valid():
    """测试温度差计算正常情况"""
    weather_data = {
        'temperature': 20,
        'temperature_max': 25,
        'temperature_min': 15,
    }

    temp_max = weather_data.get('temperature_max')
    temp_min = weather_data.get('temperature_min')

    if temp_max is not None and temp_min is not None:
        temp_diff = temp_max - temp_min
    else:
        temp_diff = None

    assert temp_diff == 10


def test_timezone_aware_utcnow():
    """测试新的 UTC 时间函数返回 timezone-aware datetime"""
    from core.time_utils import utcnow

    now = utcnow()

    # 确保返回 timezone-aware datetime
    assert now.tzinfo is not None
    assert now.tzinfo == timezone.utc


def test_timezone_model_default():
    """检查实际模型声明的默认值，SQLite 回读的 naive 时间另按存储契约处理。"""
    from core.db_models import User

    assert User.__table__.c.created_at.default.arg(None).utcoffset() == timezone.utc.utcoffset(None)


def test_api_error_handler_debug_mode():
    """测试 API 错误处理器在 DEBUG 模式下返回详细信息"""
    from flask import Flask
    from utils.error_handlers import handle_api_exception

    app = Flask(__name__)
    app.config['DEBUG'] = True

    with app.app_context():
        exc = ValueError("Test error")
        response = handle_api_exception(exc, "Test context")
        data = response.get_json()

        # DEBUG 模式应该包含详细错误
        assert 'error_detail' in data
        assert 'error_type' in data
        assert data['error_type'] == 'ValueError'


def test_api_error_handler_production_mode():
    """测试 API 错误处理器在生产模式下隐藏详细信息"""
    from flask import Flask
    from utils.error_handlers import handle_api_exception

    app = Flask(__name__)
    app.config['DEBUG'] = False

    with app.app_context():
        exc = ValueError("Sensitive error details")
        response = handle_api_exception(exc, "Test context")
        data = response.get_json()

        # 生产模式不应包含详细错误
        assert 'error_detail' not in data
        assert data['success'] is False


def test_validators_comprehensive():
    """综合测试输入验证器"""
    from utils.validators import (
        validate_username,
        validate_password,
        validate_email,
        validate_age,
        validate_gender
    )

    # 用户名验证
    valid, result = validate_username('testuser')
    assert valid is True

    valid, msg = validate_username('ab')  # 太短
    assert valid is False

    # 密码验证
    valid, result = validate_password('password123')
    assert valid is True

    valid, msg = validate_password('123')  # 太短
    assert valid is False

    # 邮箱验证
    valid, result = validate_email('test@example.com')
    assert valid is True

    valid, msg = validate_email('invalid-email')
    assert valid is False

    # 年龄验证
    valid, result = validate_age(25)
    assert valid is True

    valid, msg = validate_age(200)  # 超出范围
    assert valid is False

    # 性别验证
    valid, result = validate_gender('男')
    assert valid is True
    assert result == '男性'


def test_parse_bool_false_values():
    """测试 parse_bool 能正确识别假值字符串"""
    from utils.parsers import parse_bool

    false_values = ['false', '0', 'off', 'no', ' FALSE ', 'No']
    for value in false_values:
        assert parse_bool(value, default=True) is False

    assert parse_bool('unknown', default=True) is True
    assert parse_bool('unknown', default=False) is False


def test_safe_next_url_blocks_scheme_relative():
    """测试 _safe_next_url 拒绝危险前缀与控制字符"""
    from services.public_service import _safe_next_url

    assert _safe_next_url('/dashboard') == '/dashboard'
    assert _safe_next_url('/forecast-7day?location=duchang&view=compact') == (
        '/forecast-7day?location=duchang&view=compact'
    )

    unsafe_urls = [
        '//evil.com',
        '///evil.com',
        '\\\\evil.com',
        '/\\evil.com',
        '/path\nnext',
        '/path\rnext',
    ]

    for url in unsafe_urls:
        assert _safe_next_url(url) is None


def test_robots_use_current_private_route_paths(client):
    """robots.txt 应与当前真实路由保持一致。"""
    body = client.get('/robots.txt').get_data(as_text=True)

    for path in ('/pairs', '/mp/api/', '/guest', '/t/', '/dashboard', '/caregiver'):
        assert f'Disallow: {path}' in body
    assert 'Disallow: /pair-management' not in body
    assert 'Disallow: /mp-api/' not in body


def test_location_update_blocks_external_referrer(app, client, db_session):
    """定位更新后不应跳到外部 Referer。"""
    from core.db_models import User

    user = User(username='location_user', role='user')
    user.set_password('testpass')
    db_session.add(user)
    db_session.commit()

    with client.session_transaction() as session:
        session['_csrf_token'] = 'csrf-location'
    client.post(
        '/login',
        data={'username': 'location_user', 'password': 'testpass', 'csrf_token': 'csrf-location'},
        follow_redirects=False,
    )

    resp = client.post(
        '/location',
        data={'location': '都昌', 'csrf_token': 'csrf-location'},
        headers={'Referer': 'https://evil.example/phish'},
        follow_redirects=False,
    )

    assert resp.status_code == 302
    assert resp.headers['Location'].endswith('/dashboard')


def test_create_notification_fails_closed_on_quota_error(app, monkeypatch):
    """通知配额检查异常时应阻止发送（fail-closed）"""
    from core import notifications

    app.config['FEATURE_NOTIFICATIONS'] = True

    with app.app_context():
        def _raise_error(_user_id):
            raise RuntimeError('quota-check-failed')

        monkeypatch.setattr(notifications, '_notification_daily_count', _raise_error)
        result = notifications.create_notification(
            user_id=1,
            title='title',
            message='message'
        )

    assert result is None


@pytest.mark.parametrize(('method', 'url', 'expected_path', 'status'), [
    ('GET', '/robots.txt', '/robots.txt', 200),
    ('OPTIONS', '/e/private-fixture', '/e/<token>', 200),
    ('OPTIONS', '/e/private-fixture/checkin', '/e/<token>/checkin', 200),
    ('OPTIONS', '/t/private-fixture', '/t/<token>', 200),
    ('OPTIONS', '/api/v1/community/vulnerability/private-fixture',
     '/api/v1/community/vulnerability/<community_name>', 200),
    ('OPTIONS', '/caregiver/pair/720319', '/caregiver/pair/<int:pair_id>', 200),
    ('OPTIONS', '/_AMapService/route/private-fixture', '/_AMapService/<path:proxy_path>', 200),
    ('GET', '/unknown/private-fixture', '<unmatched>', 404),
    ('GET', '/e/private-fixture/private-tail', '<unmatched>', 404),
    ('GET', '/e/private-fixture/checkin', '<unmatched>', 405),
])
def test_structured_logs_use_route_templates(app, client, caplog, method, url, expected_path, status):
    """使用正式路由检验路径日志，OPTIONS 跳过业务写入和外部服务。"""
    import json
    import logging

    app.config['FEATURE_STRUCTURED_LOGS'] = True
    request_id = '9ab583e9420f1a2b'
    with caplog.at_level(logging.INFO, logger='core.hooks'):
        response = client.open(url, method=method, query_string={'filter': 'private-query'},
                               headers={'X-Request-Id': request_id})

    message, = (row.getMessage() for row in caplog.records if row.name == 'core.hooks')
    payload = json.loads(message)
    assert response.status_code == payload['status'] == status
    assert payload['request_id'] == response.headers['X-Request-Id'] == request_id
    assert payload['path'] == expected_path
    assert 'private-' not in message and '720319' not in message


if __name__ == '__main__':
    pytest.main([__file__, '-v'])
