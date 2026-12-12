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

def _real_weather():
    return {
        'observed_at': utcnow().isoformat(), 'temperature_range_source': 'daily',
        'temperature_range_updated_at': utcnow().isoformat(), 'temperature_range_date': today_local().isoformat(),
        'temperature': 37.0,
        'temperature_max': 39.0,
        'temperature_min': 29.0,
        'humidity': 70.0,
        'data_source': 'QWeather',
        'is_mock': False,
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
        'services.location_resolver.resolve_location',
        lambda *_args, **_kwargs: pytest.fail('县级天气不能使用个人地址做地理编码'),
    )


def test_heat_weather_guard_rejects_mock_and_missing_critical_fields():
    """mock 与缺少任一热风险关键字段的天气都不可进入计算。"""
    from services.user.caregiver_service import _heat_weather_available as caregiver_ready
    from services.user.community_service import _heat_weather_available as community_ready

    assert caregiver_ready(_real_weather()) is True
    assert community_ready(_real_weather()) is True
    assert caregiver_ready(MOCK_WEATHER) is False
    assert community_ready(MOCK_WEATHER) is False

    for missing_field in ('temperature', 'temperature_max', 'temperature_min', 'humidity'):
        incomplete = dict(_real_weather())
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
    _create_pair(db_session, user.id)
    _login_as(client, user.id)
    _patch_caregiver_location(monkeypatch)
    monkeypatch.setattr(
        'services.user.caregiver_service.get_weather_with_cache',
        lambda _location: (dict(MOCK_WEATHER), False),
    )
    monkeypatch.setattr(
        'services.user.caregiver_service.HeatActionService.calculate_heat_risk',
        lambda *_args, **_kwargs: pytest.fail('mock 天气不应进入热风险计算'),
    )

    response = client.get('/caregiver')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '天气更新中' in body
    assert '风险等级暂不显示' in body
    assert '仍可发送行动链接并记录确认结果' in body
    assert '复制核对提示' in body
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
    monkeypatch.setattr(
        'services.user.caregiver_service.get_weather_with_cache',
        lambda _location: (dict(MOCK_WEATHER), False),
    )
    monkeypatch.setattr(
        'services.user.caregiver_service.verified_heat_window',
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
        'services.user.caregiver_service.get_weather_with_cache',
        lambda _location: (dict(_real_weather()), False),
    )
    monkeypatch.setattr(
        'services.user.community_service.get_weather_with_cache',
        lambda _location: (dict(_real_weather()), False),
    )
    monkeypatch.setattr(
        'services.user.caregiver_service.verified_heat_window',
        lambda *_args, **_kwargs: 0,
    )
    monkeypatch.setattr(
        'services.user.community_service.verified_heat_window',
        lambda *_args, **_kwargs: 0,
    )

    caregiver = client.get('/caregiver')
    community = client.get('/community')

    assert caregiver.status_code == 200
    caregiver_body = caregiver.get_data(as_text=True)
    assert '热风险：极高' in caregiver_body
    assert '复制提醒话术' in caregiver_body
    assert '天气更新中' not in caregiver_body

    assert community.status_code == 200
    community_body = community.get_data(as_text=True)
    assert 'id="groupMessage-1"' in community_body
    assert '今日热风险：极高' in community_body
    assert '天气更新中' not in community_body


@pytest.mark.parametrize('complete', [True, False])
def test_independent_signals_survive_missing_heat_grade_without_disclosing_family_details(
    complete, client, db_session, monkeypatch,
):
    import html
    import re

    user = _create_user(db_session, 'message_modes', 'admin')
    pair = _create_pair(db_session, user.id, short_code='16180339')
    pair.location_query = '合成地点仅内部查看'
    db_session.add(Community(name='都昌', population=800))
    db_session.commit()
    _login_as(client, user.id)
    _patch_caregiver_location(monkeypatch)
    calls = []

    def get_weather(label):
        calls.append(label)
        return dict(_real_weather(), temperature=21, temperature_max=39, temperature_min=3,
                    wind_speed=14, wind_speed_unit='m/s', humidity=43 if complete else None), False

    for module in ('caregiver_service', 'community_service'):
        monkeypatch.setattr(f'services.user.{module}.get_weather_with_cache', get_weather)
        monkeypatch.setattr(f'services.user.{module}.verified_heat_window', lambda *_args, **_kwargs: 1)
    monkeypatch.setattr(
        'services.heat_action_service.HeatActionService.calculate_heat_risk',
        lambda *_args, **_kwargs: {'risk_level': 'low', 'score': 4},
    )
    response = client.get('/caregiver')
    assert response.status_code == 200 and calls == ['都昌县']
    page = response.get_data(as_text=True)
    assert '复制私人行动链接' in page and 'data-private-link=' in page
    text = html.unescape(re.search(r'data-message="([^"]+)"', page).group(1))
    for item in ('预报最高 39°C', '风速 14.0 m/s', '预报最低 3°C', 'QWeather', '都昌县参考点'):
        assert item in text
    for item in ('16180339', '合成地点', 'http', '低风险'):
        assert item not in text
    for url in ('/community', '/community/都昌/wechat', '/community/announce?community=都昌'):
        res = client.get(url)
        assert res.status_code == 200
        page = res.get_data(as_text=True)
        assert '预报最高 39°C' in page and '预报最低 3°C' in page and '风速 14.0 m/s' in page
        messages = re.findall(r'<textarea[^>]*id="(?:groupMessage-[0-9]+|wechatMessage|announce[A-Za-z]+)"[^>]*>(.*?)</textarea>', page, flags=re.DOTALL)
        assert bool(messages) is complete
        for message in messages:
            assert '预报最高 39°C' in message and '风速 14.0 m/s' in message
            assert '低风险' not in message and 'QWeather' in message and '16180339' not in message
    assert DailyStatus.query.count() == 0


@pytest.mark.parametrize('case', ['missing', 'stale', 'partial', 'humid', 'cold'])
def test_family_share_page_and_dashboard_agree(case, client, db_session, monkeypatch):
    import html
    import re
    from core.db_models import PairActionToken

    user = _create_user(db_session, 'weather_template', 'caregiver')
    pair = _create_pair(db_session, user.id, short_code='11002233')
    _login_as(client, user.id)
    calls = []

    def weather(point):
        calls.append(point)
        if case == 'missing':
            raise TimeoutError
        changes = {
            'stale': dict(is_stale=True),
            'partial': dict(humidity=None, wind_speed=14, wind_speed_unit='m/s'),
            'humid': dict(temperature=31, temperature_min=30, temperature_max=34, humidity=85),
            'cold': dict(temperature=4, temperature_min=1, temperature_max=9, humidity=60),
        }[case]
        return dict(_real_weather(), **changes), False

    monkeypatch.setattr('services.user.caregiver_service.get_weather_with_cache', weather)
    monkeypatch.setattr('services.user.caregiver_service.verified_heat_window', lambda *_args: 0)
    link = '/caregiver/wechat_template'
    detail = client.get(f'/caregiver/pair/{pair.id}').get_data(as_text=True)
    assert f'href="{link}"' in detail and link + '?' not in detail
    old = client.get(link + '?short_code=11002233&token=private-code&community_code=private-area')
    assert old.status_code == 302 and old.location.endswith(link)
    assert old.cache_control.no_store
    response = client.get(link)
    assert response.status_code == 200 and response.cache_control.no_store
    assert PairActionToken.query.count() == 0 and calls == ['都昌县']
    raw = response.get_data(as_text=True)
    text = html.unescape(re.search(r'id="wechatMessage"[^>]*>(.*?)</textarea>', raw, re.S).group(1))
    assert all(word not in raw for word in ('11002233', 'private-area', 'private-code'))
    dashboard = client.get('/caregiver').get_data(as_text=True)
    assert calls == ['都昌县', '都昌县']
    assert html.unescape(re.search(r'data-message="([^"]+)"', dashboard).group(1)).replace('\\n', '\n') == text
    if case == 'humid':
        assert '热风险：极高' in text and '确认今天谁方便照看' in text and '湿热参考' in dashboard
    if case == 'cold':
        assert '预报最低 1°C' in text and '保暖衣物' in text and '高温行动' not in text
    if case == 'partial':
        assert '预报最高 39°C' in text and '风速 14.0 m/s' in text and '热风险：' not in text
    if case in ('missing', 'stale'):
        assert '天气更新中' in text and '39°C' not in text


@pytest.mark.parametrize('offset,shown', [(0, True), (-1440, False), (1440, False), (1, False)])
def test_caregiver_confirmation_clock(offset, shown, client, db_session, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from services.user import caregiver_service as svc

    at = datetime(2026, 7, 13, 12, 1, tzinfo=timezone.utc)
    day = at.date()
    monkeypatch.setattr(svc, 'today_local', lambda: day)
    monkeypatch.setattr(svc, 'utcnow', lambda: at)
    monkeypatch.setattr(svc, 'get_weather_with_cache', lambda _: (None, False))
    user = _create_user(db_session, 'clock-example', 'caregiver')
    pair = _create_pair(db_session, user.id)
    other = _create_pair(db_session, user.id, short_code='11223366')
    other.status = 'inactive'
    db_session.add(DailyStatus(pair_id=pair.id, community_code=pair.community_code, status_date=day,
                               confirmed_at=at + timedelta(minutes=offset)))
    db_session.commit()
    _login_as(client, user.id)
    home = client.get('/caregiver').get_data(as_text=True)
    detail = client.get(f'/caregiver/pair/{pair.id}').get_data(as_text=True)
    assert '11223366' not in home
    assert ('20:01（北京时间）' in home) is shown
    assert ('20:01（北京时间）' in detail) is shown
    assert ('data-deadline="2026-07-13T12:00:00+00:00"' in home) is not shown
