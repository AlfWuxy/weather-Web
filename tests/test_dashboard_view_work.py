"""按普通主页和老人模式分别验证真实页面、查询和预报调用。"""
import json
from datetime import datetime, timedelta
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


@pytest.fixture
def dashboard_queries(db_session):
    queries, assessment_fields = [], []

    def record_query(conn, cursor, statement, parameters, context, executemany):
        sql = ' '.join(statement.lower().split())
        if sql.startswith('select '):
            queries.append(sql)
            if ' from health_risk_assessments ' in sql:
                assessment_fields.append({column.name for column in context.compiled.statement.selected_columns})

    engine = db_session.get_bind()
    event.listen(engine, 'before_cursor_execute', record_query)
    try:
        yield queries, assessment_fields
    finally:
        event.remove(engine, 'before_cursor_execute', record_query)


@pytest.mark.parametrize(('route', 'elder'), [
    ('/dashboard', False), ('/elder-mode', True), ('/dashboard?mode=elder', True),
])
def test_dashboard_reads_for_selected_view_and_keeps_weather_actions(
        client, db_session, dashboard_weather, dashboard_queries, route, elder):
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

    def check_rendered_context(sender, template, context, **extra):
        assert 'reminders' not in context
        if elder:
            assert {'assessment', 'assessment_explain', 'demo_mode', 'weather_source_city',
                    'weather_is_mock', 'is_guest'}.isdisjoint(context)
            assert context['assessment_risk_level'] == '中风险'
            assert context['weather'].weather_condition == '合成实况'

    with template_rendered.connected_to(check_rendered_context, client.application):
        response = client.get(route)
    queries, assessment_fields = dashboard_queries
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    days, model = dashboard_weather
    assert days.call_count == model.call_count == (0 if elder else 1)
    assert not any(' from notifications ' in query for query in queries)
    # 同一次请求会写预警和用药提醒；提交后不应再刷新已读过的评估。
    assert assessment_fields == ([{'risk_level', 'recommendations', 'explain'}] if elder else [])
    if elder:
        assert '合成评估行动' in html and 'href="tel:0000"' in html
        assert '<p>合成联系人</p>' in html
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


@pytest.mark.parametrize(('has_record', 'level', 'score', 'weather_ready', 'expected'), [
    (False, None, None, True, '--'), (True, '合成后备等级', None, True, '合成后备等级'),
    (True, '', None, True, '--'), (True, None, None, True, '--'),
    (True, '合成后备等级', 0, True, '0'), (True, '合成后备等级', None, False, '--'),
], ids=['absent', 'saved', 'empty-level', 'null-level', 'zero-score', 'missing-weather'])
def test_elder_assessment_fallback_requires_own_record_and_weather(
        client, db_session, dashboard_weather, monkeypatch, has_record, level, score, weather_ready, expected):
    import re

    owner = User(username='elder-owner', password_hash='unused')
    other = User(username='elder-other', password_hash='unused')
    db_session.add_all([owner, other])
    db_session.flush()
    latest = datetime(2026, 1, 2)
    if has_record:
        # 后插入时间更早的记录，验证选用记录的评估时间。
        db_session.add_all([
            HealthRiskAssessment(user_id=owner.id, assessment_date=latest, risk_level=level,
                                 recommendations='[{"advice":"合成既有建议"}]'),
            HealthRiskAssessment(user_id=owner.id, assessment_date=latest - timedelta(days=1),
                                 risk_level='合成旧等级', recommendations='[{"advice":"合成旧建议"}]'),
            HealthRiskAssessment(user_id=owner.id, assessment_date=latest, risk_level='A同刻等级',
                                 recommendations='[{"advice":"合成同刻后录建议"}]'),
        ])
    db_session.add(HealthRiskAssessment(user_id=other.id, assessment_date=latest + timedelta(days=1),
                                        risk_level='其他账号的等级'))
    db_session.flush()
    # 合成覆盖索引按等级排列同刻记录，验证减少查询列不会改变选中的那条。
    connection = db_session.connection()
    connection.exec_driver_sql('CREATE INDEX ix_elder_fixture_cover ON health_risk_assessments '
                               '(user_id, risk_level, assessment_date, recommendations, explain)')
    connection.exec_driver_sql('CREATE INDEX ix_elder_fixture_user ON health_risk_assessments (user_id)')
    connection.exec_driver_sql('ANALYZE health_risk_assessments')
    db_session.commit()
    with client.session_transaction() as session:
        session['_user_id'] = str(owner.id)
        session['_fresh'] = True

    # 有实况但当次评分缺失，才会走已存评估等级的后备显示。
    heat = {'risk_score': score, 'risk_level': 'low', 'heat_index': 25, 'night_min': 22, 'consecutive_hot_days': 0}
    monkeypatch.setattr(dashboard_service, 'assess_heat_weather', lambda *args: (heat, '低风险'))
    if not weather_ready:
        monkeypatch.setattr(dashboard_service, 'get_weather_with_cache', lambda location: ({}, False))

    response = client.get('/elder-mode')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    match = re.search(r'class="yl-elder-risk-card".*?<strong>\s*(.*?)\s*</strong>', html, re.S)
    assert match and match.group(1) == expected
    assert ('上次保存的个人评估' in html) == (expected == '合成后备等级')
    assert ('今天的天气分数暂时查不到' in html) == (expected == '合成后备等级')
    assert ('合成既有建议' in html) == (has_record and weather_ready)
    assert all(text not in html for text in ('其他账号的等级', '合成旧建议', '合成同刻后录建议'))


def test_assessment_pages_agree_on_ties_and_only_read_display_fields(
        client, db_session, dashboard_weather, dashboard_queries):
    owner = User(username='reading-owner', password_hash='unused')
    other = User(username='reading-other', password_hash='unused')
    db_session.add_all([owner, other])
    db_session.flush()
    latest = datetime(2026, 1, 2)
    for user, date, label in [
        (owner, latest, '合成首条'), (owner, latest, 'A合成同刻后录'),
        (owner, latest - timedelta(days=1), '合成旧记录'),
        (other, latest + timedelta(days=1), '合成他人记录'),
    ]:
        db_session.add(HealthRiskAssessment(
            user_id=user.id, assessment_date=date, risk_level=label, risk_score=0,
            recommendations=json.dumps([{'advice': label}]),
        ))
    db_session.connection().exec_driver_sql(
        'CREATE INDEX ix_tied_assessment ON health_risk_assessments '
        '(user_id, assessment_date DESC, id DESC)'
    )
    db_session.commit()
    with client.session_transaction() as session:
        session['_user_id'] = str(owner.id)
        session['_fresh'] = True

    for route in ('/elder-mode', '/health-assessment'):
        response = client.get(route)
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert '合成首条' in html
        assert all(label not in html for label in ('合成同刻后录', '合成旧记录', '合成他人记录'))

    _, reads = dashboard_queries
    shared = {'risk_level', 'recommendations', 'explain'}
    assert reads == [shared, shared | {'risk_score', 'assessment_date'}]


def test_guest_dashboard_reads_assessment_only_for_elder_actions(
        app, client, dashboard_weather, dashboard_queries, monkeypatch):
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
    queries, assessment_fields = dashboard_queries
    assert not assessment_fields
    assert not any(' from family_member_profiles ' in query for query in queries)
    days, model = dashboard_weather
    assert days.call_count == model.call_count == 1

    # 体验结束后，下一请求仍须通过游客身份门禁。
    delete_experience(guest_id)
    with app.app_context():
        assert client.get('/dashboard').status_code == 409
    assert days.call_count == model.call_count == 1


@pytest.mark.parametrize('explain, recommendations, expected, absent', [
    ({'actions': ['已存行动', {'title': '行动标题', 'detail': '行动内容'}, '第三条行动', '第四条行动']},
     ['仅后备'], ['已存行动', '行动标题', '行动内容', '第三条行动'], ['仅后备', '第四条行动']),
    ({'actions': '不要逐字显示'}, ['旧版文字', {'description': '说明'}, {'category': '分类'}, '第四条建议'],
     ['旧版文字', '说明', '分类'], ['第四条建议']),
    (['坏块'], [None, {'advice': '首选建议', 'description': '次选建议'}, 45, '旧版提示'],
     ['首选建议', '旧版提示'], ['次选建议']),
    ({'actions': [None, False, {'title': ' ', 'detail': '无标题内容'}, '有效行动']},
     [{'advice': '仅后备'}], ['无标题内容', '有效行动'], ['仅后备']),
    ({}, {'advice': '非数组建议'}, [], ['非数组建议']),
    ({'actions': ['\ud800', {'title': '正常标题', 'detail': '\udfff'}]}, [], ['正常标题'], []),
])
def test_elder_saved_actions_prioritize_explanations_and_read_legacy_rows(
        client, db_session, dashboard_weather, explain, recommendations, expected, absent):
    owner = User(username='action-reader', password_hash='unused')
    db_session.add(owner)
    db_session.flush()
    db_session.add(HealthRiskAssessment(
        user_id=owner.id,
        explain=json.dumps({'explain': explain}),
        recommendations=json.dumps(recommendations),
    ))
    db_session.commit()
    with client.session_transaction() as session:
        session['_user_id'] = str(owner.id)
        session['_fresh'] = True
    response = client.get('/elder-mode')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    action_list = html.split('class="yl-elder-action-list"', 1)[1].split('</section>', 1)[0]
    positions = [action_list.index(label) for label in expected]
    assert positions == sorted(positions)
    assert all(label not in action_list for label in absent)


@pytest.mark.parametrize('covering_index', [False, True], ids=['stock', 'covering-index'])
def test_elder_contact_keeps_the_original_first_owned_profile(
        client, db_session, dashboard_weather, dashboard_queries, covering_index):
    owner = User(username='contact-owner', password_hash='unused')
    other = User(username='contact-other', password_hash='unused')
    db_session.add_all([owner, other])
    db_session.flush()
    for i in range(1, 49):
        db_session.add(FamilyMember(id=i, user_id=other.id if i == 5 else owner.id, name=f'合成成员{i}'))
    db_session.flush()
    # 画像与成员的登记顺序不同，覆盖索引又按合成姓名排列。
    for profile_id, member_id, code in [(4, 1, 'C'), (2, 2, 'B'), (1, 3, 'Z'), (3, 4, 'A'), (0, 5, '外部')]:
        db_session.add(FamilyMemberProfile(id=profile_id, member_id=member_id, contact_prefs=json.dumps({
            'emergency_name': f'{code}合成', 'emergency_phone': f'000-000{member_id}',
        })))
    db_session.flush()
    if covering_index:
        conn = db_session.connection()
        conn.exec_driver_sql('CREATE INDEX ix_contact_fixture_cover ON family_member_profiles (contact_prefs, member_id)')
        conn.exec_driver_sql('ANALYZE')
    db_session.commit()
    # 用旧页面实际取数方式核对当前库的首项，避免擅定业务优先级。
    legacy = FamilyMemberProfile.query.join(FamilyMember).filter(FamilyMember.user_id == owner.id).all()
    contacts = [json.loads(profile.contact_prefs) for profile in legacy]
    expected = contacts[0]
    with client.session_transaction() as session:
        session.update(_user_id=str(owner.id), _fresh=True)
    queries, _ = dashboard_queries
    before = len(queries)
    response = client.get('/elder-mode')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert f'<p>{expected["emergency_name"]}</p>' in html
    assert f'href="tel:{expected["emergency_phone"]}"' in html
    assert all(f'href="tel:{item["emergency_phone"]}"' not in html for item in contacts[1:])
    assert '外部合成' not in html and 'href="tel:000-0005"' not in html
    assert sum(' from family_member_profiles ' in sql for sql in queries[before:]) == 1


@pytest.mark.parametrize(('name', 'phone'), [
    (None, None), ('\udfff', '+00 (000) 00-00'), ('合成短号', '00'),
    ('合成分机', '000.00 ext. 02'), ('合成转接', '（000）00 转分机 02'),
    ('合成电联', '+00-000;ext=02'), ('合成分机代号', '000 x02'), ('合成井号', '000#02'),
    ('合成括号分机', '000（分机号：00）'), ('合成英文分机', '000 (ext. 00)'),
], ids=['none-usable', 'bad-name', 'short', 'extension', 'chinese-extension', 'uri-extension', 'x-extension',
        'hash-extension', 'wrapped-chinese-extension', 'wrapped-english-extension'])
def test_elder_contact_skips_malformed_preferences_without_dialing_another_number(
        client, db_session, dashboard_weather, name, phone):
    owner = User(username='damaged-contact', password_hash='unused')
    db_session.add(owner)
    db_session.flush()
    prefs = [None, '{', 'null', '[]', '"合成坏形状"', '5', 'true', b'\x80']
    for invalid in (None, True, 12, [], ['000-0000'], {'value': '000-0000'}, '  ',
                    '号码待补', '第2次提醒，号码尚未填写', '000 或 001', 'ext. 02', '000\x0000', '000\ud8000',
                    '000----', '000））（', '000(00', '000 (ext. 02', '000（分机号：00）)'):
        prefs.append(json.dumps({'emergency_name': '合成坏记录', 'emergency_phone': invalid}))
    if phone is not None:
        prefs += [
            json.dumps({'emergency_name': name, 'emergency_phone': phone}),
            json.dumps({'emergency_name': '合成下一位', 'emergency_phone': '000-0009'}),
        ]
    for position, stored in enumerate(prefs, 1):
        member = FamilyMember(id=position, user_id=owner.id, name='合成成员')
        db_session.add(member)
        db_session.flush()
        db_session.add(FamilyMemberProfile(id=position, member_id=member.id, contact_prefs=stored))
    db_session.commit()
    with client.session_transaction() as session:
        session.update(_user_id=str(owner.id), _fresh=True)

    response = client.get('/elder-mode')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert '合成坏记录' not in html and '合成下一位' not in html and '000-0009' not in html
    if phone is not None:
        expected_name = '紧急联系人' if name == '\udfff' else name
        assert f'<p>{expected_name}</p>' in html and f'href="tel:{phone}"' in html
    else:
        assert '还没有设置紧急联系人。' in html and 'href="tel:' not in html
