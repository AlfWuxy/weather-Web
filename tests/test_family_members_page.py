# -*- coding: utf-8 -*-
"""家庭成员页面回归测试。"""

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest


def _reference_weather(**changes):
    """合成县级实况。与个人住址无关，空气和天气分别给出时间。"""
    from core.constants import DEFAULT_CITY_LABEL
    from core.time_utils import utcnow
    from services.weather_service import WeatherService

    stamp = utcnow().isoformat()
    return {
        'location': DEFAULT_CITY_LABEL,
        'weather_point_hash': WeatherService().weather_point_hash(DEFAULT_CITY_LABEL),
        'data_source': 'QWeather', 'is_mock': False,
        'observed_at': stamp, 'temperature': 36, 'humidity': 72,
        'air_observed_at': stamp, 'aqi_standard': 'cn-mee', 'air_quality_available': True,
        'aqi': 88, **changes,
    }


def _login_as(client, user_id: int, csrf_token='test-csrf-token'):
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['_csrf_token'] = csrf_token


def _create_user(db_session, username='family_user', role='user'):
    from core.db_models import User

    user = User(username=username, role=role)
    user.set_password('testpass')
    db_session.add(user)
    db_session.commit()
    return user


def test_family_members_page_uses_new_route_and_renders_member_alerts(client, db_session, monkeypatch):
    from core.db_models import FamilyMember, FamilyMemberProfile

    user = _create_user(db_session, username='family_list_user')
    member = FamilyMember(
        user_id=user.id,
        name='母亲',
        relation='母亲',
        age=76,
        gender='女性',
        chronic_diseases=json.dumps(['高血压'], ensure_ascii=False),
    )
    db_session.add(member)
    db_session.flush()
    db_session.add(FamilyMemberProfile(
        member_id=member.id,
        weather_thresholds=json.dumps({'high_temp': 32}, ensure_ascii=False),
        alert_enabled=True,
    ))
    db_session.commit()
    _login_as(client, user.id)

    monkeypatch.setattr(
        'blueprints.health.get_weather_with_cache',
        lambda location: (_reference_weather(), False),
    )

    response = client.get('/family-members')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '/family-members/new' in body
    assert '母亲' in body
    assert '高血压' in body
    assert '都昌' in body
    assert '高温≥32' in body


def test_family_members_page_does_not_trigger_alerts_from_mock_weather(client, db_session, monkeypatch):
    from core.db_models import FamilyMember, FamilyMemberProfile

    user = _create_user(db_session, username='family_mock_weather_user')
    member = FamilyMember(user_id=user.id, name='父亲', relation='父亲', age=75, gender='男性')
    db_session.add(member)
    db_session.flush()
    db_session.add(FamilyMemberProfile(
        member_id=member.id,
        weather_thresholds=json.dumps({'high_temp': 32}, ensure_ascii=False),
        alert_enabled=True,
    ))
    db_session.commit()
    _login_as(client, user.id)

    monkeypatch.setattr(
        'blueprints.health.get_weather_with_cache',
        lambda _location: ({'temperature': 37, 'humidity': 70, 'data_source': 'Demo', 'is_mock': True}, False),
    )

    response = client.get('/family-members')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '天气正在更新' in body
    assert '待核实：高温' in body
    assert '模拟值不会触发通知' not in body
    assert '本次触发' in body
    assert '触发：高温' not in body


@pytest.mark.parametrize('enabled,thresholds,changes,visible,hidden', [
    (True, {'high_temp': 32, 'high_humidity': 65, 'high_aqi': 150},
     {'humidity': None, 'aqi': 300, 'air_observed_at': None},
     ['触发：高温≥32°C', '待核实：高湿度、AQI'], ['未触发', 'AQI≥', '300.0', 'None%']),
    (True, {'low_temp': 0, 'high_humidity': 0, 'high_aqi': 0},
     {'temperature': 0, 'humidity': 0, 'aqi': 0},
     ['触发：低温≤0°C、高湿度≥0%、AQI≥0'], ['待核实：低温', '待核实：高湿度', '待核实：AQI', '待核实：阈值设置', '未触发']),
    (True, {'low_temp': 5, 'high_aqi': 90}, {'temperature': None, 'aqi': 91},
     ['触发：AQI≥90', '待核实：低温'], ['未触发', '低温≤']),
    (True, {'high_temp': 30}, {'weather_point_hash': 'f' * 64},
     ['待核实：高温'], ['未触发', '触发：高温', '36.0°C']),
    (True, {'high_aqi': 10}, {'aqi_standard': 'cn-mee-1h'},
     ['待核实：AQI'], ['未触发', '触发：AQI', '88.0']),
    (True, {'high_temp': 37}, {'humidity': None},
     ['本次核对的阈值均未触发'], ['触发：高温', 'None%']),
    (False, {'high_temp': 32}, {},
     ['天气提醒已暂停'], ['未触发', '触发：高温']),
    (True, {}, {}, ['尚未设置天气阈值'], ['未触发']),
    (True, ['high_temp'], {}, ['待核实：阈值设置'], ['未触发']),
    (True, {'high_temp': True, 'high_humidity': 71}, {},
     ['触发：高湿度≥71%', '待核实：阈值设置'], ['未触发', '高温≥']),
    (True, {'low_temp': 38, 'high_temp': 20}, {},
     ['待核实：阈值设置'], ['未触发', '低温≤', '高温≥']),
])
def test_member_list_and_detail_share_qualified_alerts(
        client, db_session, monkeypatch, enabled, thresholds, changes, visible, hidden):
    from core.constants import DEFAULT_CITY_LABEL
    from core.db_models import FamilyMember, FamilyMemberProfile

    user = _create_user(db_session)
    user.community = '合成社区'
    member = FamilyMember(user_id=user.id, name='测试成员', age=76)
    db_session.add(member)
    db_session.flush()
    db_session.add(FamilyMemberProfile(
        member_id=member.id, alert_enabled=enabled, weather_thresholds=json.dumps(thresholds)
    ))
    db_session.commit()
    _login_as(client, user.id)
    queries = []

    def fetch(location):
        queries.append(location)
        return _reference_weather(**changes), True

    monkeypatch.setattr('blueprints.health.get_weather_with_cache', fetch)
    for path in ('/family-members', f'/family-members/{member.id}'):
        page = client.get(path)
        assert page.status_code == 200
        body = page.get_data(as_text=True)
        for expected in visible:
            assert expected in body
        for absent in hidden:
            assert absent not in body
    assert queries == [DEFAULT_CITY_LABEL, DEFAULT_CITY_LABEL]
    assert user.community == '合成社区'
    if changes.get('humidity') == 0:
        assert '气温 0.0°C' in body and '湿度 0.0%' in body and 'AQI 0.0' in body
    if changes.get('aqi') == 300:
        assert '湿度 待核实' in body and 'AQI 待核实' in body


def test_member_threshold_clocks_and_legacy_list_interface(app):
    from core.health_profiles import member_weather_triggered
    from core.time_utils import utcnow

    profile = SimpleNamespace(
        alert_enabled=True, weather_thresholds=json.dumps({'high_temp': 36, 'high_humidity': 72, 'high_aqi': 88})
    )
    stale = (utcnow() - timedelta(hours=3)).isoformat()
    future = (utcnow() + timedelta(hours=1)).isoformat()
    for stamp in (None, stale, future, '时间待核实'):
        assert member_weather_triggered(profile, _reference_weather(observed_at=stamp)) == ['AQI≥88']
        weather = SimpleNamespace(**_reference_weather(air_observed_at=stamp))
        assert member_weather_triggered(profile, weather) == ['高温≥36°C', '高湿度≥72%']
    for changes in ({'is_mock': True}, {'is_stale': True}, {'source': 'Open-Meteo'}):
        assert member_weather_triggered(profile, _reference_weather(**changes)) == []
    profile.alert_enabled = False
    assert member_weather_triggered(profile, _reference_weather()) == []
    profile.alert_enabled = None
    assert member_weather_triggered(profile, _reference_weather()) == []


def test_family_weather_is_fetched_once_per_page_and_counts_people(client, db_session, monkeypatch):
    from core.db_models import FamilyMember, FamilyMemberProfile

    user = _create_user(db_session)
    for index, (enabled, thresholds) in enumerate([
        (True, {'high_temp': 32, 'high_humidity': 70, 'high_aqi': 50}),
        (True, {'high_aqi': 50}), (True, {'low_temp': 5}), (False, {'high_temp': 25}), (True, {}),
    ]):
        member = FamilyMember(user_id=user.id, name=f'测试成员{index}', age=76)
        db_session.add(member)
        db_session.flush()
        db_session.add(FamilyMemberProfile(
            member_id=member.id, alert_enabled=enabled, weather_thresholds=json.dumps(thresholds)
        ))
    db_session.commit()
    _login_as(client, user.id)
    calls = []

    def fetch(location):
        calls.append(location)
        if len(calls) == 1:
            return _reference_weather(air_quality_available=False), False
        raise TimeoutError()

    monkeypatch.setattr('blueprints.health.get_weather_with_cache', fetch)
    page = client.get('/family-members')
    assert page.status_code == 200 and len(calls) == 1
    body = page.get_data(as_text=True)
    assert '触发：高温≥32°C、高湿度≥70%' in body and '另有 1 人待核实' in body
    assert '本次核对的阈值均未触发' in body
    assert '天气提醒已暂停' in body and '尚未设置天气阈值' in body
    assert 'AQI≥' not in body and '高温≥25' not in body
    page = client.get('/family-members')
    assert page.status_code == 200 and len(calls) == 2
    body = page.get_data(as_text=True)
    assert '天气正在更新' in body and '另有 3 人待核实' in body
    assert '未触发' not in body and '触发：高温' not in body


def test_family_member_new_page_supports_post_create(client, db_session):
    from core.db_models import FamilyMember, FamilyMemberProfile

    user = _create_user(db_session, username='family_create_user')
    _login_as(client, user.id)

    response = client.post(
        '/family-members/new',
        data={
            'name': '父亲',
            'relation': '父亲',
            'age': '73',
            'gender': '男性',
            'chronic_diseases': ['糖尿病'],
            'csrf_token': 'test-csrf-token',
        },
        follow_redirects=True,
    )

    assert response.status_code == 200
    member = FamilyMember.query.filter_by(user_id=user.id, name='父亲').first()
    assert member is not None
    assert FamilyMemberProfile.query.filter_by(member_id=member.id).first() is not None
    assert '家庭成员已添加' in response.get_data(as_text=True)


def test_family_member_edit_zero_redirects_to_new_page(client, db_session):
    user = _create_user(db_session, username='family_redirect_user')
    _login_as(client, user.id)

    response = client.get('/family-members/0/edit', follow_redirects=False)

    assert response.status_code == 302
    assert response.headers['Location'].endswith('/family-members/new')


def test_family_member_edit_prefills_existing_chronic_diseases(client, db_session):
    from core.db_models import FamilyMember

    user = _create_user(db_session, username='family_edit_user')
    member = FamilyMember(
        user_id=user.id,
        name='外婆',
        relation='外婆',
        age=82,
        gender='女性',
        chronic_diseases=json.dumps(['高血压'], ensure_ascii=False),
    )
    db_session.add(member)
    db_session.commit()
    _login_as(client, user.id)

    response = client.get(f'/family-members/{member.id}/edit')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '编辑家庭成员' in body
    marker = 'value="高血压"'
    assert marker in body
    snippet_start = body.index(marker)
    snippet = body[max(0, snippet_start - 80): snippet_start + 120]
    assert 'checked' in snippet


def test_incomplete_profile_and_subscription_do_not_become_health_facts():
    from core.health_profiles import compute_member_risk

    member = SimpleNamespace(age=None, chronic_diseases=None)
    empty = compute_member_risk(member, None)
    assert (empty['level'], empty['minimum'], empty['maximum'], empty['score']) == ('unknown', 15, 95, None)
    member.age = 72
    member.chronic_diseases = json.dumps(['高血压', '高血压'])
    profile = SimpleNamespace(risk_tags=None, weather_thresholds=None, metrics=None)
    result = compute_member_risk(member, profile)
    assert (result['level'], result['minimum'], result['maximum']) == ('medium', 48, 68)
    profile.weather_thresholds = json.dumps({'high_temp': 28, 'low_temp': 10})
    profile.metrics = json.dumps({'blood_sugar': 200, 'heart_rate': 102})
    assert compute_member_risk(member, profile) == result
    profile.risk_tags = json.dumps(['户外劳动者'])
    assert compute_member_risk(member, profile)['score'] == 53
    for invalid in (None, '[]', '{}', 'null', '["未知"]', '[["高血压"]]'):
        member.chronic_diseases = invalid
        assert compute_member_risk(member, profile)['level'] == 'unknown'
