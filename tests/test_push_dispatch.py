# -*- coding: utf-8 -*-
import json
import logging

import pytest
import requests


def test_dispatch_alerts_dedupes_success(app, db_session, monkeypatch):
    from core.db_models import AlertDelivery, Pair, UsageEvent, User
    from core.security import hash_short_code
    from core.time_utils import utcnow
    from services.push import dispatch as dispatch_mod

    with app.app_context():
        # user with push enabled
        user = User(username="u1", role="user", wxpusher_uid="UID_TEST", push_enabled=True)
        user.set_password("pw123456")
        db_session.add(user)
        db_session.commit()

        pair = Pair(
            caregiver_id=user.id,
            community_code="都昌",
            location_query="都昌",
            elder_code="elder_x",
            short_code="12345678",
            short_code_hash=hash_short_code("12345678"),
            status="active",
            last_active_at=utcnow(),
        )
        db_session.add(pair)
        db_session.commit()

        app.config["PUBLIC_BASE_URL"] = "https://example.com"

        # Force WxPusher send success without network
        monkeypatch.setattr(dispatch_mod, "wxpusher_send", lambda *args, **kwargs: {"ok": True, "msg_id": "1"})
        monkeypatch.setattr(dispatch_mod, "get_qweather_warnings", lambda _location: [])
        monkeypatch.setattr(
            dispatch_mod,
            "get_weather_with_cache",
            lambda _location: ({
                "temperature": 36,
                "temperature_max": 38,
                "temperature_min": 27,
                "data_source": "QWeather",
                "is_mock": False,
            }, False),
        )

        result1 = dispatch_mod.dispatch_alerts()
        assert result1["deliveries"] == 1
        assert AlertDelivery.query.count() == 1
        assert UsageEvent.query.filter_by(event_type="push_sent").count() == 1

        # second run should dedupe (no new delivery)
        result2 = dispatch_mod.dispatch_alerts()
        assert AlertDelivery.query.count() == 1
        assert result2["deliveries"] == 0 or result2["sent"] == 0


def test_threshold_alert_rejects_mock_weather():
    from services.push.dispatch import _threshold_alert

    assert _threshold_alert({
        "temperature_max": 39,
        "temperature_min": 29,
        "data_source": "Demo",
        "is_mock": True,
    }) is None
    assert _threshold_alert({
        "temperature": 36,
        "temperature_max": 39,
        "temperature_min": 29,
        "data_source": "QWeather",
        "is_mock": False,
    }) is not None


def test_tracking_route_marks_clicked(client, app, db_session):
    from core.db_models import AlertDelivery, Pair, User, WeatherAlert, UsageEvent
    from core.security import hash_short_code
    from core.time_utils import utcnow

    with app.app_context():
        user = User(username="u2", role="user")
        user.set_password("pw123456")
        db_session.add(user)
        db_session.commit()

        pair = Pair(
            caregiver_id=user.id,
            community_code="都昌",
            location_query="都昌",
            elder_code="elder_y",
            short_code="87654321",
            short_code_hash=hash_short_code("87654321"),
            status="active",
        )
        db_session.add(pair)
        db_session.commit()

        alert = WeatherAlert(
            alert_date=utcnow(),
            location="116.20,29.27",
            alert_type="heat_threshold",
            alert_level="阈值",
            description="test",
            affected_communities="[]",
            disease_correlation="{}",
        )
        db_session.add(alert)
        db_session.commit()

        delivery = AlertDelivery(
            alert_id=alert.id,
            user_id=user.id,
            pair_id=pair.id,
            channel="wxpusher",
            status="sent",
            delivery_token="tok_test_123",
            sent_at=utcnow(),
        )
        db_session.add(delivery)
        db_session.commit()

    resp = client.get("/t/tok_test_123", follow_redirects=False)
    assert resp.status_code in (301, 302)

    with app.app_context():
        refreshed = AlertDelivery.query.filter_by(delivery_token="tok_test_123").first()
        assert refreshed is not None
        assert refreshed.clicked_at is not None
        assert UsageEvent.query.filter_by(event_type="push_click").count() == 1


def _stub_dispatch_weather(monkeypatch, dispatch_mod):
    monkeypatch.setattr(dispatch_mod, "get_qweather_warnings", lambda _location: [])
    monkeypatch.setattr(
        dispatch_mod,
        "get_weather_with_cache",
        lambda _location: ({
            "temperature": 36,
            "temperature_max": 38,
            "temperature_min": 27,
            "data_source": "QWeather",
            "is_mock": False,
        }, False),
    )


def test_dispatch_respects_member_alert_and_privacy_settings(app, db_session, monkeypatch):
    from core.db_models import FamilyMember, FamilyMemberProfile, Pair, User
    from core.security import hash_short_code
    from core.time_utils import utcnow
    from services.push import dispatch as dispatch_mod

    with app.app_context():
        user = User(username="push_privacy", role="user", wxpusher_uid="UID_PRIVATE", push_enabled=True)
        user.set_password("pw123456")
        db_session.add(user)
        db_session.flush()

        disabled_member = FamilyMember(user_id=user.id, name="关闭预警成员")
        private_member = FamilyMember(user_id=user.id, name="私密成员")
        db_session.add_all([disabled_member, private_member])
        db_session.flush()
        db_session.add_all([
            FamilyMemberProfile(
                member_id=disabled_member.id,
                alert_enabled=False,
                privacy_level="family",
            ),
            FamilyMemberProfile(
                member_id=private_member.id,
                alert_enabled=True,
                privacy_level="private",
            ),
        ])
        for index, member in enumerate((disabled_member, private_member), start=1):
            code = f"9900000{index}"
            db_session.add(Pair(
                caregiver_id=user.id,
                member_id=member.id,
                community_code="都昌",
                location_query="都昌",
                elder_code=f"privacy-{index}",
                short_code=code,
                short_code_hash=hash_short_code(code),
                status="active",
                last_active_at=utcnow(),
            ))
        db_session.commit()

        sent = []
        monkeypatch.setattr(
            dispatch_mod,
            "wxpusher_send",
            lambda *args, **kwargs: sent.append((args, kwargs)) or {"ok": True},
        )
        _stub_dispatch_weather(monkeypatch, dispatch_mod)

        result = dispatch_mod.dispatch_alerts()

        assert result["deliveries"] == 0
        assert sent == []


def test_dispatch_minimizes_identity_data_sent_to_third_party(app, db_session, monkeypatch):
    from core.db_models import FamilyMember, FamilyMemberProfile, Pair, User
    from core.security import hash_short_code
    from core.time_utils import utcnow
    from services.push import dispatch as dispatch_mod

    with app.app_context():
        user = User(username="push_minimized", role="user", wxpusher_uid="UID_MIN", push_enabled=True)
        user.set_password("pw123456")
        db_session.add(user)
        db_session.flush()
        member = FamilyMember(user_id=user.id, name="不应外发的姓名")
        db_session.add(member)
        db_session.flush()
        db_session.add(FamilyMemberProfile(
            member_id=member.id,
            alert_enabled=True,
            privacy_level="family",
        ))
        code = "99112233"
        db_session.add(Pair(
            caregiver_id=user.id,
            member_id=member.id,
            community_code="都昌",
            location_query="都昌某路123号",
            elder_code="minimized-elder",
            short_code=code,
            short_code_hash=hash_short_code(code),
            status="active",
            last_active_at=utcnow(),
        ))
        db_session.commit()

        captured = {}

        def fake_send(_uid, title, content, url=None):
            captured.update({"title": title, "content": content, "url": url})
            return {"ok": True}

        monkeypatch.setattr(dispatch_mod, "wxpusher_send", fake_send)
        monkeypatch.setattr(
            dispatch_mod,
            "resolve_location",
            lambda _query, **_kwargs: {
                "location_code": "101240201",
                "provider": "amap",
                "display_name": "都昌某路123号",
            },
        )
        _stub_dispatch_weather(monkeypatch, dispatch_mod)

        result = dispatch_mod.dispatch_alerts()

        assert result["deliveries"] == 1
        assert "不应外发的姓名" not in captured["content"]
        assert "都昌某路123号" not in captured["content"]
        assert "地点：所在地区" in captured["content"]


@pytest.mark.parametrize('failure,reason', [
    ('array', 'invalid_response'), ('transport', 'transport_error'), ('rejection', 'provider_rejected'),
])
def test_batch_continues_and_retries_only_failed_recipient(app, db_session, monkeypatch, caplog, failure, reason):
    from core.db_models import AlertDelivery, Pair, UsageEvent, User, WeatherAlert
    from services.push import dispatch, wxpusher

    private = 'WX_SYNTHETIC_TOKEN-合成地址'
    app.config.update(WXPUSHER_APP_TOKEN='synthetic-token', WXPUSHER_API_BASE='https://push.example.invalid/api')
    users = [User(username=f'batch-{i}', password_hash='unused', push_enabled=True, wxpusher_uid=f'UID_{i}')
             for i in (1, 2)]
    db_session.add_all(users)
    db_session.flush()
    pairs = [Pair(caregiver_id=user.id, community_code='测试社区', elder_code=f'elder-{user.id}',
                  short_code=f'code-{user.id}') for user in users]
    db_session.add_all(pairs)
    db_session.commit()
    recipients = {user.wxpusher_uid: (user.id, pair.id) for user, pair in zip(users, pairs)}
    _stub_dispatch_weather(monkeypatch, dispatch)
    monkeypatch.setattr(dispatch, 'resolve_location', lambda *args, **kwargs: {
        'provider': 'map', 'location_code': '101240215', 'display_name': '测试社区',
    })
    calls = []

    def post(endpoint, **kwargs):
        uid, = kwargs['json']['uids']
        calls.append(uid)
        if len(calls) == 1:
            if failure == 'transport':
                raise requests.ConnectionError(private)
            body = [private] if failure == 'array' else {'code': 4001, 'msg': private}
        else:
            body = {'code': 1000, 'msg': private, 'data': [{'messageId': 1, 'uid': uid}]}
        result = requests.Response()
        result.status_code = 200
        result._content = json.dumps(body).encode()
        return result

    monkeypatch.setattr(wxpusher.requests, 'post', post)
    with caplog.at_level(logging.DEBUG):
        first = dispatch.dispatch_alerts()
        assert first == {'pairs': 2, 'locations': 1, 'alerts': 1, 'deliveries': 2, 'sent': 1, 'failed': 1}
        failed_uid, sent_uid = calls
        assert failed_uid != sent_uid
        retry = dispatch.dispatch_alerts()
        deduped = dispatch.dispatch_alerts()
    assert (retry['deliveries'], retry['sent'], retry['failed'], deduped['deliveries']) == (1, 1, 0, 0)
    assert calls == [failed_uid, sent_uid, failed_uid]
    deliveries = AlertDelivery.query.order_by(AlertDelivery.id).all()
    assert [(row.status, row.error) for row in deliveries] == [('failed', reason), ('sent', None), ('sent', None)]
    assert [(row.user_id, row.pair_id) for row in deliveries] == [recipients[uid] for uid in calls]
    events = UsageEvent.query.order_by(UsageEvent.id).all()
    assert [(row.event_type, row.source) for row in events] == [
        ('push_failed', 'cron'), ('push_sent', 'cron'), ('push_sent', 'cron'),
    ]
    assert [(row.user_id, row.pair_id) for row in events] == [recipients[uid] for uid in calls]
    assert private not in caplog.text
    for row in [*deliveries, *events, WeatherAlert.query.one()]:
        assert private not in repr([getattr(row, col.key) for col in row.__table__.columns])
