"""县级参考点的预警请求、鉴权与缓存。全部使用固定时钟和合成响应。"""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services import warning_service as service
from services.qweather_auth import QWeatherAuthError


NOW = datetime(2026, 7, 12, 15, 56, tzinfo=timezone.utc)


def _alert():
    return {
        "id": "fixture-message", "messageType": {"code": "alert", "supersedes": []},
        "senderName": "示例气象台", "headline": "示例大风黄色预警", "description": "合成内容",
        "eventType": {"name": "大风"}, "color": {"code": "yellow"},
        "issuedTime": "2026-07-12T15:55Z", "effectiveTime": "2026-07-13T00:00+08:00",
        "expireTime": "2026-07-13T00:05+08:00",
    }


def _payload(*messages):
    return {
        "metadata": {"zeroResult": not messages, "attributions": ["示例数据源"]},
        "alerts": list(messages),
    }


class MemoryRedis:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def setex(self, key, ttl, value):
        assert ttl in (600, 1200)
        self.values[key] = value


@pytest.fixture
def site(app, monkeypatch):
    app.config.update(
        QWEATHER_AUTH_MODE="api_key", QWEATHER_KEY="fixture",
        QWEATHER_API_BASE="https://example.invalid/v7",
        QWEATHER_CANONICAL_LOCATION="116.20,29.27",
    )
    service._LOCAL_WARNING_CACHE.clear()
    state = SimpleNamespace(app=app, now=NOW, calls=[], spent=[], allowed=True, redis=None,
                            payload=_payload(), status=200)

    def request(url, **kwargs):
        state.calls.append((url, kwargs))
        return SimpleNamespace(status_code=state.status, json=lambda: state.payload)

    monkeypatch.setattr(service, "get_qweather_redis_client", lambda: state.redis)
    monkeypatch.setattr(service, "reserve_qweather_request", lambda name: state.spent.append(name) or state.allowed)
    monkeypatch.setattr(service, "utcnow", lambda: state.now)
    monkeypatch.setattr(service.requests, "get", request)
    with app.app_context():
        yield state
    service._LOCAL_WARNING_CACHE.clear()


def test_zero_result_caches_one_public_point_and_keeps_key_out_of_url(site, monkeypatch):
    monkeypatch.setattr(service, "_COUNTY_LABELS", {"村甲", "村乙", "村丙"})
    first = service.get_warning_snapshot("村甲")
    assert first == {
        "status": "empty", "warnings": [], "changes": [], "attributions": ["示例数据源"],
        "checked_at": NOW.isoformat(), "expires_at": (NOW + timedelta(minutes=20)).isoformat(),
    }
    assert service.get_warning_snapshot("村乙") == first
    assert service.get_qweather_warnings("村丙") == []
    assert len(site.calls) == len(site.spent) == 1
    url, params = site.calls[0]
    assert url == "https://example.invalid/weatheralert/v1/current/29.27/116.20"
    assert params["headers"] == {"X-QW-Api-Key": "fixture"}
    assert "params" not in params and params["allow_redirects"] is False
    assert "fixture" not in str(service._LOCAL_WARNING_CACHE)


def test_signing_before_budget_and_401_invalidates_token(site, monkeypatch):
    site.app.config.update(
        QWEATHER_AUTH_MODE="jwt", QWEATHER_API_BASE="https://unit-test.qweatherapi.com/v7",
        QWEATHER_JWT_KID="kid", QWEATHER_JWT_PROJECT_ID="project", QWEATHER_JWT_PRIVATE_KEY_PATH="unused",
    )

    def bad(**_):
        raise QWeatherAuthError("fixture")

    monkeypatch.setattr(service, "get_qweather_request_headers", bad)
    assert service.get_warning_snapshot("都昌")["status"] == "unavailable"
    assert site.calls == site.spent == []
    resets = []
    monkeypatch.setattr(service, "get_qweather_request_headers", lambda **_: {"Authorization": "Bearer fixture"})
    monkeypatch.setattr(service, "invalidate_qweather_token", lambda: resets.append(True))
    site.status = 401
    assert service.get_warning_snapshot("都昌")["status"] == "unavailable"
    assert resets == [True]
    site.status = 200
    assert service.get_warning_snapshot("都昌")["status"] == "empty"
    assert len(site.calls) == 2
    assert site.calls[0][1]["headers"] == {"Authorization": "Bearer fixture"}


def test_failures_never_cache_as_no_warnings(site, monkeypatch, caplog):
    site.app.config["QWEATHER_KEY"] = ""
    assert service.get_qweather_warnings("都昌") == []
    assert service.get_warning_snapshot("都昌")["status"] == "unavailable"
    site.app.config["QWEATHER_KEY"] = "fixture"
    site.allowed = False
    assert service.get_warning_snapshot("都昌")["status"] == "unavailable"
    assert not site.calls
    site.allowed = True
    for payload in [None, {}, {"code": "200", "warning": []}, {"error": "bad", **_payload()}]:
        site.payload = payload
        assert service.get_warning_snapshot("都昌")["status"] == "unavailable"
    for code in (301, 403, 429, 500):
        site.status = code
        assert service.get_warning_snapshot("都昌")["status"] == "unavailable"

    def fail(*_, **__):
        raise service.requests.Timeout("do-not-log-this-input")

    monkeypatch.setattr(service.requests, "get", fail)
    assert service.get_warning_snapshot("都昌") == {
        "status": "unavailable", "warnings": [], "changes": [], "attributions": [],
        "checked_at": None, "expires_at": None,
    }
    assert "do-not-log-this-input" not in caplog.text
    assert not service._LOCAL_WARNING_CACHE


def test_only_configured_reference_point_can_reach_provider(site):
    config = site.app.config
    for raw in ["都昌", None, "29.27,116.20", "116.20,NaN", "181,0", "1,2,3", "1,2?key=3", "1,2/"]:
        config.update(QWEATHER_CANONICAL_LOCATION=raw, DEFAULT_LOCATION=None)
        assert service.get_warning_snapshot("116.20,29.27")["status"] == "unavailable"
    config.update(DEFAULT_LOCATION="116.20,29.27", QWEATHER_CANONICAL_LOCATION="")
    for bad in ["", "https://example.invalid/bad", "http://example.invalid/v7",
                "https://a@b.invalid/v7", "https://example.invalid/v7?x=3"]:
        config["QWEATHER_API_BASE"] = bad
        assert service.get_warning_snapshot("都昌")["status"] == "unavailable"
    assert site.calls == site.spent == []
    config["QWEATHER_API_BASE"] = "https://example.invalid/v7/"
    assert service.get_warning_snapshot("都昌")["status"] == "empty"


@pytest.mark.parametrize("shared", [False, True])
def test_cache_rechecks_phase_expiry_and_content_at_read_time(site, shared):
    if shared:
        site.redis = MemoryRedis()
    site.payload = _payload(dict(_alert(), internal="not-in-allowlist"))
    first = service.get_warning_snapshot("都昌")
    assert first["warnings"][0]["phase"] == "upcoming"
    first["warnings"][0].update(title="调用方改动")
    first["attributions"].clear()
    site.now += timedelta(minutes=4)
    second = service.get_warning_snapshot("都昌")
    assert second["warnings"][0]["title"] == "示例大风黄色预警"
    assert second["warnings"][0]["phase"] == "active" and second["attributions"]
    assert service.get_qweather_warnings("都昌") == second["warnings"]
    cache = site.redis.values if shared else service._LOCAL_WARNING_CACHE
    assert "not-in-allowlist" not in str(cache)
    site.now = NOW + timedelta(minutes=9)
    expired = service.get_warning_snapshot("都昌")
    assert expired["status"] == "ended" and expired["warnings"] == []
    assert len(site.calls) == 1
    site.now = NOW + timedelta(minutes=20)
    site.payload = _payload()
    assert service.get_warning_snapshot("都昌")["status"] == "empty"
    assert len(site.calls) == 2


def test_cache_does_not_cross_hosts_points_or_clock_rollbacks(site):
    site.redis = MemoryRedis()
    config = site.app.config
    assert service.get_warning_snapshot("都昌")["status"] == "empty"
    key, original = next(iter(site.redis.values.items()))
    site.payload = _payload(_alert())
    for changed in [
        {"QWEATHER_API_BASE": "https://second.invalid/v7"},
        {"QWEATHER_CANONICAL_LOCATION": "116.25,29.28"},
        {"QWEATHER_WARNING_CACHE_TTL_MINUTES": 10},
    ]:
        config.update(changed)
        assert service.get_warning_snapshot("都昌")["status"] == "active"
    assert len(site.calls) == 4
    config.update(QWEATHER_API_BASE="https://example.invalid/v7", QWEATHER_CANONICAL_LOCATION="116.20,29.27",
                  QWEATHER_WARNING_CACHE_TTL_MINUTES=20)
    site.now = NOW - timedelta(seconds=1)
    assert service.get_warning_snapshot("都昌")["status"] == "active"
    site.now = NOW
    bad_rows = dict(json.loads(original), body={"zero": False, "attributions": [], "messages": [{}]})
    for bad in ["[]", "not-json", json.dumps(bad_rows), json.dumps(dict(json.loads(original), key="other"))]:
        site.redis.values[key] = bad
        assert service.get_warning_snapshot("都昌")["status"] == "active"
    assert len(site.calls) == 9


def test_redis_eviction_cannot_revive_older_local_warning(site):
    site.redis = MemoryRedis()
    site.payload = _payload(_alert())
    assert service.get_warning_snapshot("都昌")["status"] == "active"
    site.redis.values.clear()
    site.payload = _payload()
    assert service.get_warning_snapshot("都昌")["status"] == "empty"
    assert len(site.calls) == 2


def test_source_switch_never_uses_the_previous_process_copy(site):
    site.payload = _payload(_alert())
    assert service.get_warning_snapshot("都昌")["status"] == "active"
    site.redis = MemoryRedis()
    site.payload = _payload()
    assert service.get_warning_snapshot("都昌")["status"] == "empty"
    site.redis = None
    site.allowed = False
    assert service.get_warning_snapshot("都昌")["status"] == "unavailable"


def test_wait_for_other_worker_and_never_commit_after_lease_loss(site):
    class SharedCache(MemoryRedis):
        on_enter = {}
        owns = True

        @contextmanager
        def lock(self, key, timeout, blocking_timeout):
            assert key.endswith(":refresh") and 0 < blocking_timeout < timeout
            self.values.update(self.on_enter)
            yield SimpleNamespace(owned=lambda: self.owns)

    shared = site.redis = SharedCache()
    # 这项测试只验证并发缓存；设定为已经生效的撤销，待生效的撤销另测。
    cancel = dict(_alert(), id="new", effectiveTime=NOW.isoformat(),
                  messageType={"code": "cancel", "supersedes": ["fixture-message"]})
    site.payload = _payload(cancel)
    first = service.get_warning_snapshot("都昌")
    assert first["status"] == "ended"
    shared.on_enter, shared.values = shared.values, {}
    site.payload = _payload(_alert())
    assert service.get_warning_snapshot("都昌") == first
    assert len(site.calls) == 1
    shared.on_enter, shared.values, shared.owns = {}, {}, False
    assert service.get_warning_snapshot("都昌")["status"] == "unavailable"
    assert not shared.values and len(site.calls) == 2


def test_simultaneous_requests_share_one_county_budget_slot(site):
    def read(_):
        with site.app.app_context():
            return service.get_warning_snapshot("都昌")["status"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(read, range(12))) == ["empty"] * 12
    assert len(site.calls) == len(site.spent) == 1


def test_subsecond_issuance_and_expiration_do_not_round_down(site):
    site.now = NOW + timedelta(microseconds=250000)
    expires = NOW + timedelta(microseconds=251000)
    site.payload = _payload(dict(
        _alert(), issuedTime=site.now.isoformat(), effectiveTime=site.now.isoformat(), expireTime=expires.isoformat(),
    ))
    assert service.get_warning_snapshot("都昌")["warnings"][0]["phase"] == "active"
    site.now = expires
    assert service.get_warning_snapshot("都昌")["status"] == "ended"


@pytest.mark.parametrize("entry", ["headline", "description", "attributions", "id", "senderName"])
@pytest.mark.parametrize("candidate", ["138" + "0" * 8, "１３８-００００ ００００", "3" * 17 + "X", "a@example.invalid"])
def test_private_content_is_unavailable_before_caching(site, entry, candidate):
    site.payload = _payload(_alert())
    if entry == "attributions":
        site.payload["metadata"]["attributions"].append(candidate)
    else:
        site.payload["alerts"][0][entry] = candidate
    assert service.get_warning_snapshot("都昌") == service._unavailable()
    assert not service._LOCAL_WARNING_CACHE


@pytest.mark.parametrize("shared", [False, True])
def test_private_content_cannot_reappear_from_cache(site, shared):
    if shared:
        site.redis = MemoryRedis()
    site.payload = _payload(_alert())
    assert service.get_warning_snapshot("都昌")["status"] == "active"
    cache = site.redis.values if shared else service._LOCAL_WARNING_CACHE
    key = next(iter(cache))
    record = json.loads(cache[key])
    record["body"]["messages"][0]["instruction"] = "138" + "0" * 8
    cache[key] = json.dumps(record)
    site.allowed = False
    assert service.get_warning_snapshot("都昌") == service._unavailable()


@pytest.mark.parametrize("location", ["北京", "101010100", "116.21,29.27", "不明地点", "", None, {}])
def test_direct_location_check_precedes_cache_and_requests(site, location):
    site.payload = _payload(_alert())
    assert service.get_warning_snapshot("都昌")["status"] == "active"
    assert service.get_warning_snapshot(location) == service.unavailable_snapshot()
    assert service.get_qweather_warnings(location) == []
    assert len(site.calls) == len(site.spent) == 1


@pytest.mark.parametrize('where', ['root', 'metadata', 'alert', 'messageType', 'eventType', 'color'])
@pytest.mark.parametrize('bad', [
    {'is_stale': True}, {'is_mock': True}, {'available': False}, {'success': False},
    {'negative_cache': True}, {'data_tier': 'demo'}, {'data_source': 'Other'},
])
def test_bad_provider_marker_cannot_be_erased_by_projection(site, where, bad):
    site.payload = _payload(_alert())
    row = site.payload['alerts'][0]
    records = {'root': site.payload, 'metadata': site.payload['metadata'], 'alert': row}
    (records[where] if where in records else row[where]).update(bad)
    assert service.get_warning_snapshot('都昌') == service.unavailable_snapshot()
    assert not service._LOCAL_WARNING_CACHE


@pytest.mark.parametrize('shared', [False, True])
@pytest.mark.parametrize('where', ['record', 'body', 'row'])
def test_bad_cache_marker_must_not_survive(site, shared, where):
    if shared:
        site.redis = MemoryRedis()
    site.payload = _payload(_alert())
    assert service.get_warning_snapshot('都昌')['status'] == 'active'
    cache = site.redis.values if shared else service._LOCAL_WARNING_CACHE
    key = next(iter(cache))
    record = json.loads(cache[key])
    {'record': record, 'body': record['body'], 'row': record['body']['messages'][0]}[where]['is_stale'] = True
    cache[key] = json.dumps(record)
    site.allowed = False
    assert service.get_warning_snapshot('都昌') == service.unavailable_snapshot()


def test_stale_zero_result_does_not_imply_no_alert(site):
    site.payload['is_stale'] = True
    assert service.get_warning_snapshot('都昌') == service.unavailable_snapshot()
    assert not service._LOCAL_WARNING_CACHE


@pytest.mark.parametrize('shared', [True, False])
def test_cached_change_recomputes_state_at_exact_effective_time(site, shared):
    if shared:
        site.redis = MemoryRedis()
    before = _alert()
    before['effectiveTime'] = '2026-07-12T15:55Z'
    after = dict(_alert(), id='cancel', messageType={'code': 'cancel', 'supersedes': [before['id']]})
    site.payload = _payload(after, before)
    transition = NOW + timedelta(minutes=4)
    first = service.get_warning_snapshot('都昌')
    assert [r['id'] for r in first['warnings']] == ['fixture-message']
    assert first['expires_at'] == transition.isoformat() and not first['changes']
    site.now = transition
    next_view = service.get_warning_snapshot('都昌')
    assert next_view['status'] == 'ended' and next_view['changes'][0]['id'] == 'cancel'
    assert next_view['expires_at'] == (NOW + timedelta(minutes=20)).isoformat()
    assert len(site.calls) == 1
