"""首页与老人页的用药提醒归属、判断顺序和事务回归。"""
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import event

from core.db_models import FamilyMember, MedicationReminder, User, WeatherData
from services.user import dashboard_service


@pytest.mark.parametrize(('route', 'own_condition'), [('/dashboard', True), ('/elder-mode', False)])
def test_reminders_read_owned_member_conditions_once(client, db_session, monkeypatch, tmp_path, route, own_condition):
    now = datetime(2026, 1, 15, 8)
    yesterday = now - timedelta(days=1)
    earlier_today = now - timedelta(hours=2)
    owner = User(username='reminder_owner', password_hash='unused', community='都昌', has_chronic_disease=own_condition)
    other = User(username='reminder_other', password_hash='unused')
    db_session.add_all([owner, other])
    db_session.flush()
    registered = FamilyMember(user_id=owner.id, name='合成已登记', chronic_diseases='["登记"]')
    legacy = FamilyMember(user_id=owner.id, name='合成旧格式', chronic_diseases='[]')
    blank = FamilyMember(user_id=owner.id, name='合成空串', chronic_diseases='')
    unset = FamilyMember(user_id=owner.id, name='合成未登记')
    removed = FamilyMember(user_id=owner.id, name='合成已删除', chronic_diseases='["登记"]')
    foreign = FamilyMember(user_id=other.id, name='合成外部成员', chronic_diseases='["登记"]')
    zero = FamilyMember(id=0, user_id=owner.id, name='合成旧编号')
    db_session.add_all([zero, registered, legacy, blank, unset, removed, foreign])
    db_session.flush()

    def reminder(name, member=None, **overrides):
        values = dict(user_id=owner.id, member_id=member.id if member is not None else None,
                      medicine_name=name, weather_triggers='{"high_aqi":1}', last_notified_at=yesterday)
        return MedicationReminder(**{**values, **overrides})

    db_session.add_all([
        reminder('本人'), reminder('同一成员甲', registered), reminder('他人成员', foreign),
        reminder('当天已提醒', registered, last_notified_at=earlier_today), reminder('慢病为空串', blank),
        reminder('同一成员乙', registered), reminder('停用', registered, is_active=False),
        reminder('旧空数组', legacy), reminder('成员已删除', removed), reminder('慢病未填', unset),
        reminder('未达阈值', registered, weather_triggers='{"high_aqi":100}'), reminder('旧零编号', zero),
        reminder('他人提醒', foreign, user_id=other.id),
        WeatherData(date=now.date(), location='都昌', temperature=25, is_extreme=False),
    ])
    owner_id, removed_id = owner.id, removed.id
    db_session.commit()

    # 仅在当前用例的临时库模拟旧版遗留引用，不改应用连接的外键设置。
    engine = db_session.get_bind()
    path = Path(engine.url.database)
    assert path.parent == tmp_path
    with closing(sqlite3.connect(path)) as imported, imported:
        imported.execute('PRAGMA foreign_keys=OFF')
        imported.execute('DELETE FROM family_members WHERE id = ?', (removed_id,))
        # 让 SQLite 可以倒序扫描。处理顺序须与原库默认建表时一致。
        imported.execute(
            'CREATE INDEX fixture_reverse_reminders ON medication_reminders (user_id, is_active, id DESC)'
        )

    with client.session_transaction() as session:
        session['_user_id'] = str(owner_id)
        session['_fresh'] = True
    monkeypatch.setattr(dashboard_service, 'today_local', now.date)
    monkeypatch.setattr(dashboard_service, 'utcnow', lambda: now.replace(tzinfo=timezone.utc))
    observation = {'data_source': 'QWeather', 'temperature': 25, 'temperature_max': 27,
                   'temperature_min': 22, 'humidity': 60, 'aqi': 40}
    monkeypatch.setattr(dashboard_service, 'get_weather_with_cache', lambda _: (observation, True))
    monkeypatch.setattr(dashboard_service, 'get_qweather_forecast_with_cache', lambda _, days: ([], False, {}))

    checked = []
    trigger = dashboard_service.reminder_triggered

    def record_check(row, weather):
        checked.append(row.medicine_name)
        return trigger(row, weather)

    monkeypatch.setattr(dashboard_service, 'reminder_triggered', record_check)
    expected_order = ['同一成员甲', '当天已提醒', '同一成员乙', '旧空数组', '未达阈值']
    changed = {'同一成员甲', '同一成员乙', '旧空数组'}
    if own_condition:
        expected_order = ['本人', *expected_order, '旧零编号']
        changed.update(('本人', '旧零编号'))

    reads = []
    commits = []

    def record_read(conn, cursor, statement, parameters, context, executemany):
        sql = ' '.join(statement.lower().split())
        if sql.startswith('select ') and (' from medication_reminders ' in sql or ' from family_members where ' in sql):
            reads.append((sql, parameters))

    def record_commit(session):
        commits.append(True)

    session = db_session()
    traces = []
    event.listen(engine, 'before_cursor_execute', record_read)
    event.listen(session, 'after_commit', record_commit)
    try:
        for expected_commits in (1, 0):
            checked.clear()
            reads.clear()
            commits.clear()
            response = client.get(route)
            assert response.status_code == 200
            assert checked == expected_order
            assert len(commits) == expected_commits
            traces.append(reads.copy())
    finally:
        event.remove(session, 'after_commit', record_commit)
        event.remove(engine, 'before_cursor_execute', record_read)

    db_session.expire_all()
    for row in MedicationReminder.query.all():
        expected = now if row.medicine_name in changed else yesterday
        if row.medicine_name == '当天已提醒':
            expected = earlier_today
        assert row.last_notified_at == expected, row.medicine_name
    for statements in traces:
        assert len(statements) == 1, [sql.split(' from ')[-1] for sql, _ in statements]
        sql, parameters = statements[0]
        assert ' from medication_reminders left outer join family_members ' in sql
        projection = sql.split(' from ')[0]
        assert 'family_members.chronic_diseases' in projection and 'family_members.name' not in projection
        assert parameters == (owner_id,)
