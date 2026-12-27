"""公开确认只统计同一张行动清单中的勾选项。"""
from datetime import timedelta
from io import BytesIO
from itertools import combinations
import json
import re

import pytest
from sqlalchemy import event
from werkzeug.datastructures import MultiDict

from core.db_models import CommunityDaily, DailyStatus, Pair, PairActionToken, UsageEvent, User
from core.security import hash_pair_token, hash_short_code
from core.time_utils import today_local, utcnow
from services.care_guidance import HEAT_RISK_LABELS, action_plan


@pytest.fixture(params=['short_code', 'token'])
def confirm_form(request, client, db_session, monkeypatch):
    user = User(username='synthetic-confirm', role='caregiver', password_hash='unused')
    db_session.add(user)
    db_session.flush()
    code, token = '27182818', 'synthetic-confirm-token'
    token_route = request.param == 'token'
    pair = Pair(caregiver_id=user.id, community_code='行动测试社区', elder_code='synthetic-confirm',
                short_code=code, short_code_hash=hash_short_code(code), status='active',
                short_code_expires_at=utcnow() + timedelta(days=-1 if token_route else 1))
    db_session.add(pair)
    db_session.flush()
    db_session.add(PairActionToken(pair_id=pair.id, token_hash=hash_pair_token(token),
                                   expires_at=utcnow() + timedelta(days=1)))
    db_session.commit()
    csrf = 'synthetic-confirm-csrf'
    with client.session_transaction() as state:
        state['_csrf_token'] = csrf
    monkeypatch.setattr('services.public_actions.get_weather_with_cache', lambda _: (None, False))
    return pair, f'/e/{token}/checkin' if token_route else '/action/confirm', {'short_code': code, 'csrf_token': csrf}


def test_empty_checkin_when_weather_is_missing(confirm_form, client):
    pair, path, form = confirm_form
    response = client.post(path, data=form)
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert '已提交今天的确认' in body and '这次没有勾选做过的事' in body
    assert '我很安全' not in body and '我做到一项' not in body
    assert '今天没有要勾的项目' in body and '提交今天的确认' in body
    row = DailyStatus.query.one()
    assert (row.pair_id, row.actions_done_count, row.risk_level) == (pair.id, 0, None)
    assert row.confirmed_at is not None and CommunityDaily.query.one().confirm_rate == 1
    assert json.loads(UsageEvent.query.filter_by(event_type='checkin_confirmed').one().meta_json) == {'actions_done_count': 0}
    assert (PairActionToken.query.one().used_at is not None) == path.startswith('/e/')


@pytest.mark.parametrize('display_label', HEAT_RISK_LABELS.values())
def test_displayed_subsets_remain_valid_after_weather_changes(confirm_form, client, monkeypatch, display_label):
    pair, path, form = confirm_form
    weather = {'data_source': 'QWeather', 'temperature': 29, 'temperature_max': 32,
               'temperature_min': 25, 'humidity': 65}
    label = display_label
    monkeypatch.setattr('services.public_actions.get_weather_with_cache', lambda _: (weather, True))
    monkeypatch.setattr('services.public_actions.assess_heat_weather', lambda *_: ({'risk_score': 0.6}, label))
    if path.startswith('/e/'):
        page = client.get(path.replace('/checkin', '/debrief'), query_string={'short_code': form['short_code']})
    else:
        page = client.post('/action', data=form)
    assert page.status_code == 200
    codes = re.findall(r'name="actions_done" value="([^"]+)"', page.get_data(as_text=True))
    assert codes == [item['id'] for item in action_plan(display_label)] and len(codes) == 3

    label = HEAT_RISK_LABELS['high'] if label == HEAT_RISK_LABELS['low'] else HEAT_RISK_LABELS['low']
    expected_events = []
    for size in range(1, len(codes) + 1):
        if size == len(codes):
            # 原清单全部选中提交时，外部天气甚至可能已经缺测。
            monkeypatch.setattr('services.public_actions.get_weather_with_cache', lambda _: (None, False))
        for chosen in combinations(reversed(codes), size):
            response = client.post(path, data={**form, 'actions_done': list(chosen)})
            assert response.status_code == 200
            shown = re.findall(r'name="actions_done" value="([^"]+)"', response.get_data(as_text=True))
            assert shown == ([item['id'] for item in action_plan(label)] if size < len(codes) else [])
            row = DailyStatus.query.filter_by(pair_id=pair.id, status_date=today_local()).one()
            assert row.actions_done_count == size and row.confirmed_at is not None
            expected_events.append({'actions_done_count': size})
    events = UsageEvent.query.filter_by(event_type='checkin_confirmed', pair_id=pair.id).order_by(UsageEvent.id).all()
    assert [json.loads(row.meta_json) for row in events] == expected_events


@pytest.mark.parametrize('existing', [False, True])
def test_invalid_selection_preserves_pair_status_token_and_events(confirm_form, client, db_session, existing):
    pair, path, form = confirm_form
    if existing:
        db_session.add(DailyStatus(pair_id=pair.id, status_date=today_local(), community_code=pair.community_code,
                                   actions_done_count=2, help_flag=True, confirmed_at=utcnow() - timedelta(hours=1)))
        db_session.commit()
    known = action_plan(HEAT_RISK_LABELS['low'])[0]['id']
    other_plan = action_plan(HEAT_RISK_LABELS['high'])[0]['id']
    invalid = [
        ['合成未列行动'], [''], [known + ' '], [known + '合成' * 200], [known, known], [known, other_plan],
        [(BytesIO(b'synthetic'), 'synthetic.txt')], [known, (BytesIO(b'synthetic'), 'synthetic.txt')],
    ]
    writes = []

    def record_write(_conn, _cursor, statement, *_):
        if statement.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')):
            writes.append(statement.split()[0])

    engine = db_session.get_bind()
    event.listen(engine, 'before_cursor_execute', record_write)
    try:
        for values in invalid:
            data = MultiDict(form)
            data.setlist('actions_done', values)
            response = client.post(path, data=data, follow_redirects=True)
            assert [hop.status_code for hop in response.history] == [302]
            page = response.get_data(as_text=True)
            assert '行动选项无效' in page and '合成未列行动' not in page and 'synthetic.txt' not in page
        response = client.post(path, data={**form, 'short_code': '00000000', 'actions_done': '合成未列行动'},
                               follow_redirects=True)
        assert '短码无效或已失效' in response.get_data(as_text=True)
        assert '行动选项无效' not in response.get_data(as_text=True)
    finally:
        event.remove(engine, 'before_cursor_execute', record_write)
    assert writes == []
    db_session.expire_all()
    assert pair.last_active_at is None and PairActionToken.query.one().used_at is None
    assert UsageEvent.query.count() == CommunityDaily.query.count() == 0
    row = DailyStatus.query.one_or_none()
    if existing:
        assert row.actions_done_count == 2 and row.help_flag and row.confirmed_at is not None
    else:
        assert row is None


def test_help_can_be_requested_without_confirming_or_promising_delivery(confirm_form, client):
    _, path, form = confirm_form
    posted = client.post(path.replace('/confirm', '/help').replace('/checkin', '/help'), data=form)
    assert posted.status_code == 200
    body = posted.get_data(as_text=True)
    assert 'href="#ask-for-help"' in body and 'id="ask-for-help"' in body and '我需要帮忙' in body
    assert '求助已记下' in body and '家人有没有看到，请直接打电话确认' in body
    assert '照护人将收到' not in body and '家人那边会看到' not in body
    assert not DailyStatus.query.one().confirmed_at and DailyStatus.query.one().help_flag
    assert UsageEvent.query.filter_by(event_type='checkin_confirmed').count() == 0
