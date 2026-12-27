"""推送候选、临发授权和事件引用只使用合成数据，所有外部接口由替身接管。"""
import json

import pytest
from sqlalchemy import event, null, update

from core.db_models import AlertDelivery, FamilyMember, FamilyMemberProfile, Pair, UsageEvent, User, WeatherAlert
from core.extensions import db
from core.time_utils import utcnow
from services.push import dispatch


@pytest.fixture
def recipients(db_session):
    users = [
        User(username=f'push-candidate-{key}', password_hash='unused', wxpusher_uid=f'UID_{key}', push_enabled=True)
        for key in ('A', 'B')
    ]
    db_session.add_all(users)
    db_session.flush()
    return tuple(user.id for user in users)


def _member(session, owner, *, profile=True, level='family', enabled=True):
    member = FamilyMember(user_id=owner, name='仅留在库中的测试成员')
    session.add(member)
    session.flush()
    if profile:
        session.add(FamilyMemberProfile(member_id=member.id, privacy_level=level, alert_enabled=enabled))
    return member.id


def _pair(session, owner, code, location, member=None):
    pair = Pair(caregiver_id=owner, member_id=member, community_code='合成社区', location_query=location,
                elder_code='elder-' + code, short_code=code, status='active')
    session.add(pair)
    session.flush()
    return pair.id


@pytest.fixture
def channels(monkeypatch):
    resolved = []
    sent = []

    def resolve(query, *, user_id):
        resolved.append((user_id, query))
        return {'location_code': query.split('/')[0], 'provider': 'amap', 'display_name': query}

    def send(uid, *, title, content, url):
        sent.append((uid, title, content))
        return {'ok': True}

    monkeypatch.setattr(dispatch, 'resolve_location', resolve)
    monkeypatch.setattr(dispatch, 'get_qweather_warnings', lambda _: [])
    monkeypatch.setattr(dispatch, 'get_weather_with_cache', lambda _: ({
        'data_source': 'QWeather', 'temperature': 30, 'temperature_max': 36, 'temperature_min': 23,
    }, False))
    monkeypatch.setattr(dispatch, 'wxpusher_send', send)
    return resolved, sent


def test_only_verified_pairs_reach_location_and_represent_each_recipient(db_session, recipients, channels):
    owner, other = recipients
    owned = _member(db_session, owner, level=' FAMILY ')
    foreign = _member(db_session, other)
    _pair(db_session, owner, 'wrong', '禁查/错配', foreign)
    orphan = _pair(db_session, owner, 'orphan', '禁查/悬空')
    damaged = _member(db_session, owner)
    _pair(db_session, owner, 'flag', '禁查/损坏开关', damaged)
    for idx, member in enumerate([
        _member(db_session, owner, profile=False),
        _member(db_session, owner, level=null()), _member(db_session, owner, level=''),
        _member(db_session, owner, enabled=null()), _member(db_session, owner, enabled=False),
        *[_member(db_session, owner, level=level) for level in ('private', 'doctor', 'community', '未知')],
    ]):
        _pair(db_session, owner, f'bad{idx}', '禁查/缺少家庭推送授权', member)
    east = _pair(db_session, owner, 'east', '东/原配对', owned)
    _pair(db_session, owner, 'same', '东/同地点', _member(db_session, owner))
    west = _pair(db_session, owner, 'west', '西/地点绑定')
    other_east = _pair(db_session, other, 'other', '东/另一账号', foreign)
    db_session.commit()
    # 专用测试库模拟启用外键前已经存在的悬空编号，随后恢复该连接的约束。
    with db.engine.connect().execution_options(isolation_level='AUTOCOMMIT') as connection:
        connection.exec_driver_sql('PRAGMA foreign_keys=OFF')
        try:
            connection.execute(update(Pair).where(Pair.id == orphan).values(member_id=987654))
            connection.exec_driver_sql('UPDATE family_member_profiles SET alert_enabled=2 WHERE member_id=?', (damaged,))
        finally:
            connection.exec_driver_sql('PRAGMA foreign_keys=ON')

    stats = dispatch.dispatch_alerts()
    resolved, pushed = channels
    assert stats == {'pairs': 16, 'locations': 2, 'alerts': 2, 'deliveries': 3, 'sent': 3, 'failed': 0}
    assert resolved == [(owner, '东/原配对'), (owner, '东/同地点'), (owner, '西/地点绑定'), (other, '东/另一账号')]
    assert sorted(uid for uid, _, _ in pushed) == ['UID_A', 'UID_A', 'UID_B']
    assert all('地点：所在地区' in content and '仅留在库中' not in content and '东/' not in content
               for _, _, content in pushed)
    ids = {(owner, east, owned), (owner, west, None), (other, other_east, foreign)}
    events = UsageEvent.query.all()
    assert {(row.user_id, row.pair_id, row.member_id) for row in events} == ids
    assert {(row.user_id, row.pair_id) for row in AlertDelivery.query.all()} == {(u, p) for u, p, _ in ids}
    assert all(row.source == 'cron' and row.event_type == 'push_sent' and
               set(json.loads(row.meta_json)) == {'alert_id', 'channel'} for row in events)
    assert dispatch.dispatch_alerts()['deliveries'] == 0


def test_next_location_uses_current_consent_owner_and_address(db_session, recipients, channels, monkeypatch):
    owner, other = recipients
    first = _pair(db_session, owner, 'one', '首处/合成')
    withdrawn = _member(db_session, owner)
    _pair(db_session, owner, 'withdraw', '禁查/已撤', withdrawn)
    moved = _pair(db_session, owner, 'move', '禁查/旧址')
    original = _member(db_session, owner)
    replacement = _member(db_session, other)
    transferred = _pair(db_session, owner, 'transfer', '禁查/原归属', original)
    mismatched = _pair(db_session, owner, 'mismatch', '禁查/错配', original)
    inactive = _pair(db_session, owner, 'inactive', '禁查/停用')
    db_session.commit()
    resolved = []

    def resolve(query, *, user_id):
        resolved.append((user_id, query))
        if query == '首处/合成':
            # 处理首处期间另一连接提交变更，下一处地址须在本轮调用前核实。
            with db.engine.begin() as connection:
                connection.execute(update(FamilyMemberProfile).where(FamilyMemberProfile.member_id == withdrawn)
                                   .values(privacy_level='private'))
                connection.execute(update(Pair).where(Pair.id == moved).values(location_query='新址/合成'))
                connection.execute(update(Pair).where(Pair.id == transferred).values(
                    caregiver_id=other, member_id=replacement, location_query='新归属/合成'))
                connection.execute(update(Pair).where(Pair.id == mismatched).values(caregiver_id=other))
                connection.execute(update(Pair).where(Pair.id == inactive).values(status='inactive'))
        return {'location_code': query.split('/')[0], 'provider': 'amap', 'display_name': query}

    monkeypatch.setattr(dispatch, 'resolve_location', resolve)
    stats = dispatch.dispatch_alerts()
    assert resolved == [(owner, '首处/合成'), (owner, '新址/合成'), (other, '新归属/合成')]
    assert stats == {'pairs': 6, 'locations': 3, 'alerts': 3, 'deliveries': 3, 'sent': 3, 'failed': 0}
    assert {(row.user_id, row.pair_id, row.member_id) for row in UsageEvent.query.all()} == {
        (owner, first, None), (owner, moved, None), (other, transferred, replacement)}


@pytest.mark.parametrize('change', [
    'inactive', 'rebound', 'caregiver', 'moved', 'private', 'member-disabled', 'account-disabled', 'no-uid', 'new-uid',
])
def test_awaited_weather_cannot_leave_stale_recipient_authorization(
    db_session, recipients, channels, monkeypatch, change,
):
    owner, other = recipients
    old = _member(db_session, owner)
    replacement = _member(db_session, owner)
    pair = _pair(db_session, owner, 'stable', '一处/地点', old)
    db_session.commit()
    changes = {
        'inactive': update(Pair).where(Pair.id == pair).values(status='inactive'),
        'rebound': update(Pair).where(Pair.id == pair).values(member_id=replacement),
        'caregiver': update(Pair).where(Pair.id == pair).values(caregiver_id=other),
        'moved': update(Pair).where(Pair.id == pair).values(location_query='另一处/地点'),
        'private': update(FamilyMemberProfile).where(FamilyMemberProfile.member_id == old).values(privacy_level='private'),
        'member-disabled': update(FamilyMemberProfile).where(FamilyMemberProfile.member_id == old).values(alert_enabled=False),
        'account-disabled': update(User).where(User.id == owner).values(push_enabled=False),
        'no-uid': update(User).where(User.id == owner).values(wxpusher_uid=' '),
        'new-uid': update(User).where(User.id == owner).values(wxpusher_uid=' UID_CHANGED '),
    }

    def update_during_weather(_code):
        with db.engine.begin() as connection:
            connection.execute(changes[change])
        return []

    monkeypatch.setattr(dispatch, 'get_qweather_warnings', update_during_weather)
    stats = dispatch.dispatch_alerts()
    expected = ['UID_CHANGED'] if change == 'new-uid' else []
    assert channels[0] == [(owner, '一处/地点')]
    assert [uid for uid, _, _ in channels[1]] == expected
    assert (stats['locations'], stats['alerts']) == (1, 1)
    assert (stats['deliveries'], stats['sent'], stats['failed']) == (len(expected), len(expected), 0)
    assert AlertDelivery.query.count() == UsageEvent.query.count() == len(expected)


def test_next_eligible_pair_keeps_original_group_order(db_session, recipients, channels, monkeypatch):
    owner, _ = recipients
    first = _member(db_session, owner)
    _pair(db_session, owner, 'first', '同地/甲', first)
    second = _pair(db_session, owner, 'second', '同地/乙')
    _pair(db_session, owner, 'third', '同地/丙', _member(db_session, owner))
    db_session.commit()

    def withdraw_during_weather(_code):
        with db.engine.begin() as connection:
            connection.execute(update(FamilyMemberProfile).where(FamilyMemberProfile.member_id == first)
                               .values(alert_enabled=False))
        return []

    monkeypatch.setattr(dispatch, 'get_qweather_warnings', withdraw_during_weather)
    assert dispatch.dispatch_alerts()['deliveries'] == 1
    delivery, recorded = AlertDelivery.query.one(), UsageEvent.query.one()
    assert (delivery.pair_id, recorded.pair_id, recorded.member_id) == (second, second, None)


def test_later_batch_can_supply_the_representative(db_session, recipients, channels, monkeypatch):
    owner, _ = recipients
    removed = _member(db_session, owner)
    db_session.execute(Pair.__table__.insert(), [
        {'caregiver_id': owner, 'member_id': removed, 'community_code': '同地', 'location_query': '同地/旧绑定',
         'elder_code': f'elder-batch-{i}', 'short_code': f'batch{i}'} for i in range(500)
    ])
    last = _pair(db_session, owner, 'last', '同地/另一绑定')
    db_session.commit()

    def withdraw_before_send(_code):
        with db.engine.begin() as connection:
            connection.execute(update(FamilyMemberProfile).where(FamilyMemberProfile.member_id == removed)
                               .values(privacy_level='private'))
        return []

    monkeypatch.setattr(dispatch, 'get_qweather_warnings', withdraw_before_send)
    stats = dispatch.dispatch_alerts()
    assert (stats['pairs'], stats['locations'], stats['deliveries']) == (501, 1, 1)
    assert AlertDelivery.query.one().pair_id == UsageEvent.query.one().pair_id == last


@pytest.mark.parametrize('has_weather', [False, True])
def test_official_warning_uses_its_own_text_with_or_without_a_threshold(
    db_session, recipients, channels, monkeypatch, has_weather,
):
    owner, _ = recipients
    _pair(db_session, owner, 'warn', '同地/私密地址')
    db_session.commit()
    message = '甲' * 222
    monkeypatch.setattr(dispatch, 'get_qweather_warnings', lambda _: [
        {'level': '黄色', 'type': '测试', 'title': '黄报', 'text': '较低等级'},
        {'level': '红色', 'type': '测试', 'title': '红报', 'text': message},
    ])
    if not has_weather:
        monkeypatch.setattr(dispatch, 'get_weather_with_cache', lambda _: (None, False))
    assert dispatch.dispatch_alerts()['sent'] == 1
    _, title, content = channels[1][0]
    assert title == '【宜老天气通】所在地区 红报'
    assert content.splitlines()[1:4] == ['地点：所在地区', '官方预警：测试红色', message[:220] + '…']
    assert '阈值触发' not in content
    alert = WeatherAlert.query.one()
    assert (alert.alert_type, alert.alert_level, alert.description) == ('测试', '红色', '红报')


@pytest.mark.parametrize('ok', [True, False])
def test_completed_attempt_never_links_a_new_member(db_session, recipients, channels, monkeypatch, ok):
    owner, other = recipients
    original = _member(db_session, owner)
    replacement = _member(db_session, other)
    pair = _pair(db_session, owner, 'changing', '同地/成员', original)
    now = utcnow()
    # 复用已有预警，发送替身内可用独立连接模拟渠道返回之前发生的换绑。
    db_session.add(WeatherAlert(alert_date=now, location='同地', alert_type='heat_threshold', alert_level='阈值'))
    db_session.commit()

    def rebind_during_delivery(uid, **_kwargs):
        assert uid == 'UID_A'
        with db.engine.begin() as connection:
            connection.execute(update(Pair).where(Pair.id == pair).values(caregiver_id=other, member_id=replacement))
        return {'ok': ok, 'error': 'provider_rejected'}

    monkeypatch.setattr(dispatch, 'wxpusher_send', rebind_during_delivery)
    assert dispatch.dispatch_alerts(now=now)['deliveries'] == 1
    delivery, recorded = AlertDelivery.query.one(), UsageEvent.query.one()
    status = 'sent' if ok else 'failed'
    assert (delivery.user_id, delivery.pair_id, delivery.status) == (owner, pair, status)
    assert (recorded.event_type, recorded.user_id, recorded.pair_id, recorded.member_id) == (
        'push_' + status, owner, pair, None)


def test_dispatch_only_selects_fields_needed_for_approval(db_session, recipients, channels):
    owner, _ = recipients
    _pair(db_session, owner, 'fields', '地点/一', _member(db_session, owner))
    db_session.commit()
    observed = []
    protected_tables = {'users', 'family_members', 'family_member_profiles', 'pairs'}
    allowed = {'id', 'caregiver_id', 'member_id', 'user_id', 'location_query', 'community_code',
               'status', 'push_enabled', 'wxpusher_uid', 'privacy_level', 'alert_enabled'}

    def check_projection(connection, cursor, statement, parameters, context, executemany):
        compiled = context.compiled
        if compiled is None or not compiled.statement.is_select:
            return
        selected = set()
        for column in compiled.statement.selected_columns:
            table = getattr(column, 'table', None)
            if table is not None and table.name in protected_tables:
                selected.add((table.name, column.name))
        if selected:
            observed.append(selected)

    engine = db_session.get_bind()
    event.listen(engine, 'before_cursor_execute', check_projection)
    try:
        assert dispatch.dispatch_alerts()['sent'] == 1
    finally:
        event.remove(engine, 'before_cursor_execute', check_projection)
    assert observed[0] == {('pairs', 'id')}
    assert {column for fields in observed for _, column in fields} <= allowed
