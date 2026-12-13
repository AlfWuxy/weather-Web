"""用固定时钟和合成快照验证推送。网络、地址解析与投递全部替换为本地函数。"""

from datetime import datetime, timedelta, timezone
import hashlib
from itertools import permutations
import json
from types import SimpleNamespace

import pytest


NOW = datetime(2026, 7, 12, 15, 30, tzinfo=timezone.utc)
POINT = "116.20,29.27"
SITE = hashlib.sha256(POINT.encode()).hexdigest()
CREDITS = ["https://example.invalid/source", "资料可能有延迟，请核对气象部门最新消息。"]


def _clock(minutes):
    return (NOW + timedelta(minutes=minutes)).isoformat()


def _weather(**values):
    return {
        "data_source": "QWeather", "is_mock": False, "location": "都昌县",
        "temperature": 20, "observed_at": _clock(0), "weather_point_hash": SITE,
        "temperature_min": 20, "temperature_max": 35, "temperature_estimated": False,
        "temperature_range_source": "daily", "temperature_range_date": "2026-07-12",
        "temperature_range_updated_at": _clock(-120), **values,
    }


def _row(code, **values):
    return {
        "id": code, "message_type": "alert", "supersedes": [], "title": f"大风预警{code}",
        "type": "大风", "level": "蓝色", "severity": "Minor", "urgency": "Expected",
        "certainty": "Unknown", "sender": "合成气象台", "text": "请留意天气变化。",
        "instruction": "关注沿途天气。", "issued_time": _clock(-20), "start_time": _clock(-10),
        "onset_time": _clock(35), "end_time": _clock(120), **values,
    }


def _snapshot(*messages, at=NOW):
    from services.weather_alerts import current_snapshot

    return current_snapshot(
        {"zero": not messages, "attributions": CREDITS, "messages": list(messages)},
        at, at, at + timedelta(minutes=20),
    )


def _pair(session, user_id, number=1, **extra):
    from core.db_models import Pair

    pair = Pair(caregiver_id=user_id, elder_code=f"sample-{number}", short_code=f"11000{number}",
                status="active", community_code="都昌县", location_query="不应外发的街道详情", **extra)
    session.add(pair)
    session.flush()
    return pair


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def fail(*_a, **_k):
        pytest.fail("禁止网络请求")

    monkeypatch.setattr("requests.sessions.Session.request", fail)


@pytest.fixture
def trial(app, db_session, monkeypatch):
    from core.db_models import User
    from services.push import dispatch

    app.config.update(DEMO_MODE=False, QWEATHER_CANONICAL_LOCATION=POINT)
    user = User(username="sample-account", password_hash="unused", push_enabled=True,
                wxpusher_uid="sample-subscription")
    db_session.add(user)
    db_session.flush()
    pair = _pair(db_session, user.id)
    db_session.commit()
    state = SimpleNamespace(user=user, pair=pair, sent=[], weather=None, weather_reads=0, result={"ok": True},
                            snapshot=_snapshot(_row("A")), run=dispatch.dispatch_alerts)

    def resolve(*args, **kwargs):
        pytest.fail("不得将家庭地点送入地址解析")

    def lookup(location):
        assert location == POINT
        return state.snapshot

    def weather(location):
        assert location == "都昌县"
        state.weather_reads += 1
        return state.weather, False

    def send(uid, **kwargs):
        state.sent.append((uid, kwargs))
        return state.result

    monkeypatch.setattr("services.location_resolver.resolve_location", resolve)
    monkeypatch.setattr(dispatch, "get_qweather_forecast_with_cache", lambda *a, **kw: ([], False, {}))
    monkeypatch.setattr(dispatch, "get_warning_snapshot", lookup)
    monkeypatch.setattr(dispatch, "get_weather_with_cache", weather)
    monkeypatch.setattr(dispatch, "wxpusher_send", send)
    return state


def test_multiple_hazards_keep_sources_and_clocks_in_one_delivery(trial, db_session):
    from core.db_models import AlertDelivery, UsageEvent, WeatherAlert

    _pair(db_session, trial.user.id, 2).community_code = "徐家湾"
    db_session.commit()
    trial.snapshot = _snapshot(
        _row("A", text="风" * 300 + "原文末尾"),
        _row("B", title="暴雨红色预警", level="红色", severity="Extreme", sender="第二合成气象台",
             start_time=_clock(15), instruction="请核对道路通行情况。"),
    )
    stats = trial.run(NOW)
    assert stats["sent"] == stats["locations"] == stats["deliveries"] == 1
    _, message = trial.sent[0]
    assert "暴雨红色预警" in message["title"] and "尚未生效" in message["title"]
    text = message["content"]
    assert text.index("暴雨红色预警") < text.index("大风预警A")
    for required in [
        "都昌县参考点", "北京时间", "已生效", "原文末尾", "请核对道路通行情况。",
        "07月12日 23:10 发布", "07月12日 23:45", "07月13日 00:05", "07月13日 01:30",
        "合成气象台", "第二合成气象台", "QWeather", *CREDITS,
    ]:
        assert required in text
    assert text.count(CREDITS[0]) == 1
    alert = WeatherAlert.query.one()
    assert AlertDelivery.query.one().pair_id is None
    assert UsageEvent.query.one().member_id is None
    archived = json.dumps(message, ensure_ascii=False) + alert.description + alert.location
    for private in ("不应外发", "sample-account", "sample-subscription", "徐家湾", POINT):
        assert private not in archived
    assert trial.run(NOW + timedelta(minutes=16))["sent"] == 0


def test_warning_order_is_independent_of_input_order():
    from services.push.dispatch import _build_notice

    rows = [_row("A"), _row("B", severity="Severe"), _row("C", urgency="Immediate")]
    rendered = [_build_notice(_snapshot(*order), None, NOW) for order in permutations(rows)]
    assert len(set(rendered)) == 1 and "大风预警C" in rendered[0].title


def test_update_not_lost_cancel_and_expiry_do_not_repeat(trial):
    a, b = _row("A"), _row("B")
    trial.snapshot = _snapshot(a, b)
    assert trial.run(NOW)["sent"] == 1
    trial.snapshot = _snapshot(b, a)
    assert trial.run(NOW)["sent"] == 0
    update = _row("C", message_type="update", supersedes=["A"], level="橙色",
                  severity="Severe", end_time=_clock(7))
    trial.snapshot = _snapshot(b, update, a)
    assert trial.run(NOW)["sent"] == 1
    update_text = trial.sent[-1][1]["content"]
    assert "大风预警C" in update_text and "更新" in update_text and "大风预警A" not in update_text
    assert trial.run(NOW + timedelta(minutes=7))["sent"] == 0
    cancel = _row("D", message_type="cancel", supersedes=["C"])
    trial.snapshot = _snapshot(a, b, update, cancel)
    assert trial.run(NOW)["sent"] == 0
    trial.snapshot = _snapshot(a, update, cancel)
    trial.weather = _weather(temperature_max=32)
    assert trial.snapshot["status"] == "ended" and trial.run(NOW)["sent"] == 0
    assert len(trial.sent) == 2


def test_expired_cache_or_message_cannot_be_first_delivery(trial):
    trial.snapshot = _snapshot(_row("A", end_time=_clock(5)))
    assert trial.run(NOW + timedelta(minutes=5))["sent"] == 0
    trial.snapshot = _snapshot(_row("B"))
    assert trial.run(NOW + timedelta(minutes=20))["sent"] == 0
    assert trial.run(NOW - timedelta(seconds=1))["sent"] == 0
    assert not trial.sent


def test_failed_transport_does_not_mark_success_or_record_details(trial):
    from core.db_models import AlertDelivery, UsageEvent

    trial.result = {"ok": False, "error": "不应保存的详细回执"}
    assert trial.run(NOW)["failed"] == 1
    assert AlertDelivery.query.one().error == "delivery_failed"
    trial.result = {"ok": True}
    assert trial.run(NOW)["sent"] == 1
    assert trial.run(NOW)["sent"] == 0
    assert UsageEvent.query.filter_by(event_type="push_sent").count() == 1


@pytest.mark.parametrize("status", ["unavailable", "empty", "ended"])
def test_independent_temperature_reminder_never_impersonates_an_alert(status, trial):
    if status == "unavailable":
        trial.snapshot = {"status": status, "warnings": [], "changes": [], "attributions": []}
    elif status == "empty":
        trial.snapshot = _snapshot()
    else:
        trial.snapshot = _snapshot(_row("A", urgency="Past"))
    trial.weather = _weather(temperature_min=5)
    assert trial.run(NOW)["sent"] == 1
    message = trial.sent[0][1]
    assert "站内" in message["title"] and "寒潮" not in message["content"]
    for item in ("35°C", "5°C", "QWeather", "07月12日"):
        assert item in message["content"]
    assert ("无法核实官方预警" in message["content"]) == (status == "unavailable")
    assert ("没有返回预警" in message["content"]) == (status == "empty")
    assert (CREDITS[1] in message["content"]) == (status != "unavailable")
    assert "大风预警A" not in message["content"]


@pytest.mark.parametrize("change", [
    {"is_mock": True}, {"is_stale": True}, {"is_demo": True}, {"source": "Other"},
    {"location": "村庄"}, {"weather_point_hash": "bad"}, {"temperature_estimated": True},
    {"temperature_range_date": "2026-07-13"}, {"temperature_range_source": "hourly"},
    {"temperature_range_updated_at": _clock(-721)}, {"temperature_range_updated_at": _clock(1)},
    {"temperature_min": 36}, {"temperature_min": False}, {"temperature_max": float("inf")},
    {"temperature_max": "39"}, {"is_mock": None}, {"temperature_range_updated_at": _clock(-720)},
    {"temperature_min": "-Infinity"}, {"temperature_min": None}, {"temperature_max": 10**800},
])
def test_invalid_daily_signals_do_not_trigger(db_session, change):
    from services.push.dispatch import _threshold_alert

    assert _threshold_alert(_weather(**change), NOW) is None


def test_forecast_and_current_temperature_have_independent_clocks(db_session):
    from services.push.dispatch import _threshold_alert

    legacy = {"update_time": _clock(0), "temperature": 35, "data_source": "QWeather", "is_mock": False,
              "temperature_max": 44, "temperature_min": 0, "location": "都昌县"}
    assert _threshold_alert(legacy, NOW) is None
    current = dict(legacy, observed_at=_clock(0), weather_point_hash=SITE)
    assert "44°C" not in _threshold_alert(current, NOW)[2]
    for bad in [None, "2026-07-12 23:30", "2026-07-12T23:30-00:00", _clock(-121), _clock(1)]:
        assert _threshold_alert(dict(current, observed_at=bad), NOW) is None
    assert _threshold_alert(current, NOW + timedelta(minutes=30)) is None
    assert _threshold_alert(_weather(temperature=5, temperature_range_source="hourly"), NOW)[0] == "cold_threshold"
    assert _threshold_alert(_weather(observed_at=None, temperature_range_updated_at=_clock(-719)), NOW)[0] == "heat_threshold"
    assert _threshold_alert(_weather(temperature=35, observed_at=None, update_time=_clock(0),
                                     temperature_max=34), NOW) is None


@pytest.mark.parametrize("setting", [
    {"alert_enabled": False}, {"privacy_level": "private"}, {"quiet_hours": "22:00-07:00"},
    {"quiet_hours": "未确认"}, {"contact_prefs": "invalid"},
    {"contact_prefs": json.dumps({"notify_family": False, "channels": ["微信"]})},
    {"contact_prefs": json.dumps({"notify_family": True, "channels": ["邮件"]})},
])
def test_family_opt_out_blocks_even_official_messages(trial, db_session, setting):
    from core.db_models import FamilyMember, FamilyMemberProfile

    member = FamilyMember(user_id=trial.user.id, name="示例")
    db_session.add(member)
    db_session.flush()
    trial.pair.member_id = member.id
    db_session.add(FamilyMemberProfile(member_id=member.id, **setting))
    db_session.commit()
    assert trial.run(NOW)["deliveries"] == 0 and not trial.sent


def test_revocation_during_snapshot_load_stops_delivery(trial, db_session, monkeypatch):
    from services.push import dispatch

    def revoke(_):
        trial.user.push_enabled = False
        db_session.commit()
        return trial.snapshot

    monkeypatch.setattr(dispatch, "get_warning_snapshot", revoke)
    assert trial.run(NOW)["deliveries"] == 0 and not trial.sent


def test_demo_unknown_places_and_test_accounts_do_not_receive_push(trial, app, db_session):
    app.config["DEMO_MODE"] = True
    assert trial.run(NOW)["sent"] == 0
    app.config["DEMO_MODE"] = False
    trial.pair.community_code = "北京"
    db_session.commit()
    assert trial.run(NOW)["sent"] == 0
    trial.pair.community_code = "都昌"
    trial.user.username = "qa_trial"
    db_session.commit()
    assert trial.run(NOW)["sent"] == 0 and not trial.sent


def test_nested_gateway_failure_retries_and_false_receipts_are_discarded(trial):
    trial.result = {"ok": True, "raw": {"data": [{"status": "failed", "code": 500}]}}
    assert trial.run(NOW)["failed"] == 1
    trial.result = {"ok": True, "raw": {"data": [{"uid": "other", "status": "success", "code": 1000}]}}
    assert trial.run(NOW)["failed"] == 1
    trial.result = {"ok": True, "raw": {"data": [{"uid": "sample-subscription", "status": "success", "code": 1000}]}}
    assert trial.run(NOW)["sent"] == 1
    assert trial.run(NOW)["deliveries"] == 0


def test_overlapping_dispatches_share_one_slot(trial, monkeypatch):
    from services.push import dispatch

    overlap = []

    def send(*_a, **_kwargs):
        if overlap:
            pytest.fail("重复任务不应再次发送")
        overlap.append(None)
        overlap[0] = trial.run(NOW)
        return {"ok": True}

    monkeypatch.setattr(dispatch, "wxpusher_send", send)
    assert trial.run(NOW)["sent"] == 1
    assert overlap[0]["skipped"] == "dispatcher_busy"
    assert overlap[0]["deliveries"] == 0
    assert "skipped" not in trial.run(NOW)


def test_each_subscriber_sees_only_changes_to_their_own_batch(trial, db_session):
    from core.db_models import User

    a = _row("A", urgency="Immediate")
    trial.snapshot = _snapshot(a)
    assert trial.run(NOW)["sent"] == 1
    other = User(username="second-account", password_hash="unused", push_enabled=True,
                 wxpusher_uid="second-subscription")
    db_session.add(other)
    db_session.flush()
    _pair(db_session, other.id, 2)
    db_session.commit()
    trial.snapshot = _snapshot(a, _row("B"))
    assert trial.run(NOW)["sent"] == 2
    bodies = {uid: data["content"] for uid, data in trial.sent[1:]}
    assert "大风预警A" in bodies["second-subscription"]
    assert "大风预警A" not in bodies["sample-subscription"]
    assert all("大风预警B" in text for text in bodies.values())
    assert trial.run(NOW)["sent"] == 0
    assert trial.weather_reads == 1
    trial.weather = _weather(temperature_max=39)
    assert trial.run(NOW)["sent"] == 2
    assert trial.weather_reads == 2


def test_same_identifier_escalation_and_exact_success_window(trial):
    assert trial.run(NOW)["sent"] == 1
    upgrade = _row("A", severity="Extreme", level="红色", end_time=_clock(600))
    trial.snapshot = _snapshot(upgrade)
    assert trial.run(NOW)["sent"] == 1
    later = NOW + timedelta(hours=6)
    trial.snapshot = _snapshot(upgrade, at=later)
    assert trial.run(later)["sent"] == 0
    assert trial.run(later + timedelta(seconds=1))["sent"] == 1


def test_quiet_hours_have_local_half_open_boundaries():
    from services.push.dispatch import _member_allows

    profile = SimpleNamespace(alert_enabled=True, privacy_level="family",
                              contact_prefs=json.dumps({"channels": ["微信"], "notify_family": True}),
                              quiet_hours="22:00-07:00")
    assert not _member_allows(profile, NOW - timedelta(minutes=90))
    assert _member_allows(profile, NOW - timedelta(minutes=91))
    assert not _member_allows(profile, NOW + timedelta(hours=7, minutes=29))
    assert _member_allows(profile, NOW + timedelta(hours=7, minutes=30))
    profile.quiet_hours = "07:00-20:00"
    assert _member_allows(profile, NOW)
    assert not _member_allows(profile, NOW + timedelta(hours=7, minutes=30))


def test_linked_member_ownership_cannot_be_borrowed(trial, db_session):
    from core.db_models import FamilyMember, FamilyMemberProfile, User

    other = User(username="another-family", password_hash="unused")
    db_session.add(other)
    db_session.flush()
    member = FamilyMember(user_id=other.id, name="他人的家庭成员")
    db_session.add(member)
    db_session.flush()
    trial.pair.member_id = member.id
    db_session.add(FamilyMemberProfile(member_id=member.id, alert_enabled=True, privacy_level="family"))
    db_session.commit()
    assert trial.run(NOW)["deliveries"] == 0 and not trial.sent


def test_timing_uses_receipt_time_not_batch_start(trial, monkeypatch):
    from services.push import dispatch

    before, after = NOW - timedelta(seconds=20), NOW + timedelta(seconds=20)
    clock = [before]

    def fetch(_point):
        clock[0] = after
        return _snapshot(_row("A"), at=NOW)

    monkeypatch.setattr(dispatch, "utcnow", lambda: clock[0])
    monkeypatch.setattr(dispatch, "get_warning_snapshot", fetch)
    assert trial.run()["sent"] == 1


def test_mid_send_clock_guard(trial, monkeypatch):
    from services.push import dispatch

    base = NOW
    clock = [base]
    original = dispatch._generate_delivery_token

    def delayed():
        clock[0] = base + timedelta(seconds=61)
        return original()

    monkeypatch.setattr(dispatch, "_generate_delivery_token", delayed)
    monkeypatch.setattr(dispatch, "utcnow", lambda: clock[0])
    trial.snapshot = _snapshot(_row("short", end_time=_clock(1)))
    assert trial.run()["deliveries"] == 0 and not trial.sent


def test_private_numbers_are_never_copied_to_a_public_channel(trial):
    sensitive = "疑似私人号码 " + "138" + "0" * 8
    with pytest.raises(ValueError):
        _snapshot(_row("A", text=sensitive))
    # 模拟已解析的快照被后续代码改写，发送边界也不得复制个人号码。
    trial.snapshot["warnings"][0]["text"] = sensitive
    assert trial.run(NOW)["deliveries"] == 0 and not trial.sent


def test_quiet_or_opted_out_user_does_not_block_another_recipient(trial, db_session):
    from core.db_models import FamilyMember, FamilyMemberProfile, User

    member = FamilyMember(user_id=trial.user.id, name="示例长辈")
    db_session.add(member)
    db_session.flush()
    trial.pair.member_id = member.id
    db_session.add(FamilyMemberProfile(member_id=member.id, quiet_hours="22:00-07:00"))
    other = User(username="another-caregiver", password_hash="unused", push_enabled=True,
                 wxpusher_uid="other-subscription")
    db_session.add(other)
    db_session.flush()
    _pair(db_session, other.id, 2)
    db_session.commit()
    assert trial.run(NOW)["sent"] == 1 and trial.sent[0][0] == "other-subscription"


@pytest.mark.parametrize("label,expected", [
    ("九江市都昌县", 1), ("江西省九江市都昌县", 1), ("都昌县城内某街道", 0), ("九江", 0),
])
def test_county_names_are_closed_aliases(label, expected, trial, db_session):
    trial.pair.community_code = trial.pair.location_query = label
    db_session.commit()
    assert trial.run(NOW)["sent"] == expected


@pytest.mark.parametrize("change", ["account", "uid", "pair"])
def test_last_consent_check_after_token_wait(change, trial, db_session, monkeypatch):
    from services.push import dispatch

    original = dispatch._generate_delivery_token

    def revoke():
        if change == "account":
            trial.user.push_enabled = False
        elif change == "uid":
            trial.user.wxpusher_uid = "new-target"
        else:
            trial.pair.status = "inactive"
        db_session.commit()
        return original()

    monkeypatch.setattr(dispatch, "_generate_delivery_token", revoke)
    assert trial.run(NOW)["deliveries"] == 0 and not trial.sent


def test_enter_quiet_hours_while_committing(trial, db_session, monkeypatch):
    from core.db_models import FamilyMember, FamilyMemberProfile
    from services.push import dispatch

    member = FamilyMember(user_id=trial.user.id, name="示例长辈")
    db_session.add(member)
    db_session.flush()
    trial.pair.member_id = member.id
    db_session.add(FamilyMemberProfile(member_id=member.id, quiet_hours="22:00-07:00"))
    db_session.commit()
    before = NOW.replace(hour=13, minute=59, second=30)
    clock = [before]
    trial.snapshot = _snapshot(_row("A", issued_time=_clock(-100), start_time=_clock(-95)), at=before)
    original = db_session.commit

    def delayed():
        original()
        clock[0] = before + timedelta(seconds=30)

    monkeypatch.setattr(dispatch, "utcnow", lambda: clock[0])
    monkeypatch.setattr(db_session, "commit", delayed)
    assert trial.run()["deliveries"] == 0 and not trial.sent
    assert clock[0].hour == 14


def test_partial_expiry_during_queue_keeps_remaining_alert(trial, monkeypatch):
    from services.push import dispatch
    from core.db_models import WeatherAlert

    clock = [NOW]
    original = dispatch._generate_delivery_token

    def delayed():
        clock[0] = NOW + timedelta(seconds=61)
        return original()

    trial.snapshot = _snapshot(_row("A", end_time=_clock(1)), _row("B"))
    monkeypatch.setattr(dispatch, "utcnow", lambda: clock[0])
    monkeypatch.setattr(dispatch, "_generate_delivery_token", delayed)
    assert trial.run()["sent"] == 1
    for text in [trial.sent[-1][1]["content"], WeatherAlert.query.one().description]:
        assert "大风预警A" not in text and "大风预警B" in text


@pytest.mark.parametrize("minutes,phase", [(-10, "已生效"), (10, "尚未生效")])
def test_ongoing_warning_does_not_hide_new_heat(minutes, phase, trial):
    trial.snapshot = _snapshot(_row("A", start_time=_clock(minutes)))
    assert trial.run(NOW)["sent"] == 1 and trial.weather_reads == 0
    trial.weather = _weather(temperature_max=34)
    assert trial.run(NOW)["sent"] == 0
    trial.weather = _weather(temperature_max=39)
    assert trial.run(NOW)["sent"] == 1
    message = trial.sent[-1][1]
    assert "站内高温提醒" in message["title"]
    text = message["content"]
    for required in ("39°C", "都昌县参考点", "大风预警A", "合成气象台", phase,
                     "07月13日 01:30", "QWeather", *CREDITS):
        assert required in text
    assert "无法核实" not in text and "关注沿途天气" not in text
    assert trial.run(NOW)["sent"] == 0
    trial.snapshot = _snapshot()
    assert trial.run(NOW)["sent"] == 0
    trial.snapshot = _snapshot(_row("B", severity="Extreme", level="红色"))
    assert trial.run(NOW)["sent"] == 1
    assert "大风预警B" in trial.sent[-1][1]["content"]
    assert trial.weather_reads == 4


def test_optional_weather_failure_cannot_block_an_official_update(trial, monkeypatch):
    from services.push import dispatch

    def fail(_location):
        raise TimeoutError

    monkeypatch.setattr(dispatch, "get_weather_with_cache", fail)
    assert trial.run(NOW)["sent"] == 1
    assert trial.run(NOW)["sent"] == 0
    trial.snapshot = _snapshot(_row("B", message_type="update", supersedes=["A"]))
    assert trial.run(NOW)["sent"] == 1


def test_reference_point_is_checked_without_geocoding(trial, db_session, monkeypatch):
    from services.push import dispatch

    for index in range(2, 8):
        _pair(db_session, trial.user.id, index)
    db_session.commit()
    calls = []

    def lookup(point):
        calls.append(point)
        return trial.snapshot

    monkeypatch.setattr(dispatch, "get_warning_snapshot", lookup)
    assert trial.run(NOW)["sent"] == 1
    assert calls == [POINT]


@pytest.mark.parametrize("status", [200, 302, 503, None, "malformed"])
def test_transport_failure_cannot_be_an_acknowledgement(app, status, monkeypatch, caplog):
    from services.push import dispatch, wxpusher

    app.config["WXPUSHER_APP_TOKEN"] = "fixture-only"
    uid = "sample-recipient"
    payload = {"code": 1000, "data": [{"uid": uid, "status": "success", "code": 1000}]}
    secret = "synthetic-private-response"

    def send(url, **kwargs):
        assert kwargs["allow_redirects"] is False
        if status is None:
            raise TimeoutError(secret)
        if status == "malformed":
            return SimpleNamespace(status_code=200, json=lambda: [secret], content=True)
        return SimpleNamespace(status_code=status, json=lambda: payload, content=True)

    monkeypatch.setattr(wxpusher.requests, "post", send)
    with app.app_context(), caplog.at_level("INFO"):
        response = wxpusher.send(uid, "合成标题", "合成预警")
    assert dispatch._accepted(response, uid) is (status == 200)
    assert secret not in repr(response) + caplog.text


@pytest.mark.parametrize("value", ["１３９ ００００ ００００", "fixture＠example.invalid"])
def test_private_payload_does_not_leave_final_boundary(value, trial):
    trial.snapshot["warnings"][0]["text"] = value
    assert trial.run(NOW)["deliveries"] == 0 and not trial.sent


def test_explicit_observation_limit_is_respected(app):
    from services.alert_temperature import verified_observation

    app.config["WEATHER_OBSERVATION_MAX_AGE_MINUTES"] = 20
    with app.app_context():
        assert verified_observation(_weather(observed_at=_clock(-20)), POINT, NOW)
        assert not verified_observation(_weather(observed_at=_clock(-21)), POINT, NOW)


def _prep_inputs():
    return [
        {"date": f"2026-07-{12 + i}", "temperature_min": low, "temperature_max": high,
         "update_time": _clock(-150), "data_source": "QWeather", "is_mock": False,
         "temperature_unit": "°C", "update_time_kind": "provider", "forecast_point_hash": SITE}
        for i, (low, high) in enumerate([(12, 24), (26, 36), (1, 8)])
    ], {
        "source": "QWeather", "location_code": POINT, "update_time": _clock(-150),
        "forecast_point_hash": SITE, "fetched_at": _clock(-15), "expires_at": _clock(10), "update_time_kind": "provider",
    }


@pytest.mark.parametrize("change", [
    {"location_code": "116.22,29.27"}, {"forecast_point_hash": "other"},
    {"fetched_at": _clock(1)}, {"fetched_at": _clock(-160)}, {"expires_at": _clock(0)},
    {"expires_at": None}, {"source": None}, {"update_time": _clock(-720)}, {"is_stale": True},
])
def test_prep_checks_location_validity_and_observation_time(change):
    from services.alert_temperature import forecast_preparation

    days, meta = _prep_inputs()
    assert forecast_preparation(days, dict(meta, **change), POINT, NOW) is None


@pytest.mark.parametrize("change", [
    {"date": "2026-07-12"}, {"forecast_date": "2026-07-14"}, {"is_mock": True},
    {"temperature_min": 37}, {"temperature_max": float("nan")}, {"location_code": "116.10,29.27"},
    {"forecast_point_hash": "other"}, {"update_time": _clock(-155)}, {"data_source": "legacy"},
])
def test_prep_rejects_invalid_single_day(change):
    from services.alert_temperature import forecast_preparation

    days, meta = _prep_inputs()
    days[1].update(change)
    assert forecast_preparation(days, meta, POINT, NOW) is None


def test_mixed_prep_uses_calendar_and_preserves_all_reasons(trial, db_session, monkeypatch):
    from core.db_models import ActionEvent, WeatherAlert
    from services.push import dispatch

    days, meta = _prep_inputs()
    trial.snapshot = _snapshot()
    monkeypatch.setattr(dispatch, "get_qweather_forecast_with_cache", lambda *a, **kw: (days, True, meta))
    assert trial.run(NOW)["sent"] == 1
    body = trial.sent[0][1]["content"]
    assert all(label in body for label in ("站内明后天", "低温", "炎热", "气温变化", "2026-07-13", "2026-07-14"))
    assert "48小时" not in body
    assert WeatherAlert.query.one().source == "ForecastPrep"
    assert ActionEvent.query.one().stage == "delivered"
    assert trial.run(NOW)["sent"] == 0


def test_quiet_red_active_does_not_forward_nonurgent_content(trial, db_session):
    from core.db_models import FamilyMember, FamilyMemberProfile

    member = FamilyMember(user_id=trial.user.id, name="合成长辈")
    db_session.add(member)
    db_session.flush()
    trial.pair.member_id = member.id
    db_session.add(FamilyMemberProfile(member_id=member.id, quiet_hours="22:00-07:00"))
    db_session.commit()
    trial.snapshot = _snapshot(_row("later", start_time=_clock(10), level="红色"), _row("blue"))
    assert trial.run(NOW)["deliveries"] == 0
    trial.snapshot = _snapshot(*[
        _row("later", start_time=_clock(10), level="红色"), _row("blue"), _row("active", level="红色")])
    assert trial.run(NOW)["sent"] == 1
    body = trial.sent[0][1]["content"]
    assert "active" in body and "blue" not in body and "later" not in body


def test_delivery_event_only_for_one_clear_family(trial, db_session):
    from core.db_models import ActionEvent, AlertDelivery

    _pair(db_session, trial.user.id, 2)
    db_session.commit()
    assert trial.run(NOW)["sent"] == 1
    assert AlertDelivery.query.one().pair_id is None
    assert ActionEvent.query.count() == 0


@pytest.mark.parametrize("reply", [
    {"code": 1000, "data": [{"uid": "example", "code": 1000, "status": "failure"}]},
    {"code": 1000, "data": [{"uid": "other", "code": 1000}]},
    {"code": 1000, "data": [{"uid": "example"}]},
    {"code": 1000, "data": []},
    {"code": 1000, "data": [{"uid": "example", "code": 1000}] * 2},
    {"code": 9000, "data": [{"uid": "example", "code": 1000}]},
])
def test_channel_whole_and_recipient_must_agree(app, monkeypatch, reply):
    from services.push import wxpusher

    app.config["WXPUSHER_APP_TOKEN"] = "fixture-only"
    fake = SimpleNamespace(status_code=200, content=True, json=lambda: reply)
    monkeypatch.setattr(wxpusher.requests, "post", lambda *a, **kw: fake)
    with app.app_context():
        result = wxpusher.send("example", "演练", "合成文案")
        assert result == {"ok": False, "error": "channel_rejected"}


@pytest.mark.parametrize("base", ["http://example.invalid", "https://user:secret@example.invalid", "https://[bad"])
def test_channel_rejects_unsafe_endpoint(app, base):
    from services.push import wxpusher

    app.config.update(WXPUSHER_APP_TOKEN="fixture-only", WXPUSHER_API_BASE=base)
    with app.app_context():
        assert wxpusher.send("example", "演练", "合成文案")["error"] == "channel_invalid_endpoint"


@pytest.mark.parametrize('also_valid', [True, False])
def test_expiry_while_checking_final_consent(trial, monkeypatch, also_valid):
    from services.push import dispatch

    clock = [NOW]
    lookup = dispatch._subscribers

    def delayed(at, owner=None):
        result = lookup(at, owner=owner)
        if owner is not None:
            clock[0] += timedelta(seconds=2)
        return result

    rows = [_row('A', end_time=(NOW + timedelta(seconds=1)).isoformat())]
    if also_valid:
        rows.append(_row('B'))
    trial.snapshot = _snapshot(*rows)
    monkeypatch.setattr(dispatch, '_subscribers', delayed)
    monkeypatch.setattr(dispatch, 'utcnow', lambda: clock[0])
    assert trial.run()['sent'] == int(also_valid)
    if also_valid:
        text = trial.sent[0][1]['content']
        assert '大风预警A' not in text and '大风预警B' in text
    else:
        assert not trial.sent


@pytest.mark.parametrize('advance,expected', [(2, 0), (-2, 0), (0, 1)])
def test_consent_crossing_into_quiet_hours_rechecked_after_query(trial, db_session, monkeypatch, advance, expected):
    from core.db_models import FamilyMember, FamilyMemberProfile
    from services.push import dispatch

    member = FamilyMember(user_id=trial.user.id, name='合成长辈')
    db_session.add(member)
    db_session.flush()
    trial.pair.member_id = member.id
    db_session.add(FamilyMemberProfile(member_id=member.id, quiet_hours='22:00-07:00'))
    db_session.commit()
    before = NOW.replace(hour=13, minute=59, second=59)
    trial.snapshot = _snapshot(_row('A', issued_time=_clock(-100), start_time=_clock(-95)), at=before)
    clock, calls = [before], []
    lookup = dispatch._subscribers

    def delayed(at, owner=None):
        result = lookup(at, owner=owner)
        if owner is not None:
            calls.append(at)
            clock[0] += timedelta(seconds=advance)
        return result

    monkeypatch.setattr(dispatch, '_subscribers', delayed)
    monkeypatch.setattr(dispatch, 'utcnow', lambda: clock[0])
    assert trial.run()['sent'] == expected
    assert len(calls) == (2 if advance > 0 else 1)


@pytest.mark.parametrize('which', ['root', 'row'])
def test_stale_snapshot_does_not_regain_validity_before_channel(trial, which):
    (trial.snapshot if which == 'root' else trial.snapshot['warnings'][0])['is_stale'] = True
    assert trial.run(NOW)['sent'] == 0 and not trial.sent
