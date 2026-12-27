# -*- coding: utf-8 -*-
"""照护与社区 Web 链真实天气 fail-closed 回归测试。"""
import json
from unittest.mock import Mock, call

import pytest

from core.db_models import Community, DailyStatus, Pair, User
from core.security import hash_short_code
from core.time_utils import today_local, utcnow
from services import care_guidance
from services.user import caregiver_service


MOCK_WEATHER = {
    'temperature': 37.0,
    'temperature_max': 39.0,
    'temperature_min': 29.0,
    'humidity': 70.0,
    'data_source': 'Demo',
    'is_mock': True,
    'is_demo': True,
}

REAL_WEATHER = {
    'temperature': 37.0,
    'temperature_max': 39.0,
    'temperature_min': 29.0,
    'humidity': 70.0,
    'data_source': 'QWeather',
    'is_mock': False,
    'observed_at': utcnow().isoformat(),
}


WAITING_CARD = {
    'weather_available': False, 'risk_label': '天气更新中', 'heat_result': {},
    'alert_kind': None, 'alert_label': '天气待更新', 'temperature_max': None, 'temperature_min': None,
}


def _login_as(client, user_id, csrf_token='test-csrf-token'):
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['_csrf_token'] = csrf_token


def _create_user(db_session, username, role, community='都昌'):
    user = User(username=username, role=role, community=community,
                authorized_community=community if role == 'community' else None)
    user.set_password('weather-guard-test-password')
    db_session.add(user)
    db_session.commit()
    return user


def _create_pair(db_session, user_id, short_code='31415926'):
    pair = Pair(
        caregiver_id=user_id,
        community_code='都昌',
        location_query='都昌',
        elder_code=f'elder-{short_code}',
        short_code=short_code,
        short_code_hash=hash_short_code(short_code),
        status='active',
        created_at=utcnow(),
        last_active_at=utcnow(),
    )
    db_session.add(pair)
    db_session.commit()
    return pair


def _patch_caregiver_location(monkeypatch):
    monkeypatch.setattr(
        'services.user.caregiver_service.resolve_location',
        lambda _label: {
            'location_code': '101240201',
            'display_name': '都昌',
        },
    )


def test_heat_weather_guard_rejects_mock_and_missing_critical_fields():
    """mock 与缺少任一热风险关键字段的天气都不可进入计算。"""
    from services.care_guidance import heat_weather_available

    assert heat_weather_available(REAL_WEATHER)
    assert not heat_weather_available(MOCK_WEATHER)
    for field in ('temperature', 'temperature_max', 'temperature_min', 'humidity'):
        incomplete = dict(REAL_WEATHER)
        incomplete.pop(field)
        assert not heat_weather_available(incomplete)
        for invalid in (float('nan'), float('inf'), 'bad'):
            assert not heat_weather_available({**REAL_WEATHER, field: invalid})


def test_caregiver_dashboard_does_not_calculate_mock_weather(
    client,
    db_session,
    monkeypatch,
):
    """照护工作台遇到 mock 时只显示等待状态和中性行动链接说明。"""
    user = _create_user(db_session, 'caregiver_mock_guard', 'caregiver')
    _create_pair(db_session, user.id)
    _login_as(client, user.id)
    _patch_caregiver_location(monkeypatch)
    fetch = Mock(return_value=(dict(MOCK_WEATHER), False))
    monkeypatch.setattr(care_guidance, 'get_weather_with_cache', fetch)
    monkeypatch.setattr(
        'services.care_guidance.HeatActionService.calculate_heat_risk',
        lambda *_args, **_kwargs: pytest.fail('mock 天气不应进入热风险计算'),
    )

    response = client.get('/caregiver')

    assert response.status_code == 200
    fetch.assert_called_once_with('101240201')
    body = response.get_data(as_text=True)
    assert '天气更新中' in body
    assert '风险等级暂不显示' in body
    assert '请另查当地的天气和预警' in body
    assert '复制短码和说明' in body
    assert 'data-weather-text=' not in body
    assert '热风险：极高' not in body
    assert '高温（39°C）' not in body
    assert DailyStatus.query.count() == 0


def test_caregiver_action_log_keeps_risk_null_when_weather_is_mock(
    client,
    db_session,
    monkeypatch,
):
    """照护行动仍可记录，mock 天气不能写入 DailyStatus.risk_level。"""
    user = _create_user(db_session, 'caregiver_action_guard', 'caregiver')
    pair = _create_pair(db_session, user.id, short_code='27182818')
    _login_as(client, user.id)
    fetch = Mock(return_value=(dict(MOCK_WEATHER), False))
    monkeypatch.setattr(care_guidance, 'get_weather_with_cache', fetch)
    monkeypatch.setattr(
        'services.care_guidance.get_consecutive_hot_days',
        lambda *_args, **_kwargs: pytest.fail('mock 天气不应读取连续高温天数'),
    )

    response = client.post(
        f'/caregiver/pair/{pair.id}/action-log',
        data={
            'csrf_token': 'test-csrf-token',
            'caregiver_actions': 'remind',
            'caregiver_note': '已电话确认',
        },
        follow_redirects=False,
    )

    assert response.status_code == 302
    fetch.assert_called_once_with('都昌')
    status = DailyStatus.query.filter_by(
        pair_id=pair.id,
        status_date=today_local(),
    ).one()
    assert status.risk_level is None
    assert json.loads(status.caregiver_actions) == ['remind']
    assert status.caregiver_note == '已电话确认'


def test_community_pages_do_not_generate_mock_risk_messages(
    client,
    db_session,
    monkeypatch,
):
    """社区工作台、微信模板和传播包遇到 mock 时均停止风险文案。"""
    user = _create_user(db_session, 'community_mock_guard', 'community')
    db_session.add(Community(name='都昌', population=800, elderly_ratio=0.35))
    db_session.commit()
    _login_as(client, user.id)
    monkeypatch.setattr(
        'services.care_guidance.get_weather_with_cache',
        lambda _location: (dict(MOCK_WEATHER), False),
    )
    monkeypatch.setattr(
        'services.care_guidance.HeatActionService.calculate_heat_risk',
        lambda *_args, **_kwargs: pytest.fail('mock 天气不应进入社区热风险计算'),
    )

    dashboard = client.get('/community')
    wechat = client.get('/community/都昌/wechat')
    announce = client.get('/community/announce?community=都昌')

    assert dashboard.status_code == 200
    dashboard_body = dashboard.get_data(as_text=True)
    assert '天气更新中' in dashboard_body
    assert '风险等级和转发内容暂缓更新' in dashboard_body
    assert 'd-flex flex-wrap gap-2 community-card-actions' in dashboard_body
    assert 'id="groupMessage-1"' not in dashboard_body
    assert 'class="btn btn-outline-primary btn-sm copy-community"' not in dashboard_body

    assert wechat.status_code == 200
    wechat_body = wechat.get_data(as_text=True)
    assert '天气更新中' in wechat_body
    assert '可转发提醒暂缓更新' in wechat_body
    assert 'id="wechatMessage"' not in wechat_body
    assert '今日热风险：极高' not in wechat_body

    assert announce.status_code == 200
    announce_body = announce.get_data(as_text=True)
    assert '状态：天气更新中' in announce_body
    assert 'class="btn btn-primary mt-3 copy-message"' not in announce_body
    assert '今日热风险：极高' not in announce_body
    assert DailyStatus.query.count() == 0


def test_real_qweather_still_generates_caregiver_and_community_risk(
    client,
    db_session,
    monkeypatch,
):
    """字段完整的真实 QWeather 仍应走现有计算与风险文案链。"""
    user = _create_user(db_session, 'real_weather_admin', 'admin')
    _create_pair(db_session, user.id, short_code='16180339')
    db_session.add(Community(name='都昌', population=800, elderly_ratio=0.35))
    db_session.commit()
    _login_as(client, user.id)
    _patch_caregiver_location(monkeypatch)
    monkeypatch.setattr(
        'services.care_guidance.get_weather_with_cache',
        lambda _location: (dict(REAL_WEATHER), False),
    )
    monkeypatch.setattr(
        'services.care_guidance.get_consecutive_hot_days',
        lambda *_args, **_kwargs: 0,
    )

    caregiver = client.get('/caregiver')
    community = client.get('/community')

    assert caregiver.status_code == 200
    caregiver_body = caregiver.get_data(as_text=True)
    assert '热风险：极高' in caregiver_body
    assert 'data-weather-text=' in caregiver_body
    assert '这份天气有效到北京时间' in caregiver_body
    assert '天气更新中' not in caregiver_body

    assert community.status_code == 200
    community_body = community.get_data(as_text=True)
    assert 'id="groupMessage-1"' in community_body
    assert '今日热风险：极高' in community_body
    assert '天气更新中' not in community_body


@pytest.mark.parametrize('url', ['/pairs', '/caregiver'])
def test_caregiver_computes_weather_once_per_resolved_location(client, db_session, monkeypatch, url):
    from core.db_models import PairActionToken

    owner = _create_user(db_session, 'many-pairs', 'caregiver')
    for suffix, label in enumerate(['甲', '甲', '别名', '乙']):
        pair = _create_pair(db_session, owner.id, f'9032000{suffix}')
        pair.location_query = label
    db_session.commit()
    _login_as(client, owner.id)
    monkeypatch.setattr(caregiver_service, 'resolve_location', lambda label: {
        'location_code': 'code-b' if label == '乙' else 'code-a', 'display_name': label,
    })
    fetch = Mock(return_value=(dict(REAL_WEATHER), True))
    assess = Mock(wraps=care_guidance.assess_heat_weather)
    monkeypatch.setattr(care_guidance, 'get_weather_with_cache', fetch)
    monkeypatch.setattr(care_guidance, 'assess_heat_weather', assess)
    assert client.get(url).status_code == 200
    for operation in (fetch, assess):
        assert sorted(invocation.args[0] for invocation in operation.call_args_list) == ['code-a', 'code-b']
    assert len({token.pair_id for token in PairActionToken.query.all()}) == 4


@pytest.mark.parametrize('entry', ['shared', 'card'])
def test_assessment_failure_returns_waiting_and_logs_only_type(monkeypatch, caplog, entry):
    location = 'synthetic-care-location-71'
    weather = {**REAL_WEATHER, 'weather_condition': 'synthetic-care-condition-72'}
    error = RuntimeError('synthetic-care-assessment-73')
    error.__cause__ = ValueError(weather['weather_condition'])
    fetch = Mock(return_value=(weather, False))
    monkeypatch.setattr(care_guidance, 'get_weather_with_cache', fetch)
    hot_days = Mock(side_effect=error)
    monkeypatch.setattr(care_guidance, 'get_consecutive_hot_days', hot_days)

    if entry == 'card':
        assert caregiver_service._location_card_weather(location) == WAITING_CARD
    else:
        assert care_guidance.load_heat_risk(location) == (weather, None, None)
    fetch.assert_called_once_with(location)
    hot_days.assert_called_once_with(location, target_date=None, today_max=weather['temperature_max'])
    for private in (location, str(error), weather['weather_condition']):
        assert private not in caplog.text
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ('WARNING', '真实天气热风险计算失败，异常类型=RuntimeError'),
    ]
    assert not (caplog.records[0].exc_info or caplog.records[0].exc_text or caplog.records[0].stack_info)


def test_card_waits_on_cache_failure_and_shared_loader_propagates(monkeypatch, caplog):
    location = 'synthetic-care-location-74'
    error = OSError('synthetic-care-cache-75')
    fetch = Mock(side_effect=error)
    monkeypatch.setattr(care_guidance, 'get_weather_with_cache', fetch)

    assert caregiver_service._location_card_weather('') == WAITING_CARD
    fetch.assert_not_called()
    with pytest.raises(OSError) as raised:
        care_guidance.load_heat_risk(location)
    assert raised.value is error and not caplog.records
    assert caregiver_service._location_card_weather(location) == WAITING_CARD
    assert fetch.call_args_list == [call(location), call(location)]
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ('WARNING', '加载天气缓存失败，异常类型=OSError'),
    ]
    assert location not in caplog.text and str(error) not in caplog.text
    assert not (caplog.records[0].exc_info or caplog.records[0].exc_text or caplog.records[0].stack_info)


@pytest.mark.parametrize('load', [care_guidance.load_heat_risk, caregiver_service._location_card_weather],
                         ids=['shared', 'card'])
def test_weather_validator_exception_propagates_from_both_entries(monkeypatch, caplog, load):
    weather = dict(REAL_WEATHER)
    error = ValueError('synthetic-care-validator-76')
    fetch = Mock(return_value=(weather, False))
    validate = Mock(side_effect=error)
    assess = Mock()
    monkeypatch.setattr(care_guidance, 'get_weather_with_cache', fetch)
    monkeypatch.setattr(care_guidance, 'is_qweather_online_weather', validate)
    monkeypatch.setattr(care_guidance, 'assess_heat_weather', assess)

    with pytest.raises(ValueError) as raised:
        load('synthetic-care-location-77')
    assert raised.value is error
    fetch.assert_called_once_with('synthetic-care-location-77')
    validate.assert_called_once_with(weather)
    assess.assert_not_called()
    assert not caplog.records
