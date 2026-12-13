# -*- coding: utf-8 -*-
"""
验收测试 — 第一批热修 (#2/#4/#6/#9/#14)

每个修复至少 正向 + 负向 两条测试。
运行: pytest tests/test_bugfix_batch1.py -v
"""
import json
from datetime import datetime, timezone
from pathlib import Path
import pytest


# ── helpers ──────────────────────────────────────────────────────────


def _make_user(db_session, username, password, role='user', age=30, gender='男性'):
    from core.db_models import User
    u = User(username=username, role=role, age=age, gender=gender)
    u.set_password(password)
    db_session.add(u)
    db_session.commit()
    return u


def _login(client, username, password):
    """登录并返回 csrf_token."""
    csrf = 'test-csrf'
    with client.session_transaction() as s:
        s['_csrf_token'] = csrf
    resp = client.post('/login', data={
        'username': username,
        'password': password,
        'csrf_token': csrf,
    }, follow_redirects=True)
    return csrf, resp


def _csrf(client, token='test-csrf'):
    """注入 CSRF token 到 session."""
    with client.session_transaction() as s:
        s['_csrf_token'] = token
    return token


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_local_storage_json_reads_are_isolated_and_shape_checked():
    action_template = (PROJECT_ROOT / 'templates' / 'action_checkin.html').read_text()
    pair_template = (PROJECT_ROOT / 'templates' / 'pair_management.html').read_text()

    assert "const contactStorageKey = 'heat_action_contact';" in action_template
    assert 'try {' in action_template
    assert '!Array.isArray(storedContact)' in action_template
    assert "typeof storedContact.name === 'string'" in action_template
    assert "typeof storedContact.phone === 'string'" in action_template
    assert 'localStorage.removeItem(contactStorageKey);' in action_template

    assert "const storageKey = 'heat_action_alt_contacts';" in pair_template
    assert 'Array.isArray(storedContacts)' in pair_template
    assert 'storedContacts.every((item)' in pair_template
    assert "typeof item.name === 'string'" in pair_template
    assert "typeof item.phone === 'string'" in pair_template
    assert 'localStorage.removeItem(storageKey);' in pair_template


def test_sanitize_input_without_bleach_returns_plain_text(monkeypatch):
    import builtins

    from utils.validators import sanitize_input

    real_import = builtins.__import__

    def import_without_bleach(name, *args, **kwargs):
        if name == 'bleach':
            raise ImportError('测试 bleach 缺失场景')
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', import_without_bleach)

    assert sanitize_input('<p>Hello &amp; World</p>') == 'Hello & World'
    assert sanitize_input('<script>alert(1)</script><b>安全文本</b>') == '安全文本'
    assert '<' not in sanitize_input('<img src=x onerror=alert(1)>')
    assert sanitize_input('血压 < 120，> 90') == '血压 < 120，> 90'
    assert sanitize_input('A &lt; B &gt; C') == 'A < B > C'
    assert sanitize_input('&lt;script&gt;alert(1)&lt;/script&gt;安全') == '安全'


# ====================================================================
# #2  修改密码需校验旧密码
# ====================================================================


class TestPasswordChangeRequiresOldPassword:
    """Bug #2: profile_service 修改密码必须先验证旧密码。"""

    def test_wrong_old_password_rejected(self, app, client):
        """负向: 旧密码错误 → 密码不变、有错误提示。"""
        from core.extensions import db
        with app.app_context():
            db.create_all()
            user = _make_user(db.session, 'pwuser', 'OldPass123!')
            original_hash = user.password_hash
            csrf, _ = _login(client, 'pwuser', 'OldPass123!')

            resp = client.post('/profile', data={
                'form_id': 'password',
                'old_password': 'WrongOldPass!',
                'new_password': 'NewPass456!',
                'csrf_token': csrf,
            }, follow_redirects=True)

            db.session.refresh(user)
            assert user.password_hash == original_hash, "旧密码错误时密码哈希不应改变"

    def test_correct_old_password_accepted(self, app, client):
        """正向: 旧密码正确 + 新密码合规 → 密码更新。"""
        from core.extensions import db
        with app.app_context():
            db.create_all()
            user = _make_user(db.session, 'pwuser2', 'OldPass123!')
            original_hash = user.password_hash
            csrf, _ = _login(client, 'pwuser2', 'OldPass123!')

            resp = client.post('/profile', data={
                'form_id': 'password',
                'old_password': 'OldPass123!',
                'new_password': 'NewPass456!',
                'confirm_password': 'NewPass456!',
                'csrf_token': csrf,
            }, follow_redirects=True)

            db.session.refresh(user)
            assert user.password_hash != original_hash, "密码哈希应当改变"
            assert user.check_password('NewPass456!'), "应当能用新密码验证"
            with client.session_transaction() as session:
                assert '_user_id' not in session, "改密后应退出当前会话"

    def test_missing_old_password_rejected(self, app, client):
        """负向: 不提交旧密码 → 拒绝。"""
        from core.extensions import db
        with app.app_context():
            db.create_all()
            user = _make_user(db.session, 'pwuser3', 'OldPass123!')
            original_hash = user.password_hash
            csrf, _ = _login(client, 'pwuser3', 'OldPass123!')

            resp = client.post('/profile', data={
                'form_id': 'password',
                'old_password': '',
                'new_password': 'NewPass456!',
                'csrf_token': csrf,
            }, follow_redirects=True)

            db.session.refresh(user)
            assert user.password_hash == original_hash, "未提供旧密码时密码不应改变"


# ====================================================================
# 登录锁定兜底（Redis 不可用时）
# ====================================================================


class TestLoginLockoutFallback:
    def test_login_lockout_uses_db_when_redis_unavailable(self, app, client):
        from unittest.mock import patch
        from core.extensions import db
        from core.db_models import ShortCodeAttempt
        from core.security import hash_identifier

        with app.app_context():
            db.create_all()
            _make_user(db.session, 'lockdbuser', 'RightPass123!')
            app.config['RATE_LIMIT_LOGIN'] = '100 per minute'
            app.config['LOGIN_MAX_FAILURES'] = 2
            app.config['LOGIN_LOCKOUT_SECONDS'] = 300

        csrf = _csrf(client, token='lock-csrf')
        with patch('core.weather._get_redis_client', return_value=None):
            # 两次失败触发锁定
            for _ in range(2):
                client.post('/login', data={
                    'username': 'lockdbuser',
                    'password': 'WrongPass!',
                    'csrf_token': csrf,
                }, follow_redirects=False)

            # 即便密码正确，也应被锁定
            resp = client.post('/login', data={
                'username': 'lockdbuser',
                'password': 'RightPass123!',
                'csrf_token': csrf,
            }, follow_redirects=False)

        assert resp.status_code == 200
        assert '登录失败次数过多' in resp.get_data(as_text=True)
        with client.session_transaction() as sess:
            assert not sess.get('_user_id'), "锁定期间不应写入登录态"

        with app.app_context():
            key_hash = hash_identifier('login:lockdbuser')
            row = ShortCodeAttempt.query.filter_by(key_hash=key_hash).first()
            assert row is not None
            assert (row.failed_count or 0) >= 2


# ====================================================================
# #6  三个 v1 POST 端点补 @login_required
# ====================================================================


class TestV1EndpointsRequireAuth:
    """Bug #6: forecast/daily, chronic/population, alert/comprehensive 需登录。"""

    @pytest.mark.parametrize('path', [
        '/api/v1/forecast/daily',
        '/api/v1/chronic/population',
        '/api/v1/alert/comprehensive',
    ])
    def test_unauthenticated_post_rejected(self, app, client, path):
        """负向: 未登录 POST 被拒绝 (CSRF 400 或 login 302/401)。"""
        from core.extensions import db
        with app.app_context():
            db.create_all()
            # 带上 CSRF token 以测试 login_required 而非 CSRF 拦截
            csrf = _csrf(client)
            resp = client.post(path, data=json.dumps({}),
                               content_type='application/json',
                               headers={'X-CSRF-Token': csrf})
            # 未登录用户应被拒绝: CSRF 400, or login redirect 302, or 401
            assert resp.status_code in (302, 400, 401, 403), \
                f"{path}: 未登录应被拒绝, 实际 {resp.status_code}"
            # 确保不是 200 (成功响应)
            assert resp.status_code != 200

    def test_authenticated_post_not_auth_rejected(self, app, client):
        """正向: 登录后 POST 不被认证层拒绝。"""
        from core.extensions import db
        with app.app_context():
            db.create_all()
            _make_user(db.session, 'apiuser', 'ApiPass123!')
            csrf, _ = _login(client, 'apiuser', 'ApiPass123!')

            resp = client.post('/api/v1/forecast/daily',
                               data=json.dumps({}),
                               content_type='application/json',
                               headers={'X-CSRF-Token': csrf})
            # 登录后不应被 302 重定向到登录页
            assert resp.status_code != 302 or '/login' not in (resp.headers.get('Location') or ''), \
                f"登录后不应被重定向到登录页, 实际 {resp.status_code}"


# ====================================================================
# #9  member_id 归属校验
# ====================================================================


class TestMemberIdOwnership:
    """Bug #9: health diary / medication reminder 的 member_id 必须属于当前用户。"""

    def test_diary_with_foreign_member_rejected(self, app, client):
        """负向: 用户 A 提交用户 B 的 member_id → 拒绝。"""
        from core.extensions import db
        from core.db_models import FamilyMember, HealthDiary
        with app.app_context():
            db.create_all()
            user_a = _make_user(db.session, 'userA', 'PassA123!')
            user_b = _make_user(db.session, 'userB', 'PassB123!')
            member_b = FamilyMember(user_id=user_b.id, name='老人B', relation='父亲')
            db.session.add(member_b)
            db.session.commit()

            csrf, _ = _login(client, 'userA', 'PassA123!')
            client.post('/health-diary', data={
                'member_id': str(member_b.id),
                'symptoms': '头痛',
                'severity': 'mild',
                'csrf_token': csrf,
            })

            diary = HealthDiary.query.filter_by(user_id=user_a.id, member_id=member_b.id).first()
            assert diary is None, "不应允许关联其他用户的 member_id"

    def test_diary_with_own_member_accepted(self, app, client):
        """正向: 用户提交自己的 member_id → 成功。"""
        from core.extensions import db
        from core.db_models import FamilyMember, HealthDiary
        with app.app_context():
            db.create_all()
            user = _make_user(db.session, 'userC', 'PassC123!')
            member = FamilyMember(user_id=user.id, name='老人C', relation='母亲')
            db.session.add(member)
            db.session.commit()

            csrf, _ = _login(client, 'userC', 'PassC123!')
            client.post('/health-diary', data={
                'member_id': str(member.id),
                'symptoms': '正常',
                'severity': 'none',
                'csrf_token': csrf,
            })

            diary = HealthDiary.query.filter_by(user_id=user.id, member_id=member.id).first()
            assert diary is not None, "应允许关联自己的 member_id"


# ====================================================================
# #14  小程序创建老人原子事务
# ====================================================================


class TestMpApiAtomicCreate:
    """Bug #14: POST /mp/api/v1/elders 应为原子操作。"""

    def test_successful_create_has_both_member_and_pair(self, app, client):
        """正向: 成功创建 → 同时存在 FamilyMember 和 Pair。"""
        from core.extensions import db
        from core.db_models import FamilyMember, Pair
        from core.usage import create_api_token
        with app.app_context():
            db.create_all()
            user = _make_user(db.session, 'mpuser', 'MpPass123!')
            token = create_api_token(user.id, name='test')

            resp = client.post('/mp/api/v1/elders',
                               data=json.dumps({
                                   'name': '测试老人',
                                   'relation': '父亲',
                                   'location_query': '北京市',
                               }),
                               content_type='application/json',
                               headers={'Authorization': f'Bearer {token}'})
            data = resp.get_json()
            assert data['success'] is True

            member = FamilyMember.query.filter_by(user_id=user.id).first()
            pair = Pair.query.filter_by(caregiver_id=user.id).first()
            assert member is not None, "应创建 FamilyMember"
            assert pair is not None, "应创建 Pair"
            assert pair.member_id == member.id
            assert bool(pair.short_code), "应生成短码"
            assert bool(pair.elder_code), "应生成老人码"

    def test_missing_fields_rejected(self, app, client):
        """负向: 缺少必填字段 → 400, 无残留记录。"""
        from core.extensions import db
        from core.db_models import FamilyMember
        from core.usage import create_api_token
        with app.app_context():
            db.create_all()
            user = _make_user(db.session, 'mpuser2', 'MpPass123!')
            token = create_api_token(user.id, name='test')

            resp = client.post('/mp/api/v1/elders',
                               data=json.dumps({'name': ''}),
                               content_type='application/json',
                               headers={'Authorization': f'Bearer {token}'})
            assert resp.status_code == 400

            count = FamilyMember.query.filter_by(user_id=user.id).count()
            assert count == 0, "校验失败不应留下残留记录"


# ====================================================================
# #4  Open-Meteo 回退 AQI 标记修正
# ====================================================================


class TestOpenMeteoAqiFlag:
    """用同一固定时钟验证气温、日预报、小时范围和空气各自的可用性。"""

    @pytest.fixture
    def source(self, app, monkeypatch):
        from datetime import timedelta
        from email.utils import format_datetime
        from unittest.mock import MagicMock
        from core.heat_inputs import LOCAL
        from services import weather_service as module

        now = datetime(2026, 8, 27, 8, 15, tzinfo=LOCAL)
        ticks = [now.replace(minute=0) + timedelta(hours=i) for i in range(1, 7)]
        temperatures = [18, 22, 30, 35, 26, 20]
        monkeypatch.setattr(module, 'utcnow', lambda: now)
        monkeypatch.setattr(module, 'today_local', lambda: now.date())
        monkeypatch.setattr(module, 'reserve_qweather_request', lambda _endpoint: True)
        monkeypatch.setattr(module, '_record_external_api_timing', lambda *_args: None)

        def response(body, status=200):
            res = MagicMock()
            res.json.return_value = body
            res.status_code = status
            res.headers = {'Content-Type': 'application/json',
                           'Date': format_datetime(now.astimezone(timezone.utc), usegmt=True)}
            return res

        data = {
            'timezone': 'Asia/Shanghai', 'utc_offset_seconds': 28800,
            'latitude': 29.279436, 'longitude': 116.23272,
            'current': {
                'time': '2026-08-27T08:15', 'temperature_2m': 28, 'relative_humidity_2m': 65,
                'surface_pressure': 1010, 'weather_code': 1, 'wind_speed_10m': 5,
            },
            'current_units': {'time': 'iso8601', 'temperature_2m': '°C', 'relative_humidity_2m': '%',
                              'surface_pressure': 'hPa', 'weather_code': 'wmo code', 'wind_speed_10m': 'km/h'},
            'daily': {'time': ['2026-08-27'], 'temperature_2m_max': [36], 'temperature_2m_min': [18]},
            'daily_units': {'time': 'iso8601', 'temperature_2m_min': '°C', 'temperature_2m_max': '°C'},
            'hourly': {'time': [t.strftime('%Y-%m-%dT%H:%M') for t in ticks],
                       'temperature_2m': temperatures},
            'hourly_units': {'time': 'iso8601', 'temperature_2m': '°C'},
        }
        qnow = {
            'code': '200', 'now': {'temp': '30', 'humidity': '60', 'pressure': '1013', 'text': '晴',
                                    'windSpeed': '5', 'obsTime': now.isoformat()},
        }
        qdaily = {
            'code': '200', 'updateTime': now.isoformat(),
            'daily': [{'fxDate': '2026-08-27', 'tempMax': '37', 'tempMin': '19'}],
        }
        qhourly = {
            'code': '200', 'updateTime': now.isoformat(),
            'hourly': [{'fxTime': t.isoformat(), 'temp': str(v)} for t, v in zip(ticks, temperatures)],
        }
        calls = []

        def request(url, **kwargs):
            calls.append(url)
            if url.endswith('/forecast'):
                return response(data)
            for suffix, result in (('/now', qnow), ('/7d', qdaily), ('/24h', qhourly)):
                if url.endswith(suffix):
                    return response(result, 200 if result else 500)
            if '/airquality/v1/current/' in url:
                return response({'code': '404'})
            pytest.fail('测试只使用已指定的合成报文')

        monkeypatch.setattr(module.requests, 'get', request)
        with app.app_context():
            ws = module.WeatherService()
            ws.qweather_key = 'test_key'
            ws.api_base_url = 'https://synthetic.invalid/v7'
            ws.canonical_location = '116.20,29.27'
            yield ws, data, qdaily, qhourly, calls

    def test_openmeteo_returns_estimated_aqi(self, source):
        """备用来源提供的格点值有有效时刻，但没有空气观测。"""
        ws, *_ = source
        result = ws._get_openmeteo_weather()
        assert result['aqi'] is None and result['pm25'] is None
        assert result['air_quality_available'] is False
        assert result['observed_at_kind'] == 'model_valid_time'
        assert result['temperature'] == 28 and result['temperature_unit'] == '°C'
        assert result['temperature_max'] == 36 and result['temperature_min'] == 18
        assert result['temperature_range_time_kind'] == 'retrieved'
        assert result['temperature_estimated'] is False and result['is_mock'] is False
        assert result['data_source'] == 'Open-Meteo'

    def test_qweather_realtime_uses_daily_extremes(self, source):
        ws, _, _, _, calls = source
        result = ws.get_current_weather()
        assert result['data_source'] == 'QWeather'
        assert result['temperature'] == 30 and result['air_quality_available'] is False
        assert result['temperature_max'] == 37 and result['temperature_min'] == 19
        assert result['temperature_estimated'] is False and result['temperature_range_source'] == 'daily'
        assert result['temperature_range_time_kind'] == 'provider'
        assert not any(url.endswith('/24h') for url in calls)

    def test_openmeteo_uses_hourly_when_daily_missing(self, source):
        ws, data, _, _, calls = source
        data.pop('daily')
        result = ws._get_openmeteo_weather()
        assert len(calls) == 1
        assert result['temperature_max'] == 35 and result['temperature_min'] == 18
        assert result['temperature_estimated'] is True and result['temperature_range_source'] == 'hourly'
        assert result['temperature_range_hours'][0] == ['2026-08-27T09:00:00+08:00', 18]
        assert result['temperature_range_hours'][-1] == ['2026-08-27T14:00:00+08:00', 20]

    def test_qweather_realtime_fallback_estimated_when_daily_unavailable(self, source):
        ws, _, daily, _, _ = source
        daily.clear()
        result = ws.get_current_weather()
        assert result['temperature_max'] == 35 and result['temperature_min'] == 18
        assert result['temperature_estimated'] is True and result['temperature_range_source'] == 'hourly'
        assert len(result['temperature_range_hours']) == 6
        assert result['hourly_mode'] == 'partial_24h' and result['hourly_temps'] is None

    def test_qweather_realtime_marks_unavailable_when_no_daily_and_hourly(self, source):
        ws, _, daily, hourly, _ = source
        daily.clear()
        hourly.clear()
        result = ws.get_current_weather()
        assert result['temperature'] == 30 and result['temperature_max'] is None and result['temperature_min'] is None
        assert result['temperature_range_source'] == 'unavailable' and result['temperature_range_confidence'] == 'none'

    def test_extreme_weather_can_detect_large_diurnal_range(self, source):
        ws, _, daily, _, _ = source
        result = ws.get_current_weather()
        assert '温差过大' in [c['type'] for c in ws.identify_extreme_weather(result)['conditions']]
        # 同一温差如果只由未来六个小时推得，不能据此声称是全天预报。
        daily.clear()
        subset = ws.get_current_weather()
        assert '温差过大' not in [c['type'] for c in ws.identify_extreme_weather(subset)['conditions']]


class TestSunshineInputNormalization:
    """#5 协议级修复：统一日照输入单位为秒，兼容小时输入。"""

    def test_sunshine_duration_hours_is_converted_to_seconds(self):
        from services.api_service import _normalize_sunshine_seconds
        seconds = _normalize_sunshine_seconds({'sunshine_duration_hours': 6})
        assert seconds == 21600.0

    def test_legacy_small_sunshine_hours_is_treated_as_hours(self):
        from services.api_service import _normalize_sunshine_seconds
        seconds = _normalize_sunshine_seconds({'sunshine_hours': 5})
        assert seconds == 18000.0

    def test_sunshine_duration_seconds_takes_precedence(self):
        from services.api_service import _normalize_sunshine_seconds
        seconds = _normalize_sunshine_seconds({
            'sunshine_duration_seconds': 12345,
            'sunshine_hours': 6
        })
        assert seconds == 12345.0

    def test_legacy_ambiguous_sunshine_hours_rejected(self):
        from services.api_service import _normalize_sunshine_seconds
        with pytest.raises(ValueError):
            _normalize_sunshine_seconds({'sunshine_hours': 30})

    def test_ml_predict_api_rejects_ambiguous_legacy_sunshine_hours(self, app, client):
        from core.extensions import db
        with app.app_context():
            db.create_all()
            _make_user(db.session, 'sunapiuser', 'SunPass123!')
            csrf, _ = _login(client, 'sunapiuser', 'SunPass123!')

            resp = client.post(
                '/api/v1/ml/predict',
                data=json.dumps({'sunshine_hours': 30}),
                content_type='application/json',
                headers={'X-CSRF-Token': csrf}
            )
            assert resp.status_code == 400


# ====================================================================
# 审计IP：受信代理边界 + 隐私保护
# ====================================================================


class TestAuditIpTrustBoundary:
    def test_untrusted_remote_does_not_trust_xff(self, app):
        from core.audit import _get_client_ip
        with app.test_request_context(
            '/audit',
            headers={'X-Forwarded-For': '8.8.8.8'},
            environ_base={'REMOTE_ADDR': '203.0.113.10'}
        ):
            assert _get_client_ip() == '203.0.113.10'

    def test_trusted_proxy_parses_xff_right_to_left(self, app):
        from core.audit import _get_client_ip
        app.config['TRUSTED_PROXY_CIDRS'] = '127.0.0.1/32,::1/128'
        with app.test_request_context(
            '/audit',
            headers={'X-Forwarded-For': '8.8.8.8, 198.51.100.23'},
            environ_base={'REMOTE_ADDR': '127.0.0.1'}
        ):
            # $proxy_add_x_forwarded_for 场景下，右端更接近真实客户端
            assert _get_client_ip() == '198.51.100.23'

    def test_log_security_event_persists_hashed_ip_only(self, app):
        from core.extensions import db
        from core.db_models import AuditLog
        from core.security import hash_identifier
        from utils.audit_log import log_security_event

        with app.app_context():
            app.config['FEATURE_AUDIT_LOGS'] = True
            app.config['TRUSTED_PROXY_CIDRS'] = '127.0.0.1/32,::1/128'
            db.create_all()

            with app.test_request_context(
                '/audit',
                headers={'X-Forwarded-For': '9.9.9.9, 198.51.100.23', 'User-Agent': 'pytest'},
                environ_base={'REMOTE_ADDR': '127.0.0.1'}
            ):
                log_security_event('ip_privacy_test')

            row = AuditLog.query.filter_by(action='ip_privacy_test').first()
            assert row is not None
            assert row.ip_address == hash_identifier('198.51.100.23')
            assert row.ip_address != '198.51.100.23'
