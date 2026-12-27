"""照护行动和升级共用当天的首次登记快照。"""
import json
from datetime import date, timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from core.db_models import Community, CommunityDaily, DailyStatus, Debrief, Pair, User
from core.extensions import db
from core.security import hash_short_code
from services import care_activity, public_actions
from services.user import caregiver_service


STATUS_DATE = date(2026, 7, 12)


@pytest.fixture
def pair(client, db_session, monkeypatch):
    caregiver = User(username='daily-caregiver', role='caregiver', password_hash='unused')
    db_session.add(caregiver)
    db_session.flush()
    code = '61000001'
    pair = Pair(caregiver_id=caregiver.id, elder_code='daily-elder', short_code=code,
                short_code_hash=hash_short_code(code), community_code='登记社区', location_query=' 101240215 ')
    db_session.add(pair)
    db_session.commit()
    with client.session_transaction() as session:
        session['_user_id'] = str(caregiver.id)
        session['_fresh'] = True
        session['_csrf_token'] = 'daily-csrf'
    monkeypatch.setattr(caregiver_service, 'today_local', lambda: STATUS_DATE)
    return pair


def _log_action(client, pair_id):
    return client.post(f'/caregiver/pair/{pair_id}/action-log', data={
        'csrf_token': 'daily-csrf', 'caregiver_actions': 'remind', 'caregiver_note': '完成提醒',
    })


def _escalate(client, pair_id):
    return client.post('/caregiver/relay/escalate', data={'csrf_token': 'daily-csrf', 'pair_id': pair_id})


@pytest.mark.parametrize('first,second', [(_log_action, _escalate), (_escalate, _log_action)],
                         ids=['action-first', 'relay-first'])
@pytest.mark.parametrize('risk_label', [None, '高风险'])
def test_daily_record_follows_pair_and_date(client, db_session, pair, monkeypatch, first, second, risk_label):
    other = Pair(caregiver_id=pair.caregiver_id, elder_code='other-elder', short_code='61000002',
                 community_code=pair.community_code)
    db_session.add(other)
    db_session.flush()
    db_session.add_all([
        DailyStatus(pair_id=other.id, status_date=STATUS_DATE, community_code=other.community_code),
        DailyStatus(pair_id=pair.id, status_date=STATUS_DATE - timedelta(days=1), community_code=pair.community_code),
    ])
    db_session.commit()
    load_risk = Mock(return_value=(None, None, risk_label))
    monkeypatch.setattr(caregiver_service, 'load_heat_risk', load_risk)

    assert first(client, pair.id).status_code == 302
    initial = DailyStatus.query.filter_by(pair_id=pair.id, status_date=STATUS_DATE).one()
    initial_id = initial.id
    assert initial.community_code == '登记社区'
    assert initial.risk_level == risk_label
    load_risk.assert_called_once_with('101240215')

    pair.community_code = '迁入社区'
    db_session.commit()
    assert second(client, pair.id).status_code == 302
    db_session.expire_all()
    final = DailyStatus.query.filter_by(pair_id=pair.id, status_date=STATUS_DATE).one()
    assert final.id == initial_id
    assert final.community_code == '登记社区'
    assert final.risk_level == risk_label
    assert final.relay_stage == 'caregiver'
    assert json.loads(final.caregiver_actions) == ['remind']
    assert final.caregiver_note == '完成提醒'
    load_risk.assert_called_once_with('101240215')

    expected_action = ('success', '行动记录已保存。')
    if first is _log_action and risk_label is None:
        expected_action = ('warning', '行动记录已保存。天气更新后会补充今日风险。')
    with client.session_transaction() as session:
        assert sorted(session['_flashes']) == sorted([expected_action, ('success', '升级已记录（照护人）')])


def test_failed_action_does_not_commit_an_empty_daily_record(client, db_session, pair, monkeypatch):
    monkeypatch.setattr(caregiver_service, 'load_heat_risk', lambda _: (None, None, None))
    monkeypatch.setattr(caregiver_service, 'json_or_none', Mock(side_effect=ValueError('模拟行动写入失败')))
    with pytest.raises(ValueError, match='模拟行动写入失败'):
        _log_action(client, pair.id)
    db_session.rollback()
    assert DailyStatus.query.filter_by(pair_id=pair.id, status_date=STATUS_DATE).count() == 0


@pytest.mark.parametrize('post', [_log_action, _escalate])
def test_failed_first_weather_lookup_leaves_no_pending_status(client, pair, monkeypatch, post):
    monkeypatch.setattr(caregiver_service, 'load_heat_risk', Mock(side_effect=RuntimeError('合成天气读取失败')))
    with pytest.raises(RuntimeError, match='合成天气读取失败'):
        post(client, pair.id)
    assert DailyStatus.query.count() == 0


@pytest.mark.parametrize('paths', [('confirm', 'help'), ('help', 'confirm')])
def test_public_actions_fill_the_caregiver_snapshot_once(client, db_session, pair, monkeypatch, paths):
    monkeypatch.setattr(caregiver_service, 'load_heat_risk', lambda _: (None, None, None))
    monkeypatch.setattr(public_actions, 'today_local', lambda: STATUS_DATE)
    weather = {'data_source': 'QWeather', 'temperature': 29, 'temperature_max': 32,
               'temperature_min': 25, 'humidity': 65}
    monkeypatch.setattr(public_actions, 'get_weather_with_cache', lambda _: (weather, True))
    monkeypatch.setattr(public_actions, 'assess_heat_weather', Mock(side_effect=[
        ({'risk_score': 60}, '高风险'), ({'risk_score': 15}, '低风险'),
    ]))

    assert client.get(f'/caregiver/pair/{pair.id}').status_code == 200
    assert DailyStatus.query.count() == 0
    assert _log_action(client, pair.id).status_code == 302
    first = DailyStatus.query.one()
    first_id = first.id
    assert first.risk_level is None
    pair.community_code = '迁入社区'
    db_session.commit()

    form = {'csrf_token': 'daily-csrf', 'short_code': pair.short_code}
    for path in paths:
        assert client.post(f'/action/{path}', data=form).status_code == 200
        db_session.rollback()
        snapshot = DailyStatus.query.one()
        assert (snapshot.id, snapshot.community_code, snapshot.risk_level) == (first_id, '登记社区', '高风险')
    assert snapshot.confirmed_at is not None and snapshot.help_flag
    assert snapshot.caregiver_note == '完成提醒'


def _race_first_daily_read(monkeypatch, app, on_miss):
    """用另一个应用上下文提交胜方，使两个文件 SQLite 会话都先看到缺行。"""
    find = care_activity.find_daily_status

    def interleaved(pair_id, day):
        first = find(pair_id, day)
        if first is None:
            connection = db.session.connection()
            with app.app_context():
                assert db.session.connection().connection.driver_connection is not connection.connection.driver_connection
                assert find(pair_id, day) is None
                on_miss(pair_id, day)
        return first

    monkeypatch.setattr(care_activity, 'find_daily_status', interleaved)


@pytest.mark.parametrize('saved_risk,available,expected', [
    (None, None, None), (None, '高风险', '高风险'), ('低风险', '高风险', '低风险'),
])
def test_concurrent_first_status_keeps_winner_and_other_writes(
    app, db_session, pair, monkeypatch, saved_risk, available, expected,
):
    def register_help(pair_id, day):
        db.session.add(DailyStatus(
            pair_id=pair_id, status_date=day, community_code='原登记社区', risk_level=saved_risk,
            help_flag=True, relay_stage='community', actions_done_count=2,
        ))
        db.session.commit()

    _race_first_daily_read(monkeypatch, app, register_help)
    load_risk = Mock(return_value='极高')
    with db_session.no_autoflush:
        # 同事务内另一个对象尚未写入，冲突恢复不能把它回滚掉。
        db_session.add(Debrief(date=STATUS_DATE, community_code='合成社区'))
        row, created = care_activity.get_or_create_daily_status(
            pair, STATUS_DATE, available_risk=available, load_initial_risk=load_risk,
        )
    row.caregiver_actions = '["remind"]'
    db_session.commit()

    assert not created
    assert load_risk.call_count == (1 if available is None else 0)
    saved = DailyStatus.query.one()
    assert (saved.risk_level, saved.community_code, saved.help_flag) == (expected, '原登记社区', True)
    assert (saved.relay_stage, saved.actions_done_count, saved.caregiver_actions) == ('community', 2, '["remind"]')
    assert Debrief.query.count() == 1


@pytest.mark.parametrize('blank', [None, ''], ids=['null', 'empty'])
@pytest.mark.parametrize('concurrent_risk', [None, '高风险'], ids=['still-blank', 'already-filled'])
def test_known_risk_fills_only_database_blank_and_keeps_pending_actions(app, db_session, pair, blank, concurrent_risk):
    cached = DailyStatus(pair_id=pair.id, status_date=STATUS_DATE, community_code=pair.community_code, risk_level=blank)
    db_session.add(cached)
    db_session.commit()
    assert cached.risk_level == blank

    with app.app_context():
        other = DailyStatus.query.one()
        other.help_flag = True
        if concurrent_risk:
            other.risk_level = concurrent_risk
        db.session.commit()

    with db_session.no_autoflush:
        cached.caregiver_actions = '["remind"]'
        row, created = care_activity.get_or_create_daily_status(pair, STATUS_DATE, available_risk='低风险')
        assert not created and row is cached
        assert row.risk_level == (concurrent_risk or '低风险')
        assert inspect(row).attrs.caregiver_actions.history.has_changes()

    with app.app_context():
        saved = DailyStatus.query.one()
        assert (saved.risk_level, saved.caregiver_actions, saved.help_flag) == (concurrent_risk or blank, None, True)
    db_session.commit()
    saved = DailyStatus.query.one()
    assert (saved.risk_level, saved.caregiver_actions, saved.help_flag) == (concurrent_risk or '低风险', '["remind"]', True)


def test_first_status_stays_in_callers_transaction(app, db_session, pair):
    row, created = care_activity.get_or_create_daily_status(pair, STATUS_DATE)
    row.help_flag = True
    db_session.flush()
    assert created
    with app.app_context():
        assert DailyStatus.query.count() == 0
    db_session.rollback()
    assert DailyStatus.query.count() == 0


def test_concurrent_status_preserves_unrelated_insert_error(app, db_session, pair, monkeypatch):
    def register_then_reject(pair_id, day):
        db.session.add(DailyStatus(pair_id=pair_id, status_date=day, community_code='原登记社区'))
        db.session.commit()
        db.session.connection().exec_driver_sql(
            "CREATE TRIGGER reject_status BEFORE INSERT ON daily_status "
            "BEGIN SELECT RAISE(ABORT, 'synthetic insert rejected'); END"
        )
        db.session.commit()

    _race_first_daily_read(monkeypatch, app, register_then_reject)
    with pytest.raises(IntegrityError, match='synthetic insert rejected'):
        care_activity.get_or_create_daily_status(pair, STATUS_DATE)
        db_session.flush()
    db_session.rollback()
    assert DailyStatus.query.one().community_code == '原登记社区'


@pytest.mark.parametrize('action', ['escalate', 'backup'])
def test_escalation_commit_failure_cannot_flash_success(app, client, db_session, pair, monkeypatch, action):
    monkeypatch.setattr(caregiver_service, 'load_heat_risk', lambda _: (None, None, None))
    monkeypatch.setitem(app.config, 'PROPAGATE_EXCEPTIONS', False)
    monkeypatch.setattr(db_session, 'commit', Mock(side_effect=RuntimeError('合成提交失败')))
    response = client.post(f'/pairs/{pair.id}/{action}', data={'csrf_token': 'daily-csrf'})

    assert response.status_code == 500
    with client.session_transaction() as session:
        assert not any(category == 'success' for category, _ in session.get('_flashes', []))
    db_session.rollback()
    assert DailyStatus.query.count() == 0


@pytest.mark.parametrize('role,paths', [
    ('caregiver', ('/pairs', '/caregiver')),
    ('community', ('/community', '/community/测试社区')),
])
def test_empty_care_pages_do_not_seed_demo_records(app, client, db_session, role, paths):
    app.config['DEMO_MODE'] = True
    user = User(username='daily-viewer', role=role, password_hash='unused', community='测试社区',
                authorized_community='测试社区' if role == 'community' else None)
    db_session.add_all([user, Community(name='测试社区')])
    db_session.commit()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True

    for path in paths:
        assert client.get(path).status_code == 200
        assert Pair.query.count() == 0
        assert DailyStatus.query.count() == 0
        assert CommunityDaily.query.count() == 0
