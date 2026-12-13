"""用合成预警核查时间、格式、替换与撤销。不依赖网络或数据库。"""

from datetime import datetime, timedelta, timezone
from itertools import permutations, product

import pytest

from services.weather_alerts import current_snapshot, parse_alert_time, project_alerts


NOW = datetime(2026, 7, 12, 16, 0, tzinfo=timezone.utc)
CREDITS = ["示例预警来源", "https://example.invalid/statement", " 提示原文，保留空格。 "]


def message(key, kind="alert", replaces=(), **fields):
    return {
        "id": key, "messageType": {"code": kind, "supersedes": list(replaces)},
        "senderName": "示例发布方", "headline": "示例大风提示", "description": "合成消息",
        "eventType": {"name": "大风"}, "color": {"code": "yellow"},
        "issuedTime": "2026-07-12T15:56Z", "effectiveTime": "2026-07-13T00:00+08:00",
        "onsetTime": "2026-07-12T06:40-09:00", "expireTime": "2026-07-13T00:15+08:00",
        **fields,
    }


def snapshot(*rows, at=NOW):
    body = project_alerts({
        "metadata": {"attributions": CREDITS, "zeroResult": not rows},
        "alerts": list(rows),
    })
    return current_snapshot(body, NOW, at, NOW + timedelta(minutes=20))


def test_public_fields_keep_attribution_and_independent_times():
    result = snapshot(message("a", severity="severe", certainty="observed", urgency="immediate",
                              instruction="示例行动", extra="内部字段"))
    assert result["attributions"] == CREDITS
    assert result["warnings"] == [{
        "id": "a", "type": "大风", "sender": "示例发布方", "title": "示例大风提示",
        "text": "合成消息", "level": "黄色", "instruction": "示例行动", "message_type": "alert",
        "issued_time": "2026-07-12T15:56:00+00:00", "start_time": "2026-07-12T16:00:00+00:00",
        "onset_time": "2026-07-12T15:40:00+00:00", "end_time": "2026-07-12T16:15:00+00:00",
        "severity": "Severe", "certainty": "Observed", "urgency": "Immediate",
        "phase": "active", "supersedes": [],
        "cap_provenance": {
            "severity_source": "upstream_cap", "certainty_source": "upstream_cap", "urgency_source": "upstream_cap",
            "imputed_fields": [], "has_imputed_fields": False,
        },
    }]


def test_missing_optional_fields_do_not_invent_confidence_or_immediacy():
    result = snapshot(message("a", certainty=None, severity="not-a-cap-code", senderName=None,
                              color=None, instruction=None, onsetTime=None))
    item = result["warnings"][0]
    assert item["sender"] == item["instruction"] == item["level"] == item["onset_time"] == ""
    assert item["severity"] == item["certainty"] == item["urgency"] == "Unknown"
    assert snapshot(message("b", urgency="past"))["status"] == "ended"


def test_order_invariant_chains_with_duplicates_and_expired_cancellation():
    original = message("a")
    update = message("b", "update", ["a"], expireTime="2026-07-12T17:00Z")
    cancel = message("c", "cancel", ["b"], expireTime="2026-07-12T16:10Z")
    other = message("d", effectiveTime="2026-07-12T16:05Z")
    for rows in permutations([original, update, cancel, other]):
        result = snapshot(*rows, update)
        assert result["status"] == "active"
        assert [(r["id"], r["phase"]) for r in result["warnings"]] == [("d", "upcoming")]
        assert [(r["id"], r["phase"]) for r in result["changes"]] == [("c", "cancelled")]
        expired = snapshot(*rows, at=NOW + timedelta(minutes=10))
        assert [r["id"] for r in expired["warnings"]] == ["d"] and not expired["changes"]
    assert snapshot(original, update, cancel)["status"] == "ended"
    assert snapshot(cancel)["status"] == "ended"
    assert snapshot(update)["warnings"][0]["supersedes"] == ["a"]
    assert snapshot(update, original)["warnings"][0]["id"] == "b"
    assert snapshot(update, original, cancel, at=NOW + timedelta(minutes=11))["warnings"] == []


def test_reconverging_graph_and_multi_target_cancel():
    first = message("a")
    second = message("b", "update", ["a"])
    final = message("c", "update", ["a", "b"])
    assert [row["id"] for row in snapshot(first, second, final)["warnings"]] == ["c"]
    cancel = message("d", "cancel", ["a", "b", "c"])
    assert not snapshot(first, second, final, cancel)["warnings"]


def test_each_independent_event_has_its_own_unaffected_status():
    choices = ("active", "upcoming", "expired", "replaced", "cancelled", "absent")
    for states in product(choices, repeat=3):
        rows, live, changes = [], {}, set()
        for key, state in zip("abc", states):
            if state == "absent":
                continue
            overrides = {}
            if state == "expired":
                overrides = {"effectiveTime": "2026-07-12T15:55Z", "expireTime": NOW.isoformat()}
            if state == "upcoming":
                overrides = {"effectiveTime": "2026-07-12T16:05Z"}
            rows.append(message(key, **overrides))
            if state in ("active", "upcoming"):
                live[key] = state
            if state == "replaced":
                rows.append(message(key + "-new", "update", [key]))
                live[key + "-new"] = "active"
            if state == "cancelled":
                rows.append(message(key + "-end", "cancel", [key]))
                changes.add(key + "-end")
        actual = snapshot(*reversed(rows))
        assert actual["status"] == ("active" if live else "ended" if rows else "empty")
        assert {r["id"]: r["phase"] for r in actual["warnings"]} == live
        assert {r["id"] for r in actual["changes"]} == changes


@pytest.mark.parametrize("rows", [
    [message("a"), message("a", headline="矛盾版本")],
    [message("a", "update", ["b"]), message("b", "update", ["a"])],
    [message("a", "cancel", ["a"])],
    [message("a", "cancel", ["b", "b"])],
    [message("a", "update", ["d"]), message("b", "cancel", ["d"])],
    [message("a", "alert", ["b"])], [message("a", "cancel")], [message("a", "unsupported")],
    [message("a", "update", [None])], [message("a"), None],
])
def test_invalid_chains_are_not_interpreted_as_active_or_empty(rows):
    with pytest.raises(ValueError):
        snapshot(*rows)


@pytest.mark.parametrize("value", [
    None, True, 123, "2026-07-12", "2026-07-12T12:12", "2026-07-12T12:12-00:00",
    "2026-07-12T10:24+08:69", "2026-07-12T10:24+14:01", "2026-02-30T08:00Z",
    "9999-12-31T20:00Z", "2026-07-12 12:12Z", "9999-12-31T23:59-03:00", "0001-01-01T00:00+08:00",
])
def test_bad_clocks_have_no_implicit_timezone(value):
    assert parse_alert_time(value) is None
    with pytest.raises(ValueError):
        snapshot(message("test", expireTime=value))


@pytest.mark.parametrize("bad", [
    {"metadata": {"zeroResult": False}, "alerts": []},
    {"metadata": {"zeroResult": True}, "alerts": [message("a")]},
    {"metadata": {"zeroResult": 1}}, {"metadata": {"zeroResult": "true"}},
    {"metadata": {"zeroResult": True, "attributions": ["有效", 17]}},
    {"metadata": {"zeroResult": True, "attributions": "错误结构"}},
    {"metadata": {"zeroResult": True}, "alerts": None},
    {"alerts": []}, {"metadata": {}},
])
def test_invalid_empty_results_cannot_affirm_no_alerts(bad):
    with pytest.raises(ValueError):
        current_snapshot(project_alerts(bad), NOW, NOW, NOW + timedelta(minutes=10))


@pytest.mark.parametrize("fields", [
    {"issuedTime": "2026-07-12T16:01Z"}, {"expireTime": "2026-07-12T15:59Z"},
    {"onsetTime": "no-clock"}, {"id": " "}, {"id": 33}, {"senderName": 1234}, {"eventType": {}},
    {"headline": "不合法\x00"}, {"description": {"unexpected": True}}, {"messageType": []},
])
def test_invalid_entries_do_not_hide_possible_cancellations(fields):
    with pytest.raises(ValueError):
        snapshot(message("valid"), message("broken", **fields))


@pytest.mark.parametrize('kind', ['update', 'cancel'])
def test_future_change_waits_for_effective_time_even_across_the_local_day(kind):
    from services.weather_alerts import recheck_snapshot
    old = message('a', severity='Extreme', urgency='Immediate')
    new = message('b', kind, ['a'], issuedTime='2026-07-12T15:59Z', effectiveTime='2026-07-12T16:05Z')
    change_at = NOW + timedelta(minutes=5)
    before = change_at - timedelta(microseconds=1)
    for rows in permutations([old, new]):
        pending = snapshot(*rows)
        assert pending['status'] == 'active' and not pending['changes']
        assert [(r['id'], r['severity']) for r in pending['warnings'] if r['phase'] == 'active'] == [('a', 'Extreme')]
        assert {r['id'] for r in pending['warnings'] if r['phase'] == 'upcoming'} == (
            {'b'} if kind == 'update' else set())
        assert parse_alert_time(pending['expires_at']) == change_at
        assert recheck_snapshot(pending, before) == snapshot(*rows, at=before)
        with pytest.raises(ValueError):
            recheck_snapshot(pending, change_at)
        after = snapshot(*rows, at=change_at)
        assert [(r['id'], r['phase']) for r in after['warnings'] + after['changes']] == [
            ('b', 'active' if kind == 'update' else 'cancelled')]


def test_missing_or_expired_predecessor_cannot_confirm_future_cancellation():
    new = message('b', 'cancel', ['a'], effectiveTime='2026-07-12T16:05Z')
    assert snapshot(new)['status'] == 'unavailable'
    assert snapshot(new)['changes'] == []
    assert snapshot(new, at=NOW + timedelta(minutes=5))['status'] == 'ended'
    old = message('a', expireTime='2026-07-12T16:04Z')
    assert snapshot(old, new)['status'] == 'active'
    assert parse_alert_time(snapshot(old, new)['expires_at']) == NOW + timedelta(minutes=4)
    assert snapshot(old, new, at=NOW + timedelta(minutes=4))['status'] == 'unavailable'


def test_later_version_issued_before_its_explicit_predecessor_is_invalid():
    for kind in ('update', 'cancel'):
        with pytest.raises(ValueError):
            snapshot(message('a'), message('b', kind, ['a'], issuedTime='2026-07-12T15:55Z'))


def test_early_cancel_blocks_intermediate_and_ancestor_even_after_cancel_expires():
    rows = [message('a'), message('b', 'update', ['a'], effectiveTime='2026-07-12T16:08Z'),
            message('c', 'cancel', ['b'], effectiveTime='2026-07-12T16:03Z', expireTime='2026-07-12T16:07Z')]
    for order in permutations(rows):
        assert [r['id'] for r in snapshot(*order)['warnings']] == ['a']
        for minute in (3, 7, 8, 11):
            after = snapshot(*order, at=NOW + timedelta(minutes=minute))
            assert after['status'] == 'ended' and not after['warnings']


def test_delayed_revisions_share_one_cancellation_without_resurrecting_any_earlier_message():
    rows = [message('a'), message('b', 'update', ['a'], effectiveTime='2026-07-12T16:03Z'),
            message('c', 'cancel', ['b'], effectiveTime='2026-07-12T16:07Z')]
    for order in permutations(rows):
        for minute, active in ((0, ['a']), (3, ['b']), (6, ['b']), (7, [])):
            result = snapshot(*order, at=NOW + timedelta(minutes=minute))
            assert [r['id'] for r in result['warnings'] if r['phase'] == 'active'] == active
