"""按普通主页和老人模式分别验证真实页面、查询和预报调用。"""
from datetime import timedelta
from unittest.mock import Mock

import pytest
from flask import template_rendered
from sqlalchemy import event

from core.db_models import (
    FamilyMember, FamilyMemberProfile, HealthRiskAssessment,
    MedicationReminder, Notification, User, WeatherAlert,
)
from core.time_utils import today_local
from services.guest_experience import delete_experience, get_experience, save_guest_assessment
from services.user import dashboard_service


@pytest.fixture
def dashboard_weather(app, monkeypatch):
    monkeypatch.setitem(app.config, 'FEATURE_ELDER_MODE', True)
    monkeypatch.setitem(app.config, 'FEATURE_NOTIFICATIONS', True)

    def reject_network(*args, **kwargs):
        pytest.fail('页面测试不得调用外部服务')

    monkeypatch.setattr('requests.sessions.Session.request', reject_network)
    monkeypatch.setattr(dashboard_service, 'ensure_user_location_valid', lambda: '都昌')
    observed = {
        'data_source': 'QWeather', 'temperature': 36, 'temperature_max': 38,
        'temperature_min': 29, 'humidity': 60, 'aqi': 40, 'weather_condition': '合成实况',
    }
    monkeypatch.setattr(dashboard_service, 'get_weather_with_cache', lambda location: (observed, True))
    daily = [
        {'date': (today_local() + timedelta(days=i)).isoformat(), 'temperature_max': 26,
         'temperature_min': 18, 'humidity': 60, 'condition': '合成七日天气'}
        for i in range(7)
    ]
    fetch_days = Mock(return_value=(daily, True, {}))
    model = Mock()
    model.generate_7day_forecast.return_value = ([], {})
    monkeypatch.setattr(dashboard_service, 'get_qweather_forecast_with_cache', fetch_days)
    monkeypatch.setattr(dashboard_service, 'get_forecast_service', lambda: model)
    return fetch_days, model.generate_7day_forecast


@pytest.mark.parametrize(('route', 'elder'), [
    ('/dashboard', False), ('/elder-mode', True), ('/dashboard?mode=elder', True),
])
def test_dashboard_reads_for_selected_view_and_keeps_weather_actions(client, db_session, dashboard_weather, route, elder):
    user = User(username='view-fixture', password_hash='unused', role='user', has_chronic_disease=True)
    db_session.add(user)
    db_session.flush()
    member = FamilyMember(user_id=user.id, name='合成家人', chronic_diseases='["测试"]')
    db_session.add(member)
    db_session.flush()
    db_session.add(FamilyMemberProfile(
        member_id=member.id, metrics='{"heart_rate": 80}',
        contact_prefs='{"emergency_name": "合成联系人", "emergency_phone": "0000"}',
    ))
    db_session.add(HealthRiskAssessment(
        user_id=user.id, risk_level='中风险', explain='{"explain":{"actions":["合成评估行动"]}}',
    ))
    reminder = MedicationReminder(
        user_id=user.id, medicine_name='合成提醒', weather_triggers='{"high_aqi":1}',
    )
    db_session.add_all([reminder, Notification(user_id=user.id, title='合成通知')])
    db_session.commit()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True

    queries = []

    def record_query(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith('SELECT'):
            queries.append(' '.join(statement.lower().split()))

    def check_rendered_context(sender, template, context, **extra):
        assert 'reminders' not in context

    engine = db_session.get_bind()
    event.listen(engine, 'before_cursor_execute', record_query)
    try:
        with template_rendered.connected_to(check_rendered_context, client.application):
            response = client.get(route)
    finally:
        event.remove(engine, 'before_cursor_execute', record_query)
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    days, model = dashboard_weather
    assert days.call_count == model.call_count == (0 if elder else 1)
    assert not any(' from notifications ' in query for query in queries)
    # 同一次请求会写预警和用药提醒；提交后不应再刷新已读过的评估。
    assessment_reads = sum(' from health_risk_assessments ' in query for query in queries)
    assert assessment_reads == (1 if elder else 0)
    if elder:
        assert '合成评估行动' in html and 'href="tel:0000"' in html
        assert '合成七日天气' not in html
        # 老人页只需要用于紧急联系人的关联查询。
        assert not any(' from family_members ' in query for query in queries)
        profile_reads = [query for query in queries if ' from family_member_profiles ' in query]
        assert len(profile_reads) == 1 and ' join family_members ' in profile_reads[0]
    else:
        assert html.count('class="day"') == 7 and '合成七日天气' in html
        assert '合成家人' in html and 'data-temp-theme="dynamic"' in html
    db_session.refresh(reminder)
    assert reminder.last_notified_at is not None
    assert WeatherAlert.query.filter_by(location='都昌').count() == 1


def test_guest_dashboard_reads_assessment_only_for_elder_actions(app, client, db_session, dashboard_weather, monkeypatch):
    assert client.get('/guest').status_code == 302
    with client.session_transaction() as session:
        guest_id = session['_user_id']
    state = get_experience(guest_id, create=False)
    save_guest_assessment(guest_id, {
        'assessment_date': '2026-06-22T10:00:00', 'risk_level': '中风险', 'risk_score': 45,
        'recommendations': '[]', 'explain': '{"explain":{"actions":["合成游客行动"]}}',
    }, state['version'])
    guest_assessment = Mock(wraps=dashboard_service.get_guest_assessment)
    monkeypatch.setattr(dashboard_service, 'get_guest_assessment', guest_assessment)
    assert client.get('/dashboard').status_code == 200
    guest_assessment.assert_not_called()
    elder = client.get('/elder-mode')
    assert elder.status_code == 200 and '合成游客行动' in elder.get_data(as_text=True)
    guest_assessment.assert_called_once_with()
    days, model = dashboard_weather
    assert days.call_count == model.call_count == 1

    # 体验结束后，下一请求仍须通过游客身份门禁。
    delete_experience(guest_id)
    with app.app_context():
        assert client.get('/dashboard').status_code == 409
    assert days.call_count == model.call_count == 1
