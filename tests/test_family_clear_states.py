"""家属看到的求助、确认、时间和回答必须能追溯到对应状态。"""
from datetime import date, datetime, timedelta, timezone

import pytest
from flask import g

from core.db_models import DailyStatus, Debrief, Pair, User
from core.security import hash_short_code
from core.time_utils import today_local, utcnow
from services.user import caregiver_service as care


def _login(client, user):
    # 用例在同一个应用上下文里切换账号，先丢弃上次请求缓存的身份。
    g.pop('_login_user', None)
    with client.session_transaction() as session:
        session.clear()
        session['_user_id'] = f'{user.id}:1'
        session['_fresh'] = True
        session['_csrf_token'] = 'care-state'


def _pair(db_session, user_id, code):
    pair = Pair(caregiver_id=user_id, community_code='都昌', location_query='都昌',
                elder_code=f'care-{code}', short_code=code, short_code_hash=hash_short_code(code),
                status='active', created_at=utcnow(), last_active_at=utcnow())
    db_session.add(pair)
    db_session.flush()
    return pair


@pytest.fixture
def family(client, db_session, monkeypatch, app):
    monkeypatch.setitem(app.config, 'APP_TIMEZONE', 'Asia/Shanghai')
    user = User(username='family-status', role='caregiver')
    user.set_password('synthetic-family-status')
    db_session.add(user)
    db_session.flush()
    pair = _pair(db_session, user.id, '62583210')
    status = DailyStatus(pair_id=pair.id, status_date=today_local(), community_code='都昌',
                         help_flag=True, relay_stage='caregiver', caregiver_note='旧版备注不得回显')
    db_session.add(status)
    db_session.commit()
    _login(client, user)
    monkeypatch.setattr(care, 'resolve_location', lambda *args, **kwargs: {'location_code': ''})
    monkeypatch.setattr(care, '_load_daily_risk_snapshot', lambda: None)
    return pair, status


def test_help_first_without_false_checkin_or_contact(client, db_session, family):
    pair, status = family
    other = _pair(db_session, pair.caregiver_id, '62583211')
    db_session.commit()
    response = client.get('/pairs')
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert body.index('家人发来了求助。') < body.index(pair.short_code) < body.index(other.short_code)
    assert '今天做了哪些事，还没有记录。' in body
    assert '超时未响应' not in body and '今天还没回应' not in body
    assert '记下要联系备选联系人' in body
    assert '也可能留下访问记录' in body

    status.confirmed_at = utcnow()
    status.actions_done_count = 1
    db_session.commit()
    body = client.get('/pairs').get_data(as_text=True)
    assert '家人发来了求助。' in body and '已确认做过至少一项' in body


def test_debrief_only_visible_to_current_owner_with_daily_consent(client, db_session, family):
    pair, status = family
    today = today_local()
    record = Debrief(pair_id=pair.id, date=today, community_code=pair.community_code,
                     owner_user_id=pair.caregiver_id, origin_pair_id=pair.id,
                     question_1='部分完成', question_2='邻里', question_3='需要', difficulty='用品不足')
    db_session.add(record)
    db_session.commit()
    detail = f'/caregiver/pair/{pair.id}'

    def html():
        response = client.get(detail)
        assert response.status_code == 200
        return response.get_data(as_text=True)

    assert '用品不足' not in html()
    status.debrief_optin = True
    db_session.commit()
    body = html()
    assert '用品不足' in body and '旧版备注不得回显' not in body
    assert 'name="caregiver_note"' not in body
    record.question_1 = '未核准答案'
    db_session.commit()
    body = html()
    assert '未核准答案' not in body and '用品不足' not in body
    record.question_1 = '完成'
    status.debrief_optin = False
    db_session.commit()
    assert '用品不足' not in html()
    status.debrief_optin = True
    status.caregiver_note = '请来看看我'
    admin = User(username='family-review-admin', role='admin')
    admin.set_password('synthetic-family-admin')
    db_session.add(admin)
    db_session.commit()
    assert '请来看看我' in html()
    _login(client, admin)
    body = html()
    assert '用品不足' not in body and '请来看看我' not in body


def test_closed_actions_leave_historical_notes_untouched(client, db_session, family):
    pair, status = family
    url = f'/caregiver/pair/{pair.id}/action-log'
    form = {'csrf_token': 'care-state', 'caregiver_actions': 'remind'}
    for invalid in ({'caregiver_note': '不应记录'}, {'caregiver_actions': '未知'},
                    {'caregiver_actions': ['neighbor', 'neighbor']}, {'unexpected': '附加内容'}):
        assert client.post(url, data={**form, **invalid}).status_code == 302
        db_session.expire_all()
        assert status.caregiver_actions is None
        assert status.caregiver_note == '旧版备注不得回显'
    assert client.post(url, data=form).status_code == 302
    db_session.expire_all()
    assert status.caregiver_actions == '["remind"]'
    assert status.caregiver_note == '旧版备注不得回显'


def test_local_record_day_and_actual_timestamp_stay_distinct(app, monkeypatch):
    monkeypatch.setitem(app.config, 'APP_TIMEZONE', 'Asia/Shanghai')
    midnight = datetime(2026, 12, 31, 16, 5, tzinfo=timezone.utc)
    assert care._care_time(midnight, same_day=date(2026, 12, 31)) == '2027年1月1日 00:05'
    assert care._care_time(midnight.replace(tzinfo=None), same_day=date(2027, 1, 1)) == '00:05'
    assert care._care_time(midnight + timedelta(days=1), same_day=date(2027, 1, 1)) == '1月2日 00:05'


def test_stale_followup_button_cannot_record_another_stage(client, db_session, family):
    pair, status = family
    path = f'/pairs/{pair.id}/escalate'
    snapshot = f'{today_local().isoformat()}:caregiver'
    body = client.get('/pairs').get_data(as_text=True)
    assert f'name="relay_snapshot" value="{snapshot}"' in body
    detail = client.get(f'/caregiver/pair/{pair.id}').get_data(as_text=True)
    assert f'name="relay_snapshot" value="{snapshot}"' in detail
    assert '勾选做过的事：</span>暂无记录' in detail
    assert body.count('记下要联系备选联系人') == 1
    assert '已联系备选联系人' not in body
    for token in ('2000-01-01:caregiver', snapshot, snapshot):
        assert client.post(path, data={'csrf_token': 'care-state', 'relay_snapshot': token}).status_code == 302
        db_session.expire_all()
        assert status.relay_stage == ('backup' if token == snapshot else 'caregiver')
