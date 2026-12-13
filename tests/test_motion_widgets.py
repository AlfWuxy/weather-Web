# -*- coding: utf-8 -*-
"""首页与避暑页数据动效回归测试。"""
import json
from datetime import timedelta
from pathlib import Path

from config import DEFAULT_LOCATION
from core.time_utils import today_local, utcnow
from core.weather_evidence import point_hash


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _production_weather(**overrides):
    """生成通过生产与空气质量门的实时和风天气。"""
    payload = {
        'temperature': 27.5,
        'location': '都昌县', 'weather_point_hash': point_hash(DEFAULT_LOCATION),
        'wind_speed_unit': 'm/s', 'aqi_standard': 'cn-mee',
        'temperature_range_source': 'daily', 'temperature_estimated': False,
        'temperature_range_date': today_local().isoformat(), 'temperature_range_updated_at': utcnow().isoformat(),
        'temperature_max': 30,
        'temperature_min': 22,
        'humidity': 64,
        'pressure': 1008,
        'weather_condition': '多云',
        'wind_speed': 2.5,
        'aqi': 42,
        'pm25': 18,
        'air_quality_available': True,
        'data_source': 'QWeather',
        'observed_at': utcnow().isoformat(),
        'air_observed_at': utcnow().isoformat(),
        'quality_version': 1,
        'is_mock': False,
    }
    payload.update(overrides)
    return payload


def _forecast_batch(rows, source='QWeather'):
    batch = {'forecast_point_hash': point_hash(DEFAULT_LOCATION), 'update_time': utcnow().isoformat(),
             'update_time_kind': 'provider' if source == 'QWeather' else 'retrieved'}
    extra = {'grid_longitude': 116.20, 'grid_latitude': 29.27} if source == 'Open-Meteo' else {}
    return ([{**row, **batch, **extra, 'temperature_unit': '°C'} for row in rows], False,
            dict(batch, source=source, location_code=DEFAULT_LOCATION))


def _relative_luminance(hex_color):
    """计算十六进制颜色的 WCAG 相对亮度。"""
    channels = [int(hex_color[index:index + 2], 16) / 255 for index in (1, 3, 5)]

    def linearize(channel):
        if channel <= 0.04045:
            return channel / 12.92
        return ((channel + 0.055) / 1.055) ** 2.4

    red, green, blue = [linearize(channel) for channel in channels]
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast_ratio(first, second):
    """返回两种颜色的 WCAG 对比度。"""
    lighter, darker = sorted(
        (_relative_luminance(first), _relative_luminance(second)),
        reverse=True,
    )
    return (lighter + 0.05) / (darker + 0.05)


def _login_as(client, user_id, csrf_token='test-csrf-token'):
    from core.db_models import User
    from core.extensions import db

    user = db.session.get(User, user_id)
    assert user is not None
    with client.session_transaction() as session:
        session['_user_id'] = user.get_id()
        session['_fresh'] = True
        session['_csrf_token'] = csrf_token


def test_dashboard_renders_temperature_and_registered_metric_widgets(client, db_session, monkeypatch):
    from core.db_models import FamilyMember, FamilyMemberProfile, User

    user = User(username='motion_user', role='user', community='都昌')
    user.set_password('testpass')
    db_session.add(user)
    db_session.commit()

    member = FamilyMember(user_id=user.id, name='父亲', relation='父亲', age=72)
    db_session.add(member)
    db_session.flush()
    db_session.add(FamilyMemberProfile(
        member_id=member.id,
        metrics=json.dumps({
            'blood_pressure': '138/82',
            'heart_rate': 78,
            'blood_sugar': 6.2,
        }, ensure_ascii=False)
    ))
    db_session.commit()
    _login_as(client, user.id)
    monkeypatch.setattr(
        'services.user.dashboard_service.get_weather_with_cache',
        lambda location: (_production_weather(), False),
        raising=False,
    )
    monkeypatch.setattr(
        'services.user.dashboard_service.get_qweather_forecast_with_cache',
        lambda location, days=7: ([], False, {'error': 'qweather_unavailable'}),
        raising=False,
    )

    response = client.get('/dashboard')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'data-fx="thermo-bar"' in body
    assert '已登记健康指标' in body
    assert 'data-fx="sparkline"' in body
    assert '父亲 · 当前登记' in body
    assert '橙线 = 当前登记值定位' in body


def test_dashboard_labels_openmeteo_as_basic_non_official_reference(
    client,
    db_session,
    monkeypatch,
):
    from core.db_models import User

    user = User(username='dashboard_openmeteo_copy', role='caregiver', community='都昌县')
    user.set_password('testpass')
    db_session.add(user)
    db_session.commit()
    _login_as(client, user.id)

    openmeteo_weather = _production_weather(
        data_source='Open-Meteo', grid_latitude=29.27, grid_longitude=116.20,
        aqi=None,
        pm25=None,
        air_quality_available=False,
    )
    openmeteo_days = [
        {
            'date': (today_local() + timedelta(days=index)).isoformat(),
            'temperature_max': 30 + index,
            'temperature_min': 22 + index,
            'condition': '多云',
            'precip_probability': 20,
            'data_source': 'Open-Meteo',
            'is_mock': False,
        }
        for index in range(7)
    ]
    monkeypatch.setattr(
        'services.user.dashboard_service.get_weather_with_cache',
        lambda _location: (openmeteo_weather, False),
    )
    monkeypatch.setattr(
        'services.user.dashboard_service.get_qweather_forecast_with_cache',
        lambda _location, days=7: ([], False, {'error': 'qweather_unavailable'}),
    )
    monkeypatch.setattr(
        'services.user.dashboard_service.get_openmeteo_forecast_with_cache',
        lambda _location, days=7: _forecast_batch(openmeteo_days[:days], 'Open-Meteo'),
    )

    response = client.get('/dashboard')
    elder_response = client.get('/elder-mode')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '今日天气行动参考为' in body
    assert '数据来源：Open-Meteo（都昌县）' in body
    assert '天气行动参考会分别核对气温、湿度、风和空气资料，不能替代官方预警' in body
    assert '7 日天气趋势' in body
    assert '预报来源：Open-Meteo' in body
    assert '本周显示天气暴露，未生成健康风险评分' in body
    assert '接下来一周的天气暴露参考' in body
    assert '仅天气预报' not in body
    assert '门诊高负荷估计' not in body
    assert '接下来一周的风险趋势' not in body
    assert elder_response.status_code == 200
    elder_body = elder_response.get_data(as_text=True)
    assert '数据来源：Open-Meteo（都昌县）' in elder_body
    assert '天气行动参考会分别核对气温、湿度、风和空气资料，不能替代官方预警' in elder_body
    assert '空气质量暂无可用观测' in body
    assert '天气行动参考' in body
    assert '今日天气健康风险为' not in body


def test_dashboard_forecast_uses_qweather_cards(client, db_session, monkeypatch):
    from core.db_models import User

    user = User(username='dashboard_qweather_user', role='user', community='都昌')
    user.set_password('testpass')
    db_session.add(user)
    db_session.commit()
    _login_as(client, user.id)
    start = today_local()

    qweather_days = []
    for idx in range(7):
        day = start + timedelta(days=idx)
        qweather_days.append({
            'date': day.strftime('%Y-%m-%d'),
            'temperature_max': 23 + idx,
            'temperature_min': 13 + idx,
            'temperature_mean': 18 + idx,
            'condition': '多云',
            'humidity': 64,
            'wind_speed': 2.5,
            'data_source': 'QWeather',
            'is_mock': False,
        })
    qweather_days[1]['temperature_max'] = 26
    qweather_days[1]['temperature_min'] = 18

    captured = {}

    def fake_qweather(location, days=7):
        captured['location'] = location
        captured['days'] = days
        batch = _forecast_batch(qweather_days)
        captured['meta'] = batch[2]
        return batch

    class FakeForecastService:
        def generate_7day_forecast(self, forecast_temps, start_date=None, context=None):
            captured['start_date'] = start_date
            captured['context'] = context
            forecasts = []
            for idx, _entry in enumerate(forecast_temps):
                day = start + timedelta(days=idx)
                forecasts.append({
                    'date': day.strftime('%Y-%m-%d'),
                    'probability_high_visits': 10 + idx,
                    'composite_exposure': {'score': 18 + idx, 'level': '低'},
                })
            return forecasts, {'recommendations': []}

    monkeypatch.setattr(
        'services.user.dashboard_service.get_qweather_forecast_with_cache',
        fake_qweather,
        raising=False,
    )
    monkeypatch.setattr(
        'services.user.dashboard_service.get_weather_with_cache',
        lambda _location: (_production_weather(temperature=27), False),
        raising=False,
    )
    monkeypatch.setattr(
        'services.user.dashboard_service.get_forecast_service',
        lambda: FakeForecastService(),
        raising=False,
    )

    response = client.get('/dashboard')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert captured['location'] == '都昌'
    assert captured['days'] == 7
    assert captured['start_date'] == start
    assert captured['context'] == {'forecast_meta': dict(captured['meta'], from_cache=False)}
    assert '26° / 18°' in body
    assert '演示风险' not in body
    assert '34°/26°' not in body


def test_dashboard_forecast_failure_does_not_render_demo_heat(client, db_session, monkeypatch):
    from core.db_models import User

    user = User(username='dashboard_qweather_fail_user', role='user', community='都昌')
    user.set_password('testpass')
    db_session.add(user)
    db_session.commit()
    _login_as(client, user.id)

    monkeypatch.setattr(
        'services.user.dashboard_service.get_qweather_forecast_with_cache',
        lambda location, days=7: ([], False, {'error': 'qweather_unavailable'}),
        raising=False,
    )

    response = client.get('/dashboard')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '暂无最新可用的 7 日预报' in body
    assert '演示风险' not in body
    assert '34°/26°' not in body


def test_dashboard_forecast_generation_failure_marks_risk_unknown(client, db_session, monkeypatch):
    from core.db_models import User

    user = User(username='dashboard_forecast_unknown_user', role='user', community='都昌')
    user.set_password('testpass')
    db_session.add(user)
    db_session.commit()
    _login_as(client, user.id)
    start = today_local()

    qweather_days = []
    for idx in range(7):
        day = start + timedelta(days=idx)
        qweather_days.append({
            'date': day.strftime('%Y-%m-%d'),
                'temperature_max': 24,
                'temperature_min': 16,
                'temperature_mean': 20,
                'humidity': 70,
                'condition': '阴',
                'wind_speed': 2.5,
            'data_source': 'QWeather',
            'is_mock': False,
        })

    class FailingForecastService:
        def generate_7day_forecast(self, forecast_temps, start_date=None, context=None):
            raise RuntimeError('forecast unavailable')

    monkeypatch.setattr(
        'services.user.dashboard_service.get_qweather_forecast_with_cache',
        lambda location, days=7: _forecast_batch(qweather_days),
        raising=False,
    )
    monkeypatch.setattr(
        'services.user.dashboard_service.get_forecast_service',
        lambda: FailingForecastService(),
        raising=False,
    )

    response = client.get('/dashboard')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '未生成健康风险' in body
    assert '风险 低风险 · 阴 · 24°/16°' not in body


def test_dashboard_current_risk_does_not_use_mock_weather(client, db_session, monkeypatch):
    from core.db_models import User, WeatherData

    user = User(username='dashboard_mock_weather_user', role='user', community='都昌')
    user.set_password('testpass')
    db_session.add(user)
    db_session.commit()
    _login_as(client, user.id)

    monkeypatch.setattr(
        'services.user.dashboard_service.get_weather_with_cache',
        lambda location: ({
            'temperature': 36.5,
            'temperature_max': 39,
            'temperature_min': 27,
            'humidity': 80,
            'pressure': 1000,
            'weather_condition': '晴',
            'wind_speed': 2,
            'aqi': 88,
            'is_mock': True,
            'data_source': 'fallback',
        }, False),
        raising=False,
    )
    monkeypatch.setattr(
        'services.user.dashboard_service.get_qweather_forecast_with_cache',
        lambda location, days=7: ([], False, {'error': 'qweather_unavailable'}),
        raising=False,
    )

    response = client.get('/dashboard')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '天气正在更新，风险等级暂不显示' in body
    assert '天气更新中' in body
    assert '36.5' not in body
    assert '高风险' not in body
    assert WeatherData.query.filter_by(date=today_local(), location='都昌').count() == 0


def test_dashboard_missing_critical_qweather_fields_stays_unavailable_and_does_not_persist(
    client,
    db_session,
    monkeypatch,
):
    """缺少最低温时只展示 fresh 实况，风险链与落库保持关闭。"""
    from core.db_models import User, WeatherData
    from core.weather import is_heat_action_weather_ready, is_qweather_production_ready
    from services.user.dashboard_service import _dashboard_weather_available

    user = User(username='dashboard_missing_weather_fields', role='user', community='都昌')
    user.set_password('testpass')
    db_session.add(user)
    db_session.commit()
    _login_as(client, user.id)

    weather_payload = {
        'temperature': 36.5,
        'weather_point_hash': point_hash(DEFAULT_LOCATION),
        'temperature_max': 39,
        'temperature_min': None,
        'humidity': 80,
        'pressure': 1000,
        'weather_condition': '晴',
        'wind_speed': 2,
        'aqi': 88,
        'observed_at': utcnow().isoformat(),
        'quality_version': 1,
        'air_quality_available': False,
        'is_mock': False,
        'data_source': 'QWeather',
    }
    assert _dashboard_weather_available(weather_payload) is True
    assert is_heat_action_weather_ready(weather_payload) is False
    assert is_qweather_production_ready(weather_payload) is False

    monkeypatch.setattr(
        'services.user.dashboard_service.get_weather_with_cache',
        lambda location: (weather_payload, False),
        raising=False,
    )
    monkeypatch.setattr(
        'services.user.dashboard_service.get_qweather_forecast_with_cache',
        lambda location, days=7: ([], False, {'error': 'qweather_unavailable'}),
        raising=False,
    )

    response = client.get('/dashboard')
    elder_response = client.get('/elder-mode')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '当前天气为 晴' in body
    assert '计算今日天气行动分所需的数据还不完整' in body
    assert '达到站内高温参考线' in body and '达到站内高温参考线' in elder_response.get_data(as_text=True)
    assert '36.5' in body
    assert '今天风险较低' not in body
    assert WeatherData.query.filter_by(date=today_local(), location='都昌').count() == 0

    assert elder_response.status_code == 200
    elder_body = elder_response.get_data(as_text=True)
    assert '风险数据还不完整' in elder_body
    assert '当前天气可以查看' in elder_body
    assert '可以按平常来' not in elder_body


def test_cooling_page_uses_real_weather_for_thermometer(client, db_session, monkeypatch):
    def fake_weather(location):
        return ({
            'temperature': 27.5,
            'weather_condition': '多云',
            'is_mock': False,
            'data_source': 'QWeather',
            'observed_at': utcnow().isoformat(),
        }, False)

    monkeypatch.setattr('services.public_service.get_weather_with_cache', fake_weather)

    response = client.get('/cooling?location=都昌')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'data-fx="thermometer"' in body
    assert 'data-temp="27.5"' in body
    assert '36.5' not in body


def test_cooling_page_hides_thermometer_for_mock_weather(client, db_session, monkeypatch):
    def fake_weather(location):
        return ({
            'temperature': 36.5,
            'weather_condition': '晴',
            'is_mock': True,
            'data_source': 'fallback',
        }, False)

    monkeypatch.setattr('services.public_service.get_weather_with_cache', fake_weather)

    response = client.get('/cooling?location=都昌')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'data-fx="thermometer"' not in body
    assert 'data-temp="36.5"' not in body


def test_apple_polish_uses_accessible_action_and_muted_colors(client):
    response = client.get('/static/css/apple-polish.css')

    assert response.status_code == 200
    css = response.get_data(as_text=True)
    assert '--yl-orange-action: #F68B33;' in css
    assert '--yl-orange-action-hover: #F67932;' in css
    assert '--yl-orange-ink: #A74407;' in css
    assert '--brand-deep: var(--yl-orange-ink);' in css
    assert '--bs-primary-text-emphasis: var(--yl-orange-ink);' in css
    assert '--yl-focus-ring: #D85B16;' in css
    assert '--yl-muted: #746E68;' in css
    assert '--yl-success: #477F42;' in css
    assert _contrast_ratio('#F68B33', '#2A1A0F') >= 4.5
    assert _contrast_ratio('#F67932', '#2A1A0F') >= 4.5
    assert _contrast_ratio('#A74407', '#FFFFFF') >= 4.5
    assert _contrast_ratio('#D85B16', '#FFFFFF') >= 3.0
    assert _contrast_ratio('#D85B16', '#FBF7EE') >= 3.0
    assert _contrast_ratio('#746E68', '#FBF7EE') >= 4.5
    assert _contrast_ratio('#477F42', '#FFFFFF') >= 4.5
    assert '.skip-link:focus-visible' in css
    assert ':focus-visible' in css
    assert '.form-check-input:checked' in css
    assert 'background-color: var(--yl-orange-ink);' in css
    assert 'border-color: var(--yl-focus-ring);' in css
    assert '.btn-outline-primary.active' in css
    assert '.auth-quicklist li::before' in css
    assert '.member-avatar' in css
    assert '--bs-pagination-active-bg: var(--yl-orange-action);' in css
    assert '#appNavDrawer .nav-link[aria-current="page"]' in css
    assert 'box-shadow: inset 3px 0 0 var(--yl-focus-ring);' in css
    assert '@media (hover: hover) and (pointer: fine)' in css
    assert 'transform: translateY(-1px);' in css
    assert 'body.motion-ready[data-motion~="m1"] .yl-feature-icon' in css
    assert 'animation: none;' in css


def test_home_chat_requires_configured_formal_user_and_keeps_markup_accessible(
    client,
    app,
    db_session,
):
    response = client.get('/')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '/static/css/apple-polish.css' in body
    assert 'class="visually-hidden-focusable skip-link"' in body
    assert 'href="#main-content"' in body
    assert 'id="ai-chat-window"' not in body

    app.config['SILICONFLOW_API_KEY'] = 'configured-for-markup-test'
    app.config['AI_ALLOWED_MODELS'] = ['deepseek-ai/DeepSeek-V3.2']
    anonymous_body = client.get('/').get_data(as_text=True)
    assert 'id="ai-chat-window"' not in anonymous_body

    from core.db_models import User

    user = User(username='motion_ai_formal_user', role='user')
    user.set_password('testpass')
    db_session.add(user)
    db_session.commit()
    csrf_token = 'motion-ai-csrf'
    with client.session_transaction() as session:
        session.clear()
        session['_csrf_token'] = csrf_token
    login_response = client.post(
        '/login',
        data={
            'username': user.username,
            'password': 'testpass',
            'csrf_token': csrf_token,
        },
        follow_redirects=False,
    )
    assert login_response.status_code == 302

    configured_body = client.get('/').get_data(as_text=True)
    assert 'id="ai-chat-window"' in configured_body
    assert 'role="dialog"' in configured_body
    assert 'aria-labelledby="ai-chat-title"' in configured_body
    assert 'aria-hidden="true"' in configured_body
    assert 'aria-controls="ai-chat-window"' in configured_body
    assert 'aria-expanded="false"' in configured_body
    assert 'role="log"' in configured_body

    # GuestUser 即使服务已配置，也不能看到浮窗入口。
    logout_response = client.post(
        '/logout',
        data={'csrf_token': csrf_token},
        follow_redirects=False,
    )
    assert logout_response.status_code == 302
    assert client.get('/guest').status_code == 302
    guest_body = client.get('/').get_data(as_text=True)
    assert 'id="ai-chat-window"' not in guest_body


def test_ai_chat_script_keeps_aria_and_focus_state_in_sync():
    script = (PROJECT_ROOT / 'static/js/ai-floating-chat.js').read_text(encoding='utf-8')

    assert "toggleButton.setAttribute('aria-expanded', open ? 'true' : 'false')" in script
    assert "chatWindow.setAttribute('aria-hidden', open ? 'false' : 'true')" in script
    assert "event.key !== 'Escape'" in script
    assert "setOpen(false, { restoreFocus: true })" in script
    assert "setOpen(false, { restoreFocus: false })" in script
    assert 'focusInput: false' in script
    assert 'focusWithoutScrolling(focusReturnTarget || toggleButton)' in script


def test_data_effect_scripts_render_immediately_for_reduced_motion():
    primary = (PROJECT_ROOT / 'static/js/yilao-data-fx.js').read_text(encoding='utf-8')
    extra = (PROJECT_ROOT / 'static/js/yilao-data-fx-extra.js').read_text(encoding='utf-8')

    for script in (primary, extra):
        assert "window.matchMedia('(prefers-reduced-motion: reduce)').matches" in script
        assert 'function renderNumber' in script
        assert 'if (prefersReducedMotion())' in script

    assert 'renderNumber(el, to, decimals);' in primary
    assert 'if (supportsIO && !reduceMotion)' in primary
    assert "merc.style.height = (pct / 100 * tubeH) + 'px';" in extra
    assert "marker.style.left = pct + '%';" in extra
    assert "if ('IntersectionObserver' in window && !reduceMotion)" in extra


def test_action_checkin_reduced_motion_uses_instant_scroll():
    template = (PROJECT_ROOT / 'templates/action_checkin.html').read_text(encoding='utf-8')

    assert "window.matchMedia('(prefers-reduced-motion: reduce)').matches" in template
    assert "behavior: reduceMotion ? 'auto' : 'smooth'" in template
