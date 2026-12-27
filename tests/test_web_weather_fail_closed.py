# -*- coding: utf-8 -*-
"""照护与社区 Web 链真实天气 fail-closed 回归测试。"""
import json

import pytest

from core.db_models import Community, DailyStatus, Pair, User
from core.security import hash_short_code
from core.time_utils import today_local, utcnow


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
    'pressure': 1002.0,
    'weather_condition': '晴',
    'wind_speed': 1.5,
    'observed_at': utcnow().isoformat(),
    'quality_version': 1,
    'data_source': 'QWeather',
    'is_mock': False,
}


def _login_as(client, user_id, csrf_token='test-csrf-token'):
    with client.session_transaction() as session:
        session['_user_id'] = f'{user_id}:1'
        session['_fresh'] = True
        session['_csrf_token'] = csrf_token


def _create_user(db_session, username, role, community='都昌'):
    user = User(username=username, role=role, community=community)
    user.set_password('weather-guard-test-password')
    db_session.add(user)
    db_session.commit()
    return user


def _create_pair(db_session, user_id, short_code='90909091'):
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


def _patch_caregiver_location(monkeypatch, owner_id):
    def resolve_for_owner(_label, *, user_id):
        assert user_id == owner_id
        return {'location_code': '101240201', 'display_name': '都昌'}

    monkeypatch.setattr('services.user.caregiver_service.resolve_location', resolve_for_owner)


def test_heat_weather_guard_rejects_mock_and_missing_critical_fields():
    """mock 与缺少任一热风险关键字段的天气都不可进入计算。"""
    from services.user.caregiver_service import _heat_weather_available as caregiver_ready
    from services.user.community_service import _heat_weather_available as community_ready

    assert caregiver_ready(REAL_WEATHER) is True
    assert community_ready(REAL_WEATHER) is True
    assert caregiver_ready(MOCK_WEATHER) is False
    assert community_ready(MOCK_WEATHER) is False

    for missing_field in ('temperature', 'temperature_max', 'temperature_min', 'humidity'):
        incomplete = dict(REAL_WEATHER)
        incomplete.pop(missing_field)
        assert caregiver_ready(incomplete) is False
        assert community_ready(incomplete) is False


def test_caregiver_dashboard_does_not_calculate_mock_weather(
    client,
    db_session,
    monkeypatch,
):
    """照护工作台遇到 mock 时只显示等待状态和中性行动链接说明。"""
    user = _create_user(db_session, 'caregiver_mock_guard', 'caregiver')
    pair = _create_pair(db_session, user.id)
    _login_as(client, user.id)
    _patch_caregiver_location(monkeypatch, user.id)
    monkeypatch.setattr(
        'services.user.caregiver_service.get_weather_with_cache',
        lambda _location: (dict(MOCK_WEATHER), False),
    )
    monkeypatch.setattr(
        'services.user.caregiver_service.HeatActionService.calculate_heat_risk',
        lambda *_args, **_kwargs: pytest.fail('mock 天气不应进入热风险计算'),
    )

    response = client.get('/pairs')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '天气更新中' in body
    assert '风险等级暂不显示' in body
    assert '请另查当地的天气和预警' in body
    assert '复制短码和说明' in body
    assert 'data-weather-text=' not in body
    assert '高温风险等级：极高' not in body
    assert '站内高温提醒（39°C）' not in body
    assert DailyStatus.query.filter_by(pair_id=pair.id).count() == 0


def test_caregiver_action_log_keeps_risk_null_when_weather_is_mock(
    client,
    db_session,
    monkeypatch,
):
    """照护行动仍可记录，mock 天气不能写入 DailyStatus.risk_level。"""
    user = _create_user(db_session, 'caregiver_action_guard', 'caregiver')
    pair = _create_pair(db_session, user.id, short_code='27182818')
    _login_as(client, user.id)
    monkeypatch.setattr(
        'services.user.caregiver_service.get_bootstrap_payload',
        lambda: {
            'snapshot_id': 'mock-snapshot',
            'available': True,
            'stale': False,
            'current': dict(MOCK_WEATHER),
            'risk': {'available': True, 'level': '极高'},
        },
    )

    response = client.post(
        f'/caregiver/pair/{pair.id}/action-log',
        data={
            'csrf_token': 'test-csrf-token',
            'caregiver_actions': 'remind',
        },
        follow_redirects=False,
    )

    assert response.status_code == 302
    status = DailyStatus.query.filter_by(
        pair_id=pair.id,
        status_date=today_local(),
    ).one()
    assert status.risk_level is None
    assert json.loads(status.caregiver_actions) == ['remind']
    assert status.caregiver_note is None


def test_daily_risk_snapshot_requires_fresh_real_snapshot(monkeypatch):
    """日度风险必须来自带 ID 的新鲜真实县级快照。"""
    from services.user import caregiver_service

    valid = {
        'snapshot_id': 'fresh-real-snapshot',
        'available': True,
        'stale': False,
        'current': dict(REAL_WEATHER),
        'risk': {'available': True, 'level': '高风险'},
    }
    invalid_payloads = [
        {**valid, 'snapshot_id': None},
        {**valid, 'available': False},
        {**valid, 'stale': True},
        {**valid, 'current': dict(MOCK_WEATHER)},
        {**valid, 'current': {**REAL_WEATHER, 'is_demo': True}},
        {**valid, 'risk': {'available': False, 'level': '高风险'}},
        {**valid, 'risk': {'available': True, 'level': '未知'}},
    ]

    for payload in invalid_payloads:
        monkeypatch.setattr(
            caregiver_service,
            'get_bootstrap_payload',
            lambda payload=payload: payload,
        )
        assert caregiver_service._load_daily_risk_snapshot() is None

    monkeypatch.setattr(
        caregiver_service,
        'get_bootstrap_payload',
        lambda: valid,
    )
    assert caregiver_service._load_daily_risk_snapshot() == {
        'snapshot_id': 'fresh-real-snapshot',
        'risk_level': '高风险',
    }


def test_caregiver_action_log_updates_daily_peak_without_downgrade(
    client,
    db_session,
    monkeypatch,
):
    """照护端每次写入都观察共享快照，日度峰值只允许升高。"""
    from services.user import caregiver_service

    user = _create_user(db_session, 'caregiver_peak_guard', 'caregiver')
    pair = _create_pair(db_session, user.id, short_code='16180339')
    db_session.add(DailyStatus(
        pair_id=pair.id,
        status_date=today_local(),
        community_code=pair.community_code,
        risk_level='低风险',
    ))
    db_session.commit()
    _login_as(client, user.id)

    snapshot = {
        'snapshot_id': 'peak-snapshot-high',
        'available': True,
        'stale': False,
        'current': dict(REAL_WEATHER),
        'risk': {'available': True, 'level': '高风险'},
    }
    monkeypatch.setattr(
        caregiver_service,
        'get_bootstrap_payload',
        lambda: snapshot,
    )

    first = client.post(
        f'/caregiver/pair/{pair.id}/action-log',
        data={
            'csrf_token': 'test-csrf-token',
            'caregiver_actions': 'remind',
        },
        follow_redirects=False,
    )
    assert first.status_code == 302
    db_session.expire_all()
    status = DailyStatus.query.filter_by(
        pair_id=pair.id,
        status_date=today_local(),
    ).one()
    assert status.risk_level == '高风险'

    snapshot['snapshot_id'] = 'peak-snapshot-low'
    snapshot['risk'] = {'available': True, 'level': '低风险'}
    second = client.post(
        f'/caregiver/pair/{pair.id}/action-log',
        data={
            'csrf_token': 'test-csrf-token',
            'caregiver_actions': 'remind',
        },
        follow_redirects=False,
    )
    assert second.status_code == 302
    db_session.expire_all()
    status = DailyStatus.query.filter_by(
        pair_id=pair.id,
        status_date=today_local(),
    ).one()
    assert status.risk_level == '高风险'


def test_elder_action_labels_cover_current_plans_and_hide_unknown_values():
    """老人自报项只映射固定中文标题，未知原始值不进入页面。"""
    from services.user.caregiver_service import _build_elder_action_labels

    action_ids = [
        'drink_water',
        'avoid_noon',
        'cool_rest',
        'keep_warm',
        'avoid_fall',
        'safe_heating',
        'check_weather',
        'carry_water',
        'contact_family',
        'sensitive_unknown_value',
    ]

    labels = _build_elder_action_labels(json.dumps(action_ids, ensure_ascii=False))

    assert labels == [
        '少量多次喝水',
        '避开中午外出',
        '到凉快处休息',
        '及时添衣保暖',
        '减少湿滑路面外出',
        '安全使用取暖设备',
        '出门前看天气',
        '随身带水',
        '和家人报个平安',
        '其他自护行动（旧版本记录）',
    ]
    assert 'sensitive_unknown_value' not in labels


def test_caregiver_detail_separates_elder_self_report_from_caregiver_form(
    client,
    db_session,
):
    """老人自报行动单独展示，且绝不成为照护人表单选项。"""
    user = _create_user(db_session, 'caregiver_elder_action_view', 'caregiver')
    pair = _create_pair(db_session, user.id, short_code='27182819')
    db_session.add(DailyStatus(
        pair_id=pair.id,
        status_date=today_local(),
        community_code='都昌',
        confirmed_at=utcnow(),
        actions_done_count=2,
        elder_actions=json.dumps(
            ['drink_water', 'sensitive_unknown_value'],
            ensure_ascii=False,
        ),
        caregiver_actions=json.dumps(['remind'], ensure_ascii=False),
        caregiver_note='已电话提醒',
    ))
    db_session.commit()
    _login_as(client, user.id)

    response = client.get(f'/caregiver/pair/{pair.id}')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '家人勾选做过的事' in body
    assert '少量多次喝水' in body
    assert '其他自护行动（旧版本记录）' in body
    assert 'sensitive_unknown_value' not in body
    assert '家属今天做了什么' in body
    assert '已电话提醒' not in body
    assert 'name="caregiver_actions" value="remind"' in body
    assert 'name="caregiver_actions" value="drink_water"' not in body


def test_community_pages_do_not_generate_mock_risk_messages(
    client,
    db_session,
    monkeypatch,
):
    """社区工作台、微信模板和传播包遇到 mock 时均停止风险文案。"""
    user = _create_user(db_session, 'community_mock_guard', 'community')
    user.authorized_community = '都昌'
    db_session.add(Community(name='都昌', population=800, elderly_ratio=0.35))
    db_session.commit()
    _login_as(client, user.id)
    monkeypatch.setattr(
        'services.user.community_service.get_weather_with_cache',
        lambda _location: (dict(MOCK_WEATHER), False),
    )
    monkeypatch.setattr(
        'services.user.community_service.HeatActionService.calculate_heat_risk',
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
    assert 'data-copy-target="groupMessage-1"' not in dashboard_body

    assert wechat.status_code == 200
    wechat_body = wechat.get_data(as_text=True)
    assert '天气更新中' in wechat_body
    assert '可转发提醒暂缓更新' in wechat_body
    assert 'id="wechatMessage"' not in wechat_body
    assert '今天的风险等级：极高' not in wechat_body

    assert announce.status_code == 200
    announce_body = announce.get_data(as_text=True)
    assert '状态：天气更新中' in announce_body
    assert 'data-copy-target="announce' not in announce_body
    assert '今天的风险等级：极高' not in announce_body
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
    _patch_caregiver_location(monkeypatch, user.id)
    monkeypatch.setattr(
        'services.user.caregiver_service.get_weather_with_cache',
        lambda _location: (dict(REAL_WEATHER), False),
    )
    monkeypatch.setattr(
        'services.user.community_service.get_weather_with_cache',
        lambda _location: (dict(REAL_WEATHER), False),
    )
    monkeypatch.setattr(
        'services.user.caregiver_service.get_consecutive_hot_days',
        lambda *_args, **_kwargs: 0,
    )
    monkeypatch.setattr(
        'services.user.community_service.get_consecutive_hot_days',
        lambda *_args, **_kwargs: 0,
    )

    caregiver = client.get('/pairs')
    community = client.get('/community')

    assert caregiver.status_code == 200
    caregiver_body = caregiver.get_data(as_text=True)
    assert '高温风险等级：极高' in caregiver_body
    assert 'data-weather-text=' in caregiver_body
    assert '这份天气有效到北京时间' in caregiver_body
    assert '天气更新中' not in caregiver_body

    assert community.status_code == 200
    community_body = community.get_data(as_text=True)
    assert 'id="groupMessage-1"' in community_body
    assert '今天的风险等级：极高' in community_body
    assert '天气更新中' not in community_body


@pytest.mark.parametrize('bad_level', ['unknown', None, [], True])
def test_unknown_heat_level_hides_family_and_dashboard_guidance(
    client, db_session, monkeypatch, bad_level,
):
    """异常等级不会产生低风险清单、温度提醒或默认的固定健康建议。"""
    from services import public_service
    from services.user import _common, caregiver_service, dashboard_service

    user = _create_user(db_session, 'caregiver_unknown_level', 'caregiver')
    _create_pair(db_session, user.id)
    _login_as(client, user.id)
    _patch_caregiver_location(monkeypatch, user.id)
    for service in (caregiver_service, dashboard_service):
        monkeypatch.setattr(service, 'get_weather_with_cache', lambda *a, **kw: (dict(REAL_WEATHER), True))
        monkeypatch.setattr(service, 'get_consecutive_hot_days', lambda *a, **kw: 1)
    monkeypatch.setattr(
        dashboard_service, 'get_qweather_forecast_with_cache',
        lambda *a, **kw: ([], True, {'error': 'qweather_unavailable'}),
    )
    monkeypatch.setattr(
        caregiver_service.HeatActionService, 'calculate_heat_risk',
        lambda *a, **kw: {'risk_level': bad_level, 'risk_score': 0},
    )

    assert caregiver_service._load_heat_risk('都昌')[1:] == (None, None)
    assert _common._action_plan(bad_level) == public_service._action_plan(bad_level) == []
    caregiver = client.get('/pairs')
    assert caregiver.status_code == 200
    body = caregiver.get_data(as_text=True)
    assert '天气更新中' in body and '风险等级暂不显示' in body
    assert '高温风险等级：低风险' not in body and 'data-weather-text=' not in body
    assert '站内高温提醒（39°C）' not in body
    dashboard = client.get('/dashboard')
    assert dashboard.status_code == 200
    dashboard_body = dashboard.get_data(as_text=True)
    assert '高温风险等级更新中' in dashboard_body
    assert '今天的高温风险较低' not in dashboard_body
    assert '按需备水和喝水' not in dashboard_body
    assert '建议 1.5L' not in dashboard_body and '别漏降压药' not in dashboard_body
    elder = client.get('/elder-mode')
    assert elder.status_code == 200
    elder_body = elder.get_data(as_text=True)
    assert '高温风险等级更新中' in elder_body
    assert '高温风险较低' not in elder_body and '身边放一杯水' not in elder_body
    assert DailyStatus.query.count() == 0


def test_missing_risk_has_a_gap_not_zero_in_family_charts(client, db_session):
    """同一家庭在老人页和家属页看到相同的空白日期和四级趋势。"""
    from datetime import timedelta

    from core.time_utils import today_local
    from services import public_service
    from services.user import _helpers

    user = _create_user(db_session, 'caregiver_missing_chart', 'caregiver')
    pair = _create_pair(db_session, user.id)
    _login_as(client, user.id)
    today = today_local()
    for offset, level in enumerate(['极高', None, '低风险']):
        db_session.add(DailyStatus(
            pair_id=pair.id, status_date=today - timedelta(days=offset),
            community_code=pair.community_code, risk_level=level,
        ))
    db_session.commit()
    for service in (public_service, _helpers):
        series = service._build_recent_series(pair.id, days=4)
        assert [row['risk_value'] for row in series] == [None, 1, None, 4]
    response = client.get(f'/caregiver/pair/{pair.id}')
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'item.risk_value || 0' not in body
    assert 'spanGaps: false' in body


@pytest.mark.parametrize('label', ['低风险', '中风险', '高风险', '极高'])
def test_public_and_family_action_labels_come_from_the_same_plan(label):
    from services import public_service
    from services.user import _common

    public = public_service._action_plan(label)
    assert public and public == _common._action_plan(label)
    assert all(item['id'] and item['title'] for item in public)
