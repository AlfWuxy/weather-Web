# -*- coding: utf-8 -*-
"""首页与避暑页数据动效回归测试。"""
import json
import re
from datetime import timedelta
from pathlib import Path

from core.time_utils import today_local, utcnow


PROJECT_ROOT = Path(__file__).resolve().parents[1]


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
    with client.session_transaction() as session:
        session['_user_id'] = f'{user_id}:1'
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
    from services.account_service import grant_health_consent
    grant_health_consent(member, user)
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
        lambda location: ({
            'temperature': 27.5,
            'temperature_max': 30,
            'temperature_min': 22,
            'humidity': 64,
            'pressure': 1008,
            'weather_condition': '多云',
            'observed_at': utcnow().isoformat(),
            'wind_speed': 2.5,
            'aqi': 42,
            'is_mock': False,
            'data_source': 'QWeather',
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
    assert 'data-fx="thermo-bar"' in body
    assert '已登记健康指标' in body
    assert 'data-fx="sparkline"' in body
    assert '父亲 · 当前登记' in body
    assert '橙线是最近一次登记的数值，看不出前后变化。' in body
    assert 'data-target="27.5" data-decimals="1"' in body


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
        return qweather_days, False, {'source': 'QWeather'}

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
        lambda _location: ({
            'temperature': 27,
            'temperature_max': 30,
            'temperature_min': 22,
            'humidity': 64,
            'pressure': 1008,
            'wind_speed': 2.5,
            'weather_condition': '多云',
            'observed_at': utcnow().isoformat(),
            'quality_version': 1,
            'pm25': 18,
            'aqi': 42,
            'air_observed_at': utcnow().isoformat(),
            'air_quality_available': True,
            'data_source': 'QWeather',
            'is_mock': False,
        }, False),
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
    assert captured['context'] == {'pm25': 18.0, 'aqi': 42.0}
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
    assert '暂无实时 7 日预报' in body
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
            'data_source': 'QWeather',
            'is_mock': False,
        })

    class FailingForecastService:
        def generate_7day_forecast(self, forecast_temps, start_date=None, context=None):
            raise RuntimeError('forecast unavailable')

    monkeypatch.setattr(
        'services.user.dashboard_service.get_qweather_forecast_with_cache',
        lambda location, days=7: (qweather_days, False, {'source': 'QWeather'}),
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
    assert '待计算' in body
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
            'observed_at': utcnow().isoformat(),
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
    """来源虽为 QWeather，关键字段缺失时仍不能显示或写入默认观测。"""
    from core.db_models import User, WeatherData

    user = User(username='dashboard_missing_weather_fields', role='user', community='都昌')
    user.set_password('testpass')
    db_session.add(user)
    db_session.commit()
    _login_as(client, user.id)

    monkeypatch.setattr(
        'services.user.dashboard_service.get_weather_with_cache',
        lambda location: ({
            'temperature': 36.5,
            'temperature_max': 39,
            'temperature_min': None,
            'humidity': 80,
            'pressure': 1000,
            'weather_condition': '晴',
            'wind_speed': 2,
            'aqi': 88,
            'is_mock': False,
            'data_source': 'QWeather',
        }, False),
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
    assert '天气正在更新，风险等级暂不显示' in body
    assert '已登记的避暑地点' in body
    assert '36.5' not in body
    assert '39°' not in body
    assert WeatherData.query.filter_by(date=today_local(), location='都昌').count() == 0

    assert elder_response.status_code == 200
    elder_body = elder_response.get_data(as_text=True)
    assert '天气更新中' in elder_body
    assert '暂时查不到可靠的天气。请另外看当地天气和预警。' in elder_body
    assert '出门前再看看当地天气和预警。不舒服时及时联系家人。' in elder_body
    assert '36.5' not in elder_body


def test_cooling_page_uses_real_weather_for_thermometer(client, db_session, monkeypatch):
    def fake_weather(location):
        return ({
            'temperature': 27.5,
            'weather_condition': '多云',
            'observed_at': utcnow().isoformat(),
            'is_mock': False,
            'data_source': 'QWeather',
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
            'observed_at': utcnow().isoformat(),
            'is_mock': True,
            'data_source': 'fallback',
        }, False)

    monkeypatch.setattr('services.public_service.get_weather_with_cache', fake_weather)

    response = client.get('/cooling?location=都昌')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'data-fx="thermometer"' not in body
    assert 'data-temp="36.5"' not in body


def _css_rule(css, selector):
    """限定到具体规则，避免别处同名属性使断言误通过。"""
    match = re.search(r'(?m)^' + re.escape(selector) + r'\s*\{([^{}]*)\}', css)
    assert match, selector
    return match.group(1)


def test_dashboard_counter_labels_and_narrow_layout():
    css = (PROJECT_ROOT / 'static/css/yilao.css').read_text(encoding='utf-8')
    # 说明标签的字号不能覆盖 strong 里嵌套的动态读数。
    for card in ('.yl-temperature-readout', '.yl-risk-meter-head'):
        assert f'{card} > span' in css
        assert f'{card} span' not in css
    for selector in ('.yl-temperature-readout strong', '.yl-risk-meter-head', '.yl-section-head-illustrated'):
        assert 'flex-wrap: wrap' in _css_rule(css, selector)
    assert 'flex: 1 1 15rem' in _css_rule(css, '.yl-section-head-main')
    assert 'padding-right: max(3rem, 52px)' in _css_rule(css, '.alert.alert-dismissible')
    assert 'min-height: 44px' in _css_rule(css, 'details.yl-more > summary')


def test_badges_alerts_and_buttons_use_readable_semantic_colors():
    styles = PROJECT_ROOT / 'static/css'
    css = (styles / 'yilao.css').read_text(encoding='utf-8')
    polish = (styles / 'apple-polish.css').read_text(encoding='utf-8')
    roots = _css_rule(css, ':root') + _css_rule(polish, ':root')
    colors = dict(re.findall(r'--yl-([\w-]+):\s*(#[\da-fA-F]{6});', roots))
    for name, key in (('success', 'success'), ('warning', 'warn'), ('danger', 'danger'), ('info', 'info')):
        ink, tint = colors[key + '-ink'], colors[key + '-50']
        assert _contrast_ratio(ink, tint) >= 4.5
        assert _contrast_ratio(ink, colors['surface']) >= 4.5
        assert _contrast_ratio(ink, colors['bg']) >= 4.5
        for selector in (f'.badge.bg-{name}-subtle', f'.alert-{name}'):
            rule = _css_rule(css, selector)
            assert f'background: var(--yl-{key}-50)' in rule
            assert f'color: var(--yl-{key}-ink)' in rule
        assert f'color: var(--yl-{key}-ink)' in _css_rule(css, f'.btn-outline-{name}')
    for selector in ('.yl-role-card .yl-role-icon', '.auth-panel .auth-panel-head .auth-icon-wrap'):
        assert 'color: #2A1A0F' in _css_rule(css, selector)
    for tone in ('orange-action', 'orange-400'):
        assert _contrast_ratio(colors[tone], '#2A1A0F') >= 4.5
    for tone in ('warn', 'orange-400'):
        assert _contrast_ratio(colors[tone], '#3F2B08') >= 4.5
    assert _contrast_ratio(colors['orange-ink'], colors['orange-50']) >= 4.5


def test_risk_colors_require_an_explicit_level():
    styles = PROJECT_ROOT / 'static/css'
    css = (styles / 'yilao.css').read_text(encoding='utf-8')
    assert 'color: var(--yl-ink)' in _css_rule(css, '.yl-risk-meter-head strong')
    assert 'color: var(--yl-orange-ink)' in _css_rule(css, '.yl-risk-meter-head strong.is-risk-mid')
    assert '--yl-level-ink' not in _css_rule(css, '.yl-elder-risk-card')
    levels = (
        ('low', 'success-ink'), ('medium', 'orange-ink'),
        ('high', 'danger-ink'), ('extreme', 'risk-peak'),
    )
    for level, ink in levels:
        rule = _css_rule(css, f'.yl-elder-risk-card[data-risk-level="{level}"]')
        assert f'--yl-level-ink: var(--yl-{ink})' in rule
    neutral = 'color: var(--yl-level-ink, var(--yl-ink))'
    assert neutral in _css_rule(css, '.yl-elder-risk-card em')
    elder = (styles / 'elder-fix.css').read_text(encoding='utf-8')
    assert neutral in _css_rule(elder, '.yl-elder-risk-card .yl-elder-risk-label')


def test_apple_polish_uses_accessible_action_and_muted_colors(client):
    response = client.get('/static/css/apple-polish.css')
    try:
        assert response.status_code == 200
        css = response.get_data(as_text=True)
    finally:
        response.close()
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


def test_home_loads_polish_layer_without_disabled_web_ai(client):
    response = client.get('/')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '/static/css/apple-polish.css' in body
    assert 'class="visually-hidden-focusable skip-link"' in body
    assert 'href="#main-content"' in body
    assert 'id="ai-chat-window"' not in body
    assert 'ai-floating-chat.css' not in body
    assert 'ai-floating-chat.js' not in body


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


def test_action_checkin_distinguishes_current_risk_from_daily_peak():
    """行动页不能把当前快照风险与当日已观察峰值混成同一字段。"""
    template = (PROJECT_ROOT / 'templates/action_checkin.html').read_text(encoding='utf-8')

    assert '当前高温健康风险等级' in template
    assert '今天记录的最高高温风险等级' in template
    assert 'status.risk_level' in template


def test_action_views_share_effective_confirmation_contract():
    """四个行动视图都要求确认时间和至少一项完成行动。"""
    pair_management = (PROJECT_ROOT / 'templates/pair_management.html').read_text(encoding='utf-8')
    caregiver_detail = (PROJECT_ROOT / 'templates/caregiver_pair_detail.html').read_text(encoding='utf-8')
    community_detail = (PROJECT_ROOT / 'templates/community_detail.html').read_text(encoding='utf-8')
    action_checkin = (PROJECT_ROOT / 'templates/action_checkin.html').read_text(encoding='utf-8')

    assert 'if item.confirmed' in pair_management
    assert 'is_effective_confirmation(status_today)' in caregiver_detail
    assert 'is_effective_confirmation(item)' in caregiver_detail
    assert 'item.confirmed_at and (item.actions_done_count or 0) >= 1' in community_detail
    assert 'status.confirmed_at and (status.actions_done_count or 0) >= 1' in action_checkin
