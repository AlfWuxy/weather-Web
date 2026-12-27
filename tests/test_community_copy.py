"""核对社区页面、说明、转发文本和实际统计的一致性。"""
import json
import re
from datetime import datetime, timezone

import pytest

from core.db_models import Community, DailyStatus, Pair, User
from core.time_utils import today_local, utcnow
from services.user import community_service
from services.user._helpers import _build_outreach_suggestions


AREA = '样例社区甲'


def _counts(html, name):
    match = re.search(rf"""data-metric-info="action_{name}_rate"\s+data-metric-context='([^']+)'""", html)
    assert match
    return json.loads(match.group(1))


def test_group_counts_and_help_do_not_imply_receipt(admin_client, db_session, monkeypatch):
    monkeypatch.setattr(community_service, 'load_heat_risk', lambda _: (None, None, None))
    owner = User(username='community-family', role='caregiver', password_hash='test-only')
    db_session.add_all([owner, Community(name=AREA)])
    db_session.flush()
    # 一个账号有两组有效关系。第一组只求助，第二组提交空确认。第三组已停用。
    for n, stage in enumerate(('backup', 'unknown-private-value', 'community')):
        pair = Pair(caregiver_id=owner.id, community_code=AREA, elder_code=f'code-{n}',
                    short_code=f'8100100{n}', status='inactive' if n == 2 else 'active')
        db_session.add(pair)
        db_session.flush()
        db_session.add(DailyStatus(
            pair_id=pair.id, status_date=today_local(), community_code=AREA, risk_level='高风险',
            confirmed_at=utcnow() if n else None, actions_done_count=1 if n == 2 else 0,
            help_flag=n != 1, relay_stage=stage,
        ))
    db_session.commit()

    for url in ('/community', f'/community/{AREA}'):
        response = admin_client.get(url)
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        for key, count in [('confirmation', 1), ('escalation', 1), ('help', 1)]:
            assert _counts(html, key) == {'当前有效绑定数': 2, '本项计入记录数': count}
        assert '今天有求助记录的照护关系：1 组' in html
        assert '请先确认有没有人跟进' in html
        assert '今天有求助记录，请先联系家人' in html
        assert '已转到社区' not in html and '升级链' not in html
        assert '81001000' not in html and '81001001' not in html
    assert '备选联系人' in html and '下一步联系谁' in html
    assert 'unknown-private-value' not in html and '待核实' in html
    assert '事后记录统计' in html and '短码末两位' in html


def test_transferred_records_keep_original_dashboard_numerators(admin_client, db_session, monkeypatch):
    monkeypatch.setattr(community_service, 'load_heat_risk', lambda _: (None, None, None))
    owner = User(username='community-transfer', role='caregiver', password_hash='test-only')
    db_session.add_all([owner, Community(name=AREA)])
    db_session.flush()
    for n in range(3):
        pair = Pair(caregiver_id=owner.id, community_code=AREA if n == 0 else '已转出',
                    elder_code=f'moved-{n}', short_code=f'8100110{n}', status='active')
        db_session.add(pair)
        db_session.flush()
        if n:
            db_session.add(DailyStatus(pair_id=pair.id, status_date=today_local(), community_code=AREA,
                                       confirmed_at=utcnow(), help_flag=True, relay_stage='backup'))
    db_session.commit()
    board = admin_client.get('/community').get_data(as_text=True)
    detail = admin_client.get(f'/community/{AREA}').get_data(as_text=True)
    assert '今天登记需跟进（含转出） <strong>2</strong> 组' in board
    assert _counts(board, 'escalation')['本项计入记录数'] == 0
    assert '2 / 1 组 · 200.0%' in board and 'width: 200.0%' not in board
    assert '这里的比例只算目前仍在本社区的照护关系' in detail
    assert _counts(detail, 'help')['本项计入记录数'] == 0


def test_empty_community_has_no_rate(admin_client, db_session, monkeypatch):
    monkeypatch.setattr(community_service, 'load_heat_risk', lambda _: (None, None, None))
    db_session.add(Community(name=AREA))
    db_session.commit()
    html = admin_client.get('/community').get_data(as_text=True)
    assert '比例显示为 --' in html
    assert '0 / 0' not in html
    assert 'id="groupMessage-1"' not in html
    assert '宣传材料' in html


def test_help_is_first_even_with_other_priorities():
    for total in (0, 8):
        items = _build_outreach_suggestions(total, 0, 1, 1, {'极高': 2, '高风险': 3})
        assert '求助' in items[0] and '跟进' in items[1]
        assert not any('已转' in item or '已接手' in item for item in items)


@pytest.mark.parametrize('source, time, expected', [
    ('QWeather', '2026-07-02T08:00:00+08:00', 'QWeather'),
    ('Open-Meteo', '2026-07-02T08:00:00+08:00', None),
    ('QWeather', None, None),
    ('QWeather', '2026-07-02T01:00:00+08:00', None),
    ('QWeather', '2026-07-02T10:00:00+08:00', None),
    ('unknown', '2026-07-02T08:00:00+08:00', None),
])
def test_community_share_window_is_checked_on_every_surface(
    app, admin_client, db_session, monkeypatch, source, time, expected,
):
    from services import family_reminders

    monkeypatch.setattr(family_reminders, 'utcnow', lambda: datetime(2026, 7, 2, 0, 5, tzinfo=timezone.utc))
    monkeypatch.setitem(app.config, 'WEATHER_OBSERVATION_MAX_AGE_MINUTES', 120)
    monkeypatch.setitem(app.config, 'PUBLIC_BASE_URL', '')
    monkeypatch.setitem(app.config, 'WECHAT_FORMAL_RUNTIME', False)
    weather = {'data_source': source, 'observed_at': time}
    monkeypatch.setattr(community_service, 'load_heat_risk', lambda _: (weather, {}, '极高'))
    db_session.add(Community(name=AREA))
    db_session.commit()
    for url, n in [('/community', 1), (f'/community/{AREA}', 1), (f'/community/{AREA}/wechat', 1),
                   (f'/community/announce?community={AREA}', 3)]:
        response = admin_client.get(url)
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        if expected:
            assert html.count('data-weather-text=') == n
            assert html.count('data-until-label="7月2日 10:00"') == n
            assert html.count('这份天气有效到北京时间 7月2日 10:00。') == n
            assert expected in html
            assert '请到微信里发送' in html
            assert '确认和求助：/' not in html and '确认和求助：http://' not in html
            if url == '/community':
                assert '在宜老天气通里打开“确认和求助”。' in html
            if n == 3:
                assert 'beforeprint' in html and 'source.checkReminder' in html
        else:
            assert '天气更新中' in html and 'data-weather-text=' not in html
            assert '今天的风险等级：极高' not in html
            assert 'id="printAnnounce"' not in html


def test_transparency_explains_the_actual_counting_unit(client):
    html = client.get('/transparency').get_data(as_text=True)
    assert '风险等级预览' in html and '不会调整提醒时间或推送内容' in html
    assert '工作台按求助登记时的社区计数' in html
    assert '请直接联系对方，核实有没有人接手。' in html
    assert '有求助记录的比例' in html and '需要跟进的比例' in html


def test_group_link_uses_only_configured_public_domain(app, monkeypatch):
    from flask import url_for

    from services.user._helpers import _build_community_message

    with app.test_request_context('/', base_url='https://unexpected.invalid'):
        monkeypatch.setitem(app.config, 'WECHAT_FORMAL_RUNTIME', False)
        monkeypatch.setitem(app.config, 'PUBLIC_BASE_URL', 'https://notice.example.test')
        message = _build_community_message(AREA, '极高', [])
        assert '确认和求助：https://notice.example.test' + url_for('public.action_check') in message
        assert 'unexpected.invalid' not in message
        assert '今天的风险等级' not in message  # 缺少有效时段时不转发天气。
