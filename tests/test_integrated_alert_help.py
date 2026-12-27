"""求助无需天气、地图或外部渠道。所有响应和家庭均为合成夹具。"""

from datetime import timedelta
from types import SimpleNamespace

import pytest


@pytest.fixture
def household(app, db_session, client, monkeypatch):
    from core.db_models import Pair, User
    from core.security import hash_short_code
    from core.time_utils import utcnow

    def blocked(*args, **kwargs):
        pytest.fail("求助链路不应联网或依赖天气查询")

    monkeypatch.setattr("requests.sessions.Session.request", blocked)
    monkeypatch.setattr("services.public_service._build_action_context", blocked)
    monkeypatch.setattr("services.public_service.get_weather_with_cache", blocked)
    monkeypatch.setattr("services.public_service.active_cooling_resources_query", blocked)
    app.config["FEATURE_NOTIFICATIONS"] = True
    user = User(username="synthetic-account", role="user", password_hash="unused",
                push_enabled=True, wxpusher_uid="synthetic-recipient")
    db_session.add(user)
    db_session.flush()
    code = "10591723"
    pair = Pair(caregiver_id=user.id, community_code="都昌", location_query="禁止出站的模拟地址",
                elder_code="synthetic-id", short_code=code, short_code_hash=hash_short_code(code),
                short_code_expires_at=utcnow() + timedelta(days=1), is_test=False, status="active")
    db_session.add(pair)
    db_session.commit()
    with client.session_transaction() as session:
        session["_csrf_token"] = "test-csrf"
        session["pair_session_id"] = pair.id
        session["pair_session_code"] = code
    return SimpleNamespace(pair=pair, user=user, data={"csrf_token": "test-csrf", "short_code": code})


@pytest.mark.parametrize("json", [True, False])
@pytest.mark.parametrize("mode", ["offline", "unknown", "refused", "confirmed", "audit_fail"])
def test_help_bypasses_weather_and_survives_outage(
        household, client, db_session, monkeypatch, caplog, json, mode):
    from core.db_models import ActionEvent, AlertDelivery, DailyStatus, Notification, WeatherAlert

    sent = []
    secret = "synthetic-error-not-for-storage"

    def send(uid, **kwargs):
        assert ActionEvent.query.filter_by(pair_id=household.pair.id, stage="help_requested").count() == 1
        assert household.pair.location_query not in repr(kwargs)
        sent.append(uid)
        if mode == "offline":
            raise RuntimeError(secret)
        target = "other" if mode == "unknown" else uid
        code = 1111 if mode == "refused" else 1000
        return {"ok": True, "raw": {"code": 1000, "data": [{"uid": target, "code": code}]}}

    def fail(*_args):
        raise ValueError(secret)

    monkeypatch.setattr("services.push.wxpusher.send", send)
    if mode == "audit_fail":
        monkeypatch.setattr("services.push.dispatch._generate_delivery_token", fail)
        monkeypatch.setattr("services.public_service._refresh_community_daily", fail)
    response = client.post("/action/help", data=household.data,
                           headers={"Accept": "application/json" if json else "text/html"})
    assert response.status_code == 200
    if json:
        assert response.get_json()["state"]["help_requested"] is True
        assert "已记录求助" in response.get_json()["message"]
    else:
        assert "已记录求助" in response.get_data(as_text=True)
    assert sent == ["synthetic-recipient"]
    assert Notification.query.filter_by(category="help_requested").count() == 1
    assert DailyStatus.query.one().help_flag is True
    assert secret not in caplog.text
    if mode == "audit_fail":
        assert not WeatherAlert.query.count() and not AlertDelivery.query.count()
        return
    alert = WeatherAlert.query.one()
    assert alert.location == "家庭求助" and not alert.is_official
    delivery = AlertDelivery.query.one()
    assert delivery.status == ("sent" if mode == "confirmed" else "failed")
    assert delivery.error == (None if mode == "confirmed" else "delivery_failed")


@pytest.mark.parametrize("field", ["is_test", "elder_code", "location_query", "community_code", "username"])
def test_qa_help_stays_in_app(household, client, db_session, monkeypatch, field):
    from core.db_models import AlertDelivery, DailyStatus

    target = household.user if field == "username" else household.pair
    setattr(target, field, True if field == "is_test" else "qa_check")
    db_session.commit()
    monkeypatch.setattr("services.push.wxpusher.send", lambda *a, **kw: pytest.fail("演练不外发"))
    response = client.post("/action/help", data=household.data, headers={"Accept": "application/json"})
    assert response.status_code == 200
    assert not AlertDelivery.query.count()
    assert DailyStatus.query.one().help_flag is True


def _button(client, name, body):
    return client.post('/action/' + name, json=body,
                       headers={'X-CSRF-Token': 'test-csrf', 'X-Requested-With': 'fetch',
                                'Accept': 'application/json'}, follow_redirects=False)


def test_help_button_and_status_are_json_and_bound_to_current_request(client, household, monkeypatch):
    from core.db_models import ActionEvent
    from services.action_events import record_event

    sent = []
    monkeypatch.setattr('services.public_service._notify_help_requested', lambda pair: sent.append(True))
    pair = household.pair
    data = {'short_code': pair.short_code, 'token': ''}
    answer = _button(client, 'help', data)
    assert answer.status_code == 200 and answer.is_json
    body = answer.get_json()
    assert body['ok'] and body['state']['help_requested'] and not body['state']['help_acknowledged']
    assert 'no-store' in answer.headers['Cache-Control'] and len(body['help_ref']) == 32
    assert _button(client, 'help', data).get_json()['help_ref'] == body['help_ref']
    assert len(sent) == 1 and ActionEvent.query.filter_by(stage='help_requested').count() == 1
    polling = {**data, 'day': body['day'], 'help_ref': body['help_ref']}
    assert not _button(client, 'state', polling).get_json()['state']['help_acknowledged']
    record_event(pair, 'help_acknowledged', 'caregiver', 'manual', help_ref=body['help_ref'])
    assert _button(client, 'state', polling).get_json()['state']['help_acknowledged']
    record_event(pair, 'closed', 'caregiver', 'manual', help_ref=body['help_ref'])
    later = _button(client, 'help', data).get_json()
    assert len(sent) == 2 and later['help_ref'] != body['help_ref']
    assert not later['state']['help_acknowledged'] and not later['state']['closed']
    assert _button(client, 'state', polling).status_code == 409
    assert _button(client, 'state', {**polling, 'day': '2000-01-01'}).status_code == 400


@pytest.mark.parametrize('value', ['', 'wrong', ['10591723'], 10591723, None, '10591723     '])
def test_json_help_no_redirect_or_side_effect_with_wrong_binding(value, client, household, monkeypatch):
    from core.db_models import ActionEvent
    monkeypatch.setattr('services.public_service._notify_help_requested', lambda p: pytest.fail('不得发送'))
    answer = _button(client, 'help', {'short_code': value})
    assert answer.status_code in (400, 429) and answer.is_json and not answer.get_json().get('ok')
    assert ActionEvent.query.filter_by(stage='help_requested').count() == 0


def test_confirm_json_and_debrief_only_accept_closed_choices(client, household, monkeypatch):
    from core.db_models import ActionEvent, Debrief
    from services import public_service as public
    data = {'short_code': household.pair.short_code, 'token': ''}

    def context(pair, day):
        return public._get_or_create_daily_status(pair, day, '高风险'), [], [], None, None, None, []

    monkeypatch.setattr(public, '_build_action_context', context)
    response = _button(client, 'confirm', {**data, 'actions_done': ['hydrate', 'hydrate']})
    assert response.status_code == 200 and response.is_json
    assert response.get_json()['actions_done_count'] == 1
    assert response.get_json()['state']['self_reported'] is True
    assert _button(client, 'select', {**data, 'action_id': '无效输入'}).status_code == 400
    assert ActionEvent.query.filter_by(stage='action_selected').count() == 0
    for field in ('question_1', 'question_2', 'question_3', 'difficulty', 'notes'):
        result = client.post('/action/debrief', data={**household.data, field: '不接收的输入'},
                             headers={'Accept': 'application/json'})
        assert result.status_code == 400
    assert Debrief.query.count() == 0
    result = client.post('/action/debrief', data={**household.data, 'question_3': '需要', 'difficulty': '往返不便'})
    assert result.status_code == 200
    assert Debrief.query.one().difficulty == '往返不便' and Debrief.query.one().pair_id is None
    assert ActionEvent.query.filter_by(stage='help_requested').count() == 0
    assert 'name="difficulty"' in result.text and 'textarea class="form-control" name="difficulty"' not in result.text


@pytest.mark.parametrize('as_json', [True, False])
def test_first_help_receipt_cannot_follow_new_round_during_notification(household, client, monkeypatch, as_json):
    from core.db_models import ActionEvent
    from core.time_utils import utcnow
    from services import action_events as events

    instant = utcnow()
    monkeypatch.setattr(events, 'utcnow', lambda: instant)
    refs = []

    def another_tab(pair):
        old = events.help_round_ref(pair)
        events.record_event(pair, 'help_acknowledged', 'caregiver', 'manual', help_ref=old)
        events.record_page_help(pair, 'web_shortcode')
        new = events.help_round_ref(pair)
        refs.extend([old, new])
        events.record_event(pair, 'help_acknowledged', 'caregiver', 'manual', help_ref=new)

    monkeypatch.setattr('services.public_service._notify_help_requested', another_tab)
    response = client.post('/action/help', data=household.data,
                           headers={'Accept': 'application/json' if as_json else 'text/html'})
    assert len(refs) == 2 and refs[0] != refs[1]
    assert ActionEvent.query.filter_by(stage='help_requested').count() == 2
    if as_json:
        assert response.status_code == 409
        assert response.get_json() == {'ok': False, 'error': 'refresh_required'}
        assert 'no-store' in response.headers['Cache-Control']
    else:
        text = response.get_data(as_text=True)
        assert '请直接打电话核对本次求助' in text
        assert '照护人已确认收到' not in text
    assert refs[1] not in response.get_data(as_text=True)


def test_event_receipt_requires_real_request_and_key(app, household, monkeypatch):
    from services import action_events as events
    from services.elder_actions import help_snapshot

    pair = household.pair
    event = events.record_page_help(pair, 'web_shortcode')
    assert help_snapshot(pair, event=event)['ok']
    assert not help_snapshot(pair, event=SimpleNamespace(local_date=event.local_date))['ok']
    monkeypatch.setitem(app.config, 'SECRET_KEY', None)
    assert not help_snapshot(pair, event=event)['ok']
    assert not help_snapshot(pair)['ok']
