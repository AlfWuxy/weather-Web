# -*- coding: utf-8 -*-
"""公开行动 token 流程回归测试。"""

from datetime import timedelta
from io import BytesIO
import re

import pytest
from sqlalchemy import event
from werkzeug.datastructures import MultiDict

from core.db_models import CommunityDaily, DailyStatus, Debrief, Pair, PairActionToken, PairLink, UsageEvent, User
from core.security import hash_pair_token, hash_short_code
from core.time_utils import today_local, utcnow
from core.extensions import db


def _login(client, username, password):
    with client.session_transaction() as sess:
        sess["_csrf_token"] = "test-csrf-token"
    resp = client.post(
        "/login",
        data={
            "username": username,
            "password": password,
            "csrf_token": "test-csrf-token",
        },
        follow_redirects=False,
    )
    return resp


def _create_user(username="u_test", password="pass123"):
    user = User(username=username, role="user")
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    return user


@pytest.fixture(params=['short_code', 'token'])
def debrief_form(request, client, db_session, monkeypatch):
    user = _create_user('debrief-options-owner')
    token_route = request.param == 'token'
    code = '31415926'
    pair = Pair(
        caregiver_id=user.id, community_code='复盘测试社区', elder_code='synthetic-debrief', short_code=code,
        short_code_hash=hash_short_code(code), status='active',
        short_code_expires_at=utcnow() + timedelta(days=-1 if token_route else 1),
    )
    db_session.add(pair)
    db_session.flush()
    db_session.add(PairActionToken(pair_id=pair.id, token_hash=hash_pair_token('synthetic-debrief-token'),
                                   expires_at=utcnow() + timedelta(days=1)))
    db_session.commit()
    with client.session_transaction() as state:
        state['_csrf_token'] = 'debrief-options-csrf'
    monkeypatch.setattr('services.public_actions.get_weather_with_cache', lambda _location: (None, False))
    path = '/e/synthetic-debrief-token/debrief' if token_route else '/action/debrief'
    return pair, path, {'short_code': code, 'csrf_token': 'debrief-options-csrf'}


@pytest.mark.parametrize('optin', ['0', '1'])
def test_debrief_accepts_each_displayed_option_and_empty_fields(debrief_form, client, optin):
    pair, path, base = debrief_form
    fields = [
        ('question_1', '今天做得怎么样？', ('完成', '部分完成', '未完成')),
        ('question_2', '主要是谁帮了你？', ('家人', '邻里', '社区服务', '无')),
        ('question_3', '还需要更多帮忙吗？', ('需要', '不需要', '不确定')),
    ]
    cases = [
        ('完成', '家人', '需要'), ('部分完成', '邻里', '不需要'), ('未完成', '社区服务', '不确定'),
        (None, '无', ''), ('', '', ''), (None, None, None),
    ]
    for number, values in enumerate(cases, 1):
        answers = {name: value for (name, _, _), value in zip(fields, values) if value is not None}
        if not any(answers.values()):
            answers['difficulty'] = '往返不便'
        response = client.post(path, data={**base, **answers, 'debrief_optin': optin})
        assert response.status_code == 200
        if number == 1:
            body = response.get_data(as_text=True)
            assert '这里不会发出求助' in body and '不会自动通知家人' in body
            assert 'debriefSection.scrollIntoView' not in body
            blocks = re.findall(
                r'<label class="form-label" for="answer-question_\d">([^<]+)</label>\s*'
                r'<select class="form-select" name="(question_\d)" id="answer-\2"[^>]*>(.*?)</select>',
                response.get_data(as_text=True), re.S,
            )
            assert [(name, label) for label, name, _ in blocks] == [(name, label) for name, label, _ in fields]
            for (_, _, html), (_, _, options) in zip(blocks, fields):
                assert re.findall(r'<option value="([^"]*)">([^<]*)</option>', html) == [
                    ('', '请选择'), *((value, value) for value in options),
                ]
        rows = Debrief.query.order_by(Debrief.id).all()
        assert len(rows) == (1 if optin == '1' else number)
        assert rows[-1].pair_id == (pair.id if optin == '1' else None)
        assert (rows[-1].question_1, rows[-1].question_2, rows[-1].question_3) == tuple(value or None for value in values)
    assert DailyStatus.query.one().debrief_optin is (optin == '1')
    assert UsageEvent.query.filter_by(event_type='feedback_submitted').count() == len(cases)
    assert (PairActionToken.query.one().used_at is not None) == path.startswith('/e/')


@pytest.mark.parametrize('optin', ['0', '1'])
def test_debrief_rejects_invalid_options_before_any_write(debrief_form, client, db_session, optin):
    pair, path, base = debrief_form
    empty_response = client.post(path, data={**base, 'debrief_optin': optin, 'question_1': '合成未列选项'})
    assert empty_response.status_code == 302
    assert Debrief.query.count() == DailyStatus.query.count() == CommunityDaily.query.count() == 0
    assert UsageEvent.query.filter_by(event_type='feedback_submitted').count() == 0
    assert PairActionToken.query.one().used_at is None
    day = today_local()
    saved = Debrief(pair_id=pair.id, date=day, community_code=pair.community_code,
                    question_1='部分完成', question_2='邻里', question_3='不确定', difficulty='原有合成内容')
    db_session.add_all([saved, DailyStatus(pair_id=pair.id, status_date=day, community_code=pair.community_code,
                                           debrief_optin=(optin == '0'))])
    db_session.commit()
    invalid = [
        ('question_1', ['合成未列选项']), ('question_2', ['完成']), ('question_3', ['家人']),
        ('question_1', ['完成 ']), ('question_2', ['家人' + '合成' * 160]),
        ('question_3', ['需要', '需要']), ('question_1', ['', '完成']),
        ('difficulty', ['未核实文本']), ('difficulty', ['天气不便', '天气不便']),
        ('difficulty', [(BytesIO(b'synthetic'), 'fixture.txt')]), ('notes', ['未核实文本']),
        ('debrief_optin', ['1', '0']), ('debrief_optin', ['yes']),
        ('question_2', ['邻里', '合成未列选项']), ('question_3', [(BytesIO(b'synthetic'), 'fixture.txt')]),
    ]
    writes = []

    def record_write(_conn, _cursor, statement, *_):
        if statement.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')):
            writes.append(statement.split()[0])

    engine = db.engine
    event.listen(engine, 'before_cursor_execute', record_write)
    try:
        for name, values in invalid:
            data = MultiDict({**base, 'debrief_optin': optin, 'difficulty': '天气不便'})
            data.setlist(name, values)
            response = client.post(path, data=data, follow_redirects=True)
            assert [hop.status_code for hop in response.history] == [302]
            assert '事后记录没有保存。请重新打开页面，至少选一项再提交。' in response.get_data(as_text=True)
            assert '合成未列选项' not in response.get_data(as_text=True)
        # 绑定失败先返回原有绑定提示，不展示复盘校验结果。
        response = client.post(path, data={**base, 'short_code': '00000000', 'question_1': '合成未列选项'},
                               follow_redirects=True)
        assert '短码无效或已失效' in response.get_data(as_text=True)
        assert '事后记录没有保存' not in response.get_data(as_text=True)
    finally:
        event.remove(engine, 'before_cursor_execute', record_write)
    assert writes == []
    db_session.expire_all()
    row = Debrief.query.one()
    assert (row.question_1, row.question_2, row.question_3, row.difficulty) == ('部分完成', '邻里', '不确定', '原有合成内容')
    assert DailyStatus.query.one().debrief_optin is (optin == '0')
    assert PairActionToken.query.one().used_at is None
    assert CommunityDaily.query.count() == 0
    assert UsageEvent.query.filter_by(event_type='feedback_submitted').count() == 0


def test_action_context_does_not_persist_mock_weather_risk(app, monkeypatch):
    """模拟天气只能保留安全确认入口，不能落库风险等级。"""
    from services.public_actions import _build_action_context

    with app.app_context():
        db.create_all()
        user = _create_user("mock_action_user", "mock_action_pass")
        pair = Pair(
            caregiver_id=user.id,
            community_code="都昌",
            location_query="都昌",
            elder_code="elder-mock-action",
            short_code="12121212",
            short_code_hash=hash_short_code("12121212"),
            status="active",
            created_at=utcnow(),
            last_active_at=utcnow(),
        )
        db.session.add(pair)
        db.session.commit()

        monkeypatch.setattr(
            'services.public_actions.get_weather_with_cache',
            lambda _location: ({
                'temperature': 20.0,
                'temperature_max': 25.0,
                'temperature_min': 15.0,
                'humidity': 60.0,
                'data_source': 'Demo',
                'is_mock': True,
            }, False),
        )

        status, actions, _resources, weather, heat_result, risk_label, reasons = (
            _build_action_context(pair, today_local())
        )
        db.session.commit()

        assert status.risk_level is None
        assert actions == []
        assert weather is None
        assert heat_result is None
        assert risk_label is None
        assert reasons == []


def test_debrief_commits_feedback_before_loading_display_weather(debrief_form, client, db_session, monkeypatch):
    pair, path, base = debrief_form
    weather = {'data_source': 'QWeather', 'temperature': 29, 'temperature_max': 32,
               'temperature_min': 25, 'humidity': 65}
    monkeypatch.setattr('services.public_actions.get_weather_with_cache', lambda _: (weather, True))
    monkeypatch.setattr('services.public_actions.assess_heat_weather', lambda *_: ({'risk_score': 60}, '高风险'))

    from flask import template_rendered

    displayed = []

    def capture(sender, template, context, **extra):
        displayed.append(context['risk_label'])

    with template_rendered.connected_to(capture, client.application):
        response = client.post(path, data={**base, 'debrief_optin': '1', 'question_1': '完成'})
    assert response.status_code == 200
    assert displayed == ['高风险']
    # 验证页面展示与已持久化的反馈，避免依赖测试期间尚未清理的会话。
    db_session.rollback()
    status = DailyStatus.query.one()
    assert status.risk_level is None and status.debrief_optin
    assert Debrief.query.filter_by(pair_id=pair.id).one().question_1 == '完成'


def test_pair_management_can_create_pair(app, client):
    """Web 端创建绑定不应因 _generate_elder_code 缺失而失败。"""
    with app.app_context():
        db.create_all()
        user = _create_user("pair_user", "pair_pass")
        user_id = user.id

    resp = _login(client, "pair_user", "pair_pass")
    assert resp.status_code == 302

    with client.session_transaction() as sess:
        csrf_token = sess.get("_csrf_token")

    resp = client.post(
        "/pairs",
        data={"location_query": "北京市", "csrf_token": csrf_token},
        follow_redirects=True,
    )
    assert resp.status_code == 200

    with app.app_context():
        pair = Pair.query.filter_by(caregiver_id=user_id).first()
        assert pair is not None
        assert bool(pair.elder_code)
        assert bool(pair.short_code)
        assert pair.short_code_expires_at is not None


def test_token_route_rejects_mismatched_token(app, client):
    """带 token 路由必须校验 token 与短码绑定关系。"""
    with app.app_context():
        db.create_all()
        user = _create_user("token_user_a", "token_pass_a")

        short_code = "99887766"
        pair = Pair(
            caregiver_id=user.id,
            community_code="都昌",
            location_query="都昌",
            elder_code="elder-a",
            short_code=short_code,
            short_code_hash=hash_short_code(short_code),
            status="active",
            created_at=utcnow(),
            last_active_at=utcnow(),
        )
        db.session.add(pair)
        db.session.flush()

        link = PairLink(
            caregiver_id=user.id,
            short_code=short_code,
            short_code_hash=hash_short_code(short_code),
            token_hash=hash_pair_token("valid-token-a"),
            community_code="都昌",
            status="redeemed",
            pair_id=pair.id,
            expires_at=utcnow() + timedelta(days=1),
            created_at=utcnow(),
        )
        db.session.add(link)
        db.session.commit()
        pair_id = pair.id

    with client.session_transaction() as sess:
        sess["_csrf_token"] = "token-csrf-a"

    resp = client.post(
        "/e/wrong-token-a/checkin",
        data={"short_code": "99887766", "csrf_token": "token-csrf-a"},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert "/action" in (resp.headers.get("Location") or "")

    with app.app_context():
        status = DailyStatus.query.filter_by(pair_id=pair_id, status_date=today_local()).first()
        assert status is None or status.confirmed_at is None


def test_token_route_accepts_valid_token(app, client):
    """带 token 路由在 token 正确时应允许正常提交。"""
    with app.app_context():
        db.create_all()
        user = _create_user("token_user_b", "token_pass_b")

        short_code = "88776655"
        pair = Pair(
            caregiver_id=user.id,
            community_code="都昌",
            location_query="都昌",
            elder_code="elder-b",
            short_code=short_code,
            short_code_hash=hash_short_code(short_code),
            status="active",
            created_at=utcnow(),
            last_active_at=utcnow(),
        )
        db.session.add(pair)
        db.session.flush()

        link = PairLink(
            caregiver_id=user.id,
            short_code=short_code,
            short_code_hash=hash_short_code(short_code),
            token_hash=hash_pair_token("valid-token-b"),
            community_code="都昌",
            status="redeemed",
            pair_id=pair.id,
            expires_at=utcnow() + timedelta(days=1),
            created_at=utcnow(),
        )
        db.session.add(link)
        db.session.commit()
        pair_id = pair.id

    with client.session_transaction() as sess:
        sess["_csrf_token"] = "token-csrf-b"

    resp = client.post(
        "/e/valid-token-b/checkin",
        data={"short_code": "88776655", "csrf_token": "token-csrf-b"},
        follow_redirects=False,
    )
    assert resp.status_code == 200

    with app.app_context():
        status = DailyStatus.query.filter_by(pair_id=pair_id, status_date=today_local()).first()
        assert status is not None
        assert status.confirmed_at is not None


def test_pair_action_token_route_accepts_valid_token(app, client):
    """新的行动 token 表应支持带 token 的确认路径。"""
    with app.app_context():
        db.create_all()
        user = _create_user("action_token_user", "action_token_pass")

        short_code = "77889900"
        pair = Pair(
            caregiver_id=user.id,
            community_code="都昌",
            location_query="都昌",
            elder_code="elder-action-token",
            short_code=short_code,
            short_code_hash=hash_short_code(short_code),
            short_code_expires_at=utcnow() + timedelta(days=90),
            status="active",
            created_at=utcnow(),
            last_active_at=utcnow(),
        )
        db.session.add(pair)
        db.session.flush()

        db.session.add(PairActionToken(
            pair_id=pair.id,
            token_hash=hash_pair_token("valid-action-token"),
            expires_at=utcnow() + timedelta(days=90),
            created_at=utcnow(),
        ))
        db.session.commit()
        pair_id = pair.id

    with client.session_transaction() as sess:
        sess["_csrf_token"] = "action-token-csrf"

    resp = client.post(
        "/e/valid-action-token/checkin",
        data={"short_code": "77889900", "csrf_token": "action-token-csrf"},
        follow_redirects=False,
    )

    assert resp.status_code == 200
    with app.app_context():
        status = DailyStatus.query.filter_by(pair_id=pair_id, status_date=today_local()).first()
        assert status is not None
        assert status.confirmed_at is not None


def test_pair_action_token_route_rejects_expired_token(app, client):
    """过期行动 token 不能提交确认。"""
    with app.app_context():
        db.create_all()
        user = _create_user("expired_action_token_user", "expired_action_token_pass")

        short_code = "11224466"
        pair = Pair(
            caregiver_id=user.id,
            community_code="都昌",
            location_query="都昌",
            elder_code="elder-expired-token",
            short_code=short_code,
            short_code_hash=hash_short_code(short_code),
            short_code_expires_at=utcnow() + timedelta(days=90),
            status="active",
            created_at=utcnow(),
            last_active_at=utcnow(),
        )
        db.session.add(pair)
        db.session.flush()
        db.session.add(PairActionToken(
            pair_id=pair.id,
            token_hash=hash_pair_token("expired-action-token"),
            expires_at=utcnow() - timedelta(seconds=1),
            created_at=utcnow() - timedelta(days=91),
        ))
        db.session.commit()
        pair_id = pair.id

    with client.session_transaction() as sess:
        sess["_csrf_token"] = "expired-action-token-csrf"

    resp = client.post(
        "/e/expired-action-token/checkin",
        data={"short_code": "11224466", "csrf_token": "expired-action-token-csrf"},
        follow_redirects=False,
    )

    assert resp.status_code == 302
    with app.app_context():
        status = DailyStatus.query.filter_by(pair_id=pair_id, status_date=today_local()).first()
        assert status is None or status.confirmed_at is None


def test_generated_action_token_survives_short_code_expiry_and_is_reused(app, client):
    """新行动 token 使用自己的有效期，重复渲染链接不应持续新增记录。"""
    from services.pairing import build_pair_action_link

    with app.app_context():
        db.create_all()
        user = _create_user("generated_token_user", "generated_token_pass")
        pair = Pair(
            caregiver_id=user.id,
            community_code="都昌",
            location_query="都昌",
            elder_code="elder-generated-token",
            short_code="55667788",
            short_code_hash=hash_short_code("55667788"),
            short_code_expires_at=utcnow() - timedelta(seconds=1),
            status="active",
            created_at=utcnow() - timedelta(days=91),
            last_active_at=utcnow(),
        )
        db.session.add(pair)
        db.session.flush()
        pair_id = pair.id

        with app.test_request_context("/pairs"):
            first_link = build_pair_action_link(pair, external=False)
        db.session.commit()
        db.session.expire_all()

        pair = db.session.get(Pair, pair_id)
        with app.test_request_context("/pairs"):
            second_link = build_pair_action_link(pair, external=False)
        db.session.commit()

        assert first_link == second_link
        assert PairActionToken.query.filter_by(pair_id=pair_id).count() == 1
        token = first_link.rsplit("/e/", 1)[-1].split("?", 1)[0]

    with client.session_transaction() as sess:
        sess["_csrf_token"] = "generated-token-csrf"

    response = client.post(
        f"/e/{token}/checkin",
        data={"short_code": "55667788", "csrf_token": "generated-token-csrf"},
        follow_redirects=False,
    )

    assert response.status_code == 200
    with app.app_context():
        status = DailyStatus.query.filter_by(pair_id=pair_id, status_date=today_local()).one()
        assert status.confirmed_at is not None
        assert PairActionToken.query.filter_by(pair_id=pair_id).count() == 1


def test_help_does_not_count_as_confirmation(app, client):
    """求助只写 help_flag，不能抬高行动确认率。"""
    with app.app_context():
        db.create_all()
        user = _create_user("help_only_user", "help_only_pass")
        pair = Pair(
            caregiver_id=user.id,
            community_code="求助口径社区",
            location_query="都昌",
            elder_code="elder-help-only",
            short_code="44332211",
            short_code_hash=hash_short_code("44332211"),
            status="active",
            created_at=utcnow(),
            last_active_at=utcnow(),
        )
        db.session.add(pair)
        db.session.commit()
        pair_id = pair.id

    with client.session_transaction() as sess:
        sess["_csrf_token"] = "help-only-csrf"

    response = client.post(
        "/action/help",
        data={"short_code": "44332211", "csrf_token": "help-only-csrf"},
        follow_redirects=False,
    )

    assert response.status_code == 200
    with app.app_context():
        status = DailyStatus.query.filter_by(pair_id=pair_id, status_date=today_local()).one()
        aggregate = CommunityDaily.query.filter_by(
            community_code="求助口径社区",
            date=today_local(),
        ).one()
        assert status.help_flag is True
        assert status.confirmed_at is None
        assert aggregate.confirm_rate == 0


def test_token_debrief_checks_binding_and_respects_feedback_optin(app, client):
    """复盘 GET 页面也必须校验 token 与短码绑定。"""
    with app.app_context():
        db.create_all()
        user = _create_user("debrief_get_user", "debrief_get_pass")
        pair = Pair(
            caregiver_id=user.id,
            community_code="都昌",
            location_query="都昌",
            elder_code="elder-debrief-get",
            short_code="33445566",
            short_code_hash=hash_short_code("33445566"),
            short_code_expires_at=utcnow() + timedelta(days=90),
            status="active",
            created_at=utcnow(),
            last_active_at=utcnow(),
        )
        db.session.add(pair)
        db.session.flush()
        db.session.add(PairActionToken(
            pair_id=pair.id,
            token_hash=hash_pair_token("right-debrief-token"),
            expires_at=utcnow() + timedelta(days=90),
            created_at=utcnow(),
        ))
        db.session.commit()
        pair_id = pair.id

    with client.session_transaction() as sess:
        sess["pair_session_id"] = pair_id
        sess["pair_session_code"] = "33445566"

    resp = client.get("/e/wrong-debrief-token/debrief?short_code=33445566", follow_redirects=False)

    assert resp.status_code == 302
    assert "/e/wrong-debrief-token" in resp.headers["Location"]

    action = "/e/right-debrief-token"
    response = client.get(action + "/debrief?short_code=33445566")
    assert response.status_code == 200
    assert 'debriefSection.scrollIntoView' in response.get_data(as_text=True)
    for suffix in ("/checkin", "/help", "/debrief"):
        assert f'action="{action}{suffix}"' in response.get_data(as_text=True)
    with client.session_transaction() as state:
        csrf = state['_csrf_token']
    for optin in ('0', '1', '1'):
        response = client.post(action + '/debrief', data={
            'short_code': '33445566', 'csrf_token': csrf, 'debrief_optin': optin, 'question_2': '邻里',
        })
        assert response.status_code == 200
    with app.app_context():
        pair = Pair.query.filter_by(short_code='33445566').one()
        assert Debrief.query.filter_by(pair_id=None).count() == 1
        assert Debrief.query.filter_by(pair_id=pair.id).count() == 1
        assert DailyStatus.query.filter_by(pair_id=pair.id).one().debrief_optin


def test_legacy_short_code_rejects_expired_pair(app, client):
    """旧短码入口超过过渡期后不能提交行动。"""
    with app.app_context():
        db.create_all()
        user = _create_user("expired_short_code_user", "expired_short_code_pass")
        pair = Pair(
            caregiver_id=user.id,
            community_code="都昌",
            location_query="都昌",
            elder_code="elder-expired-short",
            short_code="66554433",
            short_code_hash=hash_short_code("66554433"),
            short_code_expires_at=utcnow() - timedelta(seconds=1),
            status="active",
            created_at=utcnow() - timedelta(days=91),
            last_active_at=utcnow(),
        )
        db.session.add(pair)
        db.session.commit()
        pair_id = pair.id

    with client.session_transaction() as sess:
        sess["_csrf_token"] = "expired-short-csrf"

    resp = client.post(
        "/action/confirm",
        data={"short_code": "66554433", "csrf_token": "expired-short-csrf"},
        follow_redirects=False,
    )

    assert resp.status_code == 302
    with app.app_context():
        status = DailyStatus.query.filter_by(pair_id=pair_id, status_date=today_local()).first()
        assert status is None or status.confirmed_at is None


def test_session_pair_must_match_submitted_short_code(app, client):
    """旧 session 不能覆盖表单里提交的另一个短码。"""
    with app.app_context():
        db.create_all()
        user = _create_user("session_mismatch_user", "session_mismatch_pass")
        pair_a = Pair(
            caregiver_id=user.id,
            community_code="都昌",
            location_query="都昌",
            elder_code="elder-session-a",
            short_code="10101010",
            short_code_hash=hash_short_code("10101010"),
            short_code_expires_at=utcnow() + timedelta(days=90),
            status="active",
            created_at=utcnow(),
            last_active_at=utcnow(),
        )
        pair_b = Pair(
            caregiver_id=user.id,
            community_code="都昌",
            location_query="都昌",
            elder_code="elder-session-b",
            short_code="20202020",
            short_code_hash=hash_short_code("20202020"),
            short_code_expires_at=utcnow() + timedelta(days=90),
            status="active",
            created_at=utcnow(),
            last_active_at=utcnow(),
        )
        db.session.add_all([pair_a, pair_b])
        db.session.commit()
        pair_a_id = pair_a.id
        pair_b_id = pair_b.id

    with client.session_transaction() as sess:
        sess["_csrf_token"] = "session-mismatch-csrf"
        sess["pair_session_id"] = pair_a_id
        sess["pair_session_code"] = "10101010"

    resp = client.post(
        "/action/confirm",
        data={"short_code": "20202020", "csrf_token": "session-mismatch-csrf"},
        follow_redirects=False,
    )

    assert resp.status_code == 302
    with app.app_context():
        assert DailyStatus.query.filter_by(pair_id=pair_a_id, status_date=today_local()).first() is None
        assert DailyStatus.query.filter_by(pair_id=pair_b_id, status_date=today_local()).first() is None


def test_debrief_no_implicit_help_and_optout_hides_older_answer(debrief_form, client):
    from core.action_codes import visible_debrief

    pair, path, base = debrief_form
    assert client.post(path, data=base).status_code == 302
    assert Debrief.query.count() == 0
    shared = client.post(path, data={**base, 'question_3': '需要', 'debrief_optin': '1'})
    assert shared.status_code == 200
    body = shared.get_data(as_text=True)
    assert '这里不会发出求助' in body and '需要帮忙，请点“我需要帮忙”' in body
    assert 'aria-describedby="debriefHelp"' in body and 'aria-describedby="debriefPrivacy"' in body
    assert '允许这位家人查看我今天填的内容' in body
    assert '新的查看设置才生效' in body
    assert '已允许这位家人查看今天的回答' in body
    assert '不勾选也会保存回答' in body and '<textarea class="form-control" name="difficulty"' not in body
    assert 'id="answer-difficulty"' in body and 'value="天气不便"' in body
    status = DailyStatus.query.one()
    visible = Debrief.query.filter_by(pair_id=pair.id).one()
    assert visible_debrief(visible, status)['question_3'] == '需要'
    assert not status.help_flag and not status.confirmed_at
    assert client.post(path, data={**base, 'question_2': '无'}).status_code == 200
    assert not DailyStatus.query.one().debrief_optin
    assert Debrief.query.filter_by(pair_id=pair.id).one().question_3 == '需要'
    assert visible_debrief(visible, status) is None
    assert Debrief.query.filter_by(pair_id=None).one().question_2 == '无'
    assert UsageEvent.query.filter_by(event_type='help_flagged').count() == 0


def test_lookup_explains_short_code_and_private_scope(client):
    page = client.get('/elder')
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert '确认和求助' in body and '短码和链接都别转发' in body
    assert 'for="shortCode"' in body and 'id="shortCode"' in body and 'inputmode="numeric"' in body
    assert '8 位数字' in body and '打开大字版' in body
