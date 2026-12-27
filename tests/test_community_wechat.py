"""社区微信页面的授权、可复制文本和避暑点查询回归。"""
from datetime import datetime, timezone
from html import escape
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
from flask import template_rendered, url_for
from sqlalchemy import event

from core.db_models import Community, CoolingResource, User
from services import care_guidance


COMMUNITY = '合成甲社区'
OTHER_COMMUNITY = '合成乙社区'
PATH = f'/community/{COMMUNITY}/wechat'


def _login(client, db_session, role, scope):
    user = User(username='wechat-reader', role=role, password_hash='fixture',
                community=COMMUNITY, authorized_community=scope)
    db_session.add(user)
    db_session.commit()
    with client.session_transaction() as session:
        session.update(_user_id=str(user.id), _fresh=True)


@pytest.fixture
def weather(app, monkeypatch):
    monkeypatch.setitem(app.config, 'WEATHER_OBSERVATION_MAX_AGE_MINUTES', 120)
    monkeypatch.setattr('services.family_reminders.utcnow', lambda: datetime(2026, 7, 2, 0, 5, tzinfo=timezone.utc))
    observed = {'observed_at': '2026-07-02T08:00:00+08:00', 'temperature': 37, 'temperature_max': 39, 'temperature_min': 29,
                'humidity': 70, 'data_source': 'QWeather', 'is_mock': False}
    fetch = Mock(return_value=(observed, False))
    monkeypatch.setattr(care_guidance, 'get_weather_with_cache', fetch)
    monkeypatch.setattr(care_guidance, 'get_consecutive_hot_days', lambda *args, **kwargs: 0)
    return fetch


@pytest.fixture
def resource_queries(db_session):
    reads = []
    engine = db_session.get_bind()

    def capture(conn, cursor, statement, parameters, context, executemany):
        sql = ' '.join(statement.lower().split())
        if 'from cooling_resources' in sql:
            fields = {column.name for column in context.compiled.statement.selected_columns}
            reads.append((fields, sql, parameters))

    event.listen(engine, 'before_cursor_execute', capture)
    try:
        yield reads
    finally:
        event.remove(engine, 'before_cursor_execute', capture)


def _render(client):
    report = {}

    def capture(sender, template, context, **extra):
        assert template.name == 'community_wechat.html'
        report.update(context)

    with template_rendered.connected_to(capture, client.application):
        response = client.get(PATH)
    assert response.status_code == 200
    assert report['community_code'] == COMMUNITY
    assert {'resources', 'actions', 'risk_label'}.isdisjoint(report)
    return report, response.get_data(as_text=True)


@pytest.mark.parametrize(('role', 'scope', 'endpoint'), [
    (None, None, 'public.login'), ('user', COMMUNITY, 'user.user_dashboard'),
    ('community', OTHER_COMMUNITY, 'user.community_dashboard'), ('community', None, 'user.community_dashboard'),
])
def test_wechat_checks_access_before_reading_weather_or_resources(client, db_session, weather, resource_queries,
                                                                 role, scope, endpoint):
    if role:
        _login(client, db_session, role, scope)
    response = client.get(PATH)
    with client.application.test_request_context():
        assert urlsplit(response.location).path == url_for(endpoint)
    assert response.status_code == 302
    weather.assert_not_called()
    assert not resource_queries


def test_wechat_waits_for_weather(client, db_session, weather, resource_queries):
    db_session.add(Community(name=COMMUNITY))
    db_session.add(CoolingResource(name='已登记避暑点', community_code=COMMUNITY))
    _login(client, db_session, 'community', COMMUNITY)
    weather.return_value = ({}, False)
    report, html = _render(client)
    assert report['weather_available'] is False and report['message'] == ''
    assert '可转发提醒暂缓更新' in html and 'id="wechatMessage"' not in html
    weather.assert_called_once_with(COMMUNITY)
    assert not resource_queries


@pytest.mark.parametrize(('role', 'has_resources', 'covering_index'), [
    ('community', True, False), ('community', True, True), ('admin', False, False),
], ids=['existing-index', 'covering-index', 'empty'])
def test_wechat_copies_the_existing_message_and_first_three_points(client, db_session, weather, resource_queries,
                                                                 role, has_resources, covering_index, monkeypatch):
    monkeypatch.setattr('services.user._helpers.now_local', lambda: datetime(2026, 7, 2, 8, 5))
    db_session.add(Community(name=COMMUNITY))
    # 倒序插入主键，名称升序也与原索引下主键从小到大的前三项相反。
    for resource_id, community, active, name, address in [
        (60, COMMUNITY, has_resources, 'A站', '南门'), (50, COMMUNITY, has_resources, 'X站', ''),
        (45, OTHER_COMMUNITY, True, '其他站', None), (40, COMMUNITY, has_resources, 'Y站', None),
        (30, COMMUNITY, False, '停用站', '西门'), (10, COMMUNITY, has_resources, 'Z站', '北门 & 东侧'),
    ]:
        db_session.add(CoolingResource(id=resource_id, community_code=community, is_active=active,
                                       name=name, address_hint=address))
    if covering_index:
        db_session.add_all(CoolingResource(community_code=f'合成旁站{i}', name='测试点') for i in range(40))
        db_session.flush()
        connection = db_session.connection()
        connection.exec_driver_sql('CREATE INDEX ix_wechat_fixture_cover ON cooling_resources '
                                   '(community_code, name, address_hint, is_active)')
        connection.exec_driver_sql('ANALYZE cooling_resources')
    _login(client, db_session, role, COMMUNITY if role == 'community' else None)

    report, html = _render(client)
    lines = [
        '【社区高温提醒】', f'社区：{COMMUNITY}', '生成于 7月2日 08:05',
        '今天的风险等级：极高', '这份天气有效到北京时间 7月2日 10:00。', '数据来源：QWeather', '今天可以做的事（不是医疗诊断或治疗建议）：',
        '- 优先留在凉爽的室内：核对室温和降温设备，暂缓非必要的户外活动。',
        '- 联系家人或邻里：确认对方能否帮忙，约好下一次联系时间。',
        '- 提前确认能去哪里避暑：先核实场所是否开放，再安排往返和陪同。',
    ]
    if has_resources:
        lines.extend(['已登记的避暑地点（出发前先问清开没开门）：', '- Z站（北门 & 东侧）', '- Y站', '- X站'])
    lines.append('如需帮助请联系社区服务人员。')
    expected = '\n'.join(lines)
    assert report['weather_available'] is True and report['message'] == expected
    assert f'data-weather-text="{escape(expected)}"' in html and 'id="copyMessage"' in html
    weather.assert_called_once_with(COMMUNITY)
    assert len(resource_queries) == 1
    fields, sql, parameters = resource_queries[0]
    assert fields == {'name', 'address_hint'}
    assert ' limit ' in sql
    assert parameters[:2] == (COMMUNITY, 3)
