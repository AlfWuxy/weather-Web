# -*- coding: utf-8 -*-
"""API 与预报输入边界回归测试。"""

from datetime import date
import math
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _create_mp_user_and_token(app, db_session, *, uid="UID_KEEP", push_enabled=True):
    from core.db_models import User
    from core.usage import create_api_token

    with app.app_context():
        user = User(
            username="mp_boundary_user",
            role="user",
            wxpusher_uid=uid,
            push_enabled=push_enabled,
        )
        user.set_password("pw123456")
        db_session.add(user)
        db_session.commit()
        return user.id, create_api_token(user.id, name="boundary")


def test_mp_me_patch_preserves_omitted_fields_and_disables_push_when_uid_removed(
    app,
    client,
    db_session,
):
    user_id, token = _create_mp_user_and_token(app, db_session)
    headers = {"Authorization": f"Bearer {token}"}

    disable_response = client.patch(
        "/mp/api/v1/me",
        json={"push_enabled": "false"},
        headers=headers,
    )
    assert disable_response.status_code == 200
    assert disable_response.get_json()["data"] == {
        "wxpusher_uid": "UID_KEEP",
        "push_enabled": False,
    }

    enable_response = client.patch(
        "/mp/api/v1/me",
        json={"push_enabled": True},
        headers=headers,
    )
    assert enable_response.status_code == 200
    assert enable_response.get_json()["data"]["push_enabled"] is True

    remove_uid_response = client.patch(
        "/mp/api/v1/me",
        json={"wxpusher_uid": ""},
        headers=headers,
    )
    assert remove_uid_response.status_code == 200
    assert remove_uid_response.get_json()["data"] == {
        "wxpusher_uid": None,
        "push_enabled": False,
    }

    from core.db_models import User

    with app.app_context():
        user = db_session.get(User, user_id)
        assert user.wxpusher_uid is None
        assert user.push_enabled is False


def test_mp_me_patch_rejects_ambiguous_boolean_without_partial_update(
    app,
    client,
    db_session,
):
    user_id, token = _create_mp_user_and_token(app, db_session)

    response = client.patch(
        "/mp/api/v1/me",
        json={"wxpusher_uid": "UID_CHANGED", "push_enabled": "yes"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "invalid_push_enabled"

    from core.db_models import User

    with app.app_context():
        user = db_session.get(User, user_id)
        assert user.wxpusher_uid == "UID_KEEP"
        assert user.push_enabled is True


def test_mp_events_reports_usage_write_failure(app, client, db_session, monkeypatch):
    import blueprints.mp_api as mp_api_module

    _, token = _create_mp_user_and_token(app, db_session)
    monkeypatch.setattr(mp_api_module, "log_usage_event", lambda *args, **kwargs: None)

    response = client.post(
        "/mp/api/v1/events",
        json={"event_type": "template_view"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 503
    assert response.get_json() == {
        "success": False,
        "error": "event_write_failed",
    }


def test_web_events_reports_usage_write_failure(
    authenticated_client,
    monkeypatch,
):
    import services.api_service as api_service_module

    monkeypatch.setattr(api_service_module, "log_usage_event", lambda *args, **kwargs: None)
    with authenticated_client.session_transaction() as session:
        session["_csrf_token"] = "event-boundary-csrf"

    response = authenticated_client.post(
        "/api/v1/events",
        json={"event_type": "template_view"},
        headers={"X-CSRF-Token": "event-boundary-csrf"},
    )

    assert response.status_code == 503
    assert response.get_json() == {
        "success": False,
        "error": "event_write_failed",
    }


@pytest.mark.parametrize("invalid_temp", [float("nan"), float("inf"), float("-inf")])
def test_forecast_api_rejects_nonfinite_temperatures(
    authenticated_client,
    monkeypatch,
    invalid_temp,
):
    import services.forecast_service as forecast_module

    monkeypatch.setattr(forecast_module, "get_forecast_service", lambda: object())
    with authenticated_client.session_transaction() as session:
        session["_csrf_token"] = "forecast-boundary-csrf"

    response = authenticated_client.post(
        "/api/forecast/7day",
        json={"forecast_temps": [invalid_temp, 21, 22, 23, 24, 25, 26]},
        headers={"X-CSRF-Token": "forecast-boundary-csrf"},
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "invalid_forecast_temps"


@pytest.mark.parametrize(
    ("payload", "expected_error"),
    [
        ({"temperature": float("nan")}, "invalid_temperature"),
        (
            {"temperature": 20, "lag_temperatures": [20, float("inf")]},
            "invalid_lag_temperatures",
        ),
    ],
)
def test_forecast_daily_api_rejects_nonfinite_temperatures_before_prediction(
    authenticated_client,
    monkeypatch,
    payload,
    expected_error,
):
    import services.forecast_service as forecast_module

    monkeypatch.setattr(
        forecast_module,
        "get_forecast_service",
        lambda: (_ for _ in ()).throw(AssertionError("无效输入不应触发预测")),
    )
    with authenticated_client.session_transaction() as session:
        session["_csrf_token"] = "forecast-daily-boundary-csrf"

    response = authenticated_client.post(
        "/api/forecast/daily",
        json=payload,
        headers={"X-CSRF-Token": "forecast-daily-boundary-csrf"},
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == expected_error


def test_forecast_daily_api_rejects_missing_or_invalid_temperature_and_lags(
    authenticated_client,
    monkeypatch,
):
    import services.forecast_service as forecast_module

    captured = {}

    class ForecastStub:
        def predict_daily_visits(self, temperature, lag_temps, month, dow):
            captured.update(
                temperature=temperature,
                lag_temps=lag_temps,
                month=month,
                dow=dow,
            )
            return {"point_estimate": 1}

    monkeypatch.setattr(forecast_module, "get_forecast_service", ForecastStub)
    with authenticated_client.session_transaction() as session:
        session["_csrf_token"] = "forecast-daily-fail-closed-csrf"

    headers = {"X-CSRF-Token": "forecast-daily-fail-closed-csrf"}

    missing_resp = authenticated_client.post("/api/forecast/daily", json={}, headers=headers)
    assert missing_resp.status_code == 400
    assert missing_resp.get_json()["error"] == "missing_temperature"

    bad_temp_resp = authenticated_client.post(
        "/api/forecast/daily",
        json={"temperature": "bad", "lag_temperatures": [20, None, 19]},
        headers=headers,
    )
    assert bad_temp_resp.status_code == 400
    assert bad_temp_resp.get_json()["error"] == "invalid_temperature"

    bad_lag_resp = authenticated_client.post(
        "/api/forecast/daily",
        json={"temperature": 25.0, "lag_temperatures": [20, None, "bad"]},
        headers=headers,
    )
    assert bad_lag_resp.status_code == 400
    assert bad_lag_resp.get_json()["error"] == "invalid_lag_temperatures"

    ok_resp = authenticated_client.post(
        "/api/forecast/daily",
        json={"temperature": 25.5, "lag_temperatures": [24.0, None, 23.0], "month": 7, "day_of_week": 2},
        headers=headers,
    )
    assert ok_resp.status_code == 200
    assert captured["temperature"] == 25.5
    assert captured["lag_temps"] == [24.0, None, 23.0]


@pytest.mark.parametrize(
    ("payload", "expected_error"),
    [
        ({"temperature": float("inf")}, "invalid_temperature"),
        (
            {"temperature": 20, "lag_temperatures": [20, float("nan")]},
            "invalid_lag_temperatures",
        ),
    ],
)
def test_dlnm_api_rejects_nonfinite_temperatures_before_calculation(
    authenticated_client,
    monkeypatch,
    payload,
    expected_error,
):
    import services.dlnm_risk_service as dlnm_module

    monkeypatch.setattr(
        dlnm_module,
        "get_dlnm_service",
        lambda: (_ for _ in ()).throw(AssertionError("无效输入不应触发风险计算")),
    )
    with authenticated_client.session_transaction() as session:
        session["_csrf_token"] = "dlnm-boundary-csrf"

    response = authenticated_client.post(
        "/api/dlnm/risk",
        json=payload,
        headers={"X-CSRF-Token": "dlnm-boundary-csrf"},
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == expected_error


@pytest.mark.parametrize("invalid_temp", [float("nan"), float("inf"), float("-inf")])
def test_forecast_service_rejects_nonfinite_direct_input(invalid_temp):
    from services.forecast_service import ForecastService

    service = ForecastService.__new__(ForecastService)

    with pytest.raises(ValueError, match="finite"):
        service.generate_7day_forecast(
            [invalid_temp, 21, 22, 23, 24, 25, 26],
            start_date=date(2026, 7, 15),
        )


def test_forecast_normalization_never_propagates_nonfinite_optional_values():
    from services.forecast_service import ForecastService

    service = ForecastService.__new__(ForecastService)
    normalized = service._normalize_forecast_entry(
        {
            "temperature": float("nan"),
            "temperature_max": float("inf"),
            "temperature_min": float("-inf"),
            "humidity": float("nan"),
        }
    )

    assert normalized["temp"] is None
    assert normalized["temp_available"] is False
    assert normalized["temp_max"] is None
    assert normalized["temp_min"] is None
    assert normalized["humidity"] is None


def test_miniprogram_temperature_views_preserve_zero_celsius():
    # 两处模板共用核验后的数值，真实 0°C 的运行结果另有 Node 回归。
    pages = PROJECT_ROOT / "miniprogram/pages"
    validator = (pages / "alerts/snapshot.js").read_text(encoding="utf-8")
    assert "const low = data.temperature_min;" in validator and "const high = data.temperature_max;" in validator
    assert ".every(Number.isFinite)" in validator
    for name in ("elders", "alerts", "template"):
        source = (pages / name / "index.js").read_text(encoding="utf-8")
        view = (pages / name / "index.wxml").read_text(encoding="utf-8")
        assert "forecast.low" in source + view and "forecast.high" in source + view


def test_miniprogram_auth_errors_are_centralized_and_binding_errors_are_distinct():
    request_js = (PROJECT_ROOT / "miniprogram/utils/request.js").read_text(encoding="utf-8")
    bind_js = (PROJECT_ROOT / "miniprogram/pages/bind-token/index.js").read_text(encoding="utf-8")

    assert "clearTokenAndRebind();" in request_js
    assert "wx.removeStorageSync('api_token');" in request_js
    assert "wx.reLaunch({ url: `/${BIND_TOKEN_ROUTE}` });" in request_js
    assert "error.code === 'unauthorized'" in request_js

    for kind in ("token", "config", "network", "service"):
        assert f"error.kind === '{kind}'" in bind_js
    assert "Token 无效或已失效" in bind_js
    assert "服务配置有误" in bind_js
    assert "网络连接失败" in bind_js
    assert "服务暂时不可用" in bind_js


def test_miniprogram_invalid_pair_deep_links_return_to_list():
    for relative_path in (
        "miniprogram/pages/alerts/index.js",
        "miniprogram/pages/template/index.js",
        "miniprogram/pages/elder-edit/index.js",
    ):
        source = (PROJECT_ROOT / relative_path).read_text(encoding="utf-8")
        assert "/^[1-9]\\d*$/.test(text)" in source
        assert "Number.isSafeInteger(pairId)" in source
        assert "showInvalidPairAndReturn()" in source
        assert "监测对象不存在或链接已失效" in source
        assert "wx.reLaunch({ url: '/pages/elders/index' })" in source


def test_miniprogram_monitoring_copy_matches_actual_behavior():
    template_js = (PROJECT_ROOT / "miniprogram/pages/template/index.js").read_text(encoding="utf-8")
    edit_wxml = (PROJECT_ROOT / "miniprogram/pages/elder-edit/index.wxml").read_text(encoding="utf-8")

    assert "【低温提醒】" in template_js
    assert "【寒潮提醒】" not in template_js
    assert "编辑监测信息" in edit_wxml
    assert "用于记录家庭监测档案" in edit_wxml
    assert "当前提醒话术不会根据慢病信息自动调整" in edit_wxml


def test_dlnm_api_rejects_missing_and_string_temperature(authenticated_client):
    with authenticated_client.session_transaction() as session:
        session["_csrf_token"] = "dlnm-missing-temp-csrf"
    headers = {"X-CSRF-Token": "dlnm-missing-temp-csrf"}

    missing_resp = authenticated_client.post("/api/dlnm/risk", json={}, headers=headers)
    assert missing_resp.status_code == 400
    assert missing_resp.get_json()["error"] == "missing_temperature"

    bad_resp = authenticated_client.post(
        "/api/dlnm/risk",
        json={"temperature": "bad"},
        headers=headers,
    )
    assert bad_resp.status_code == 400
    assert bad_resp.get_json()["error"] == "invalid_temperature"


def test_comprehensive_alert_applies_cap_idempotent_gate(authenticated_client, monkeypatch):
    import hashlib
    from datetime import timedelta
    from services.weather_alerts import current_snapshot, project_alerts
    from core.time_utils import today_local, utcnow

    start = today_local()
    now = utcnow()
    point = "116.20,29.27"
    stamp = (now - timedelta(minutes=1)).isoformat()
    batch = {"forecast_point_hash": hashlib.sha256(point.encode()).hexdigest(), "update_time_kind": "provider"}
    meta = {"source": "QWeather", "update_time": stamp, "location_code": point, **batch}
    alert = {
        "id": "hot", "headline": "高温红色预警", "eventType": {"name": "高温"},
        "messageType": {"code": "alert"}, "severity": "Extreme", "color": {"code": "red"},
        "issuedTime": stamp, "effectiveTime": stamp, "expireTime": (now + timedelta(hours=2)).isoformat(),
    }
    raw = project_alerts({"metadata": {"zeroResult": False}, "alerts": [alert]})
    snapshot = current_snapshot(raw, now, now, now + timedelta(minutes=20))
    live_weather = {
        "location": "都昌县", "weather_point_hash": hashlib.sha256(point.encode()).hexdigest(),
        "temperature": 26.0, "aqi_standard": "cn-mee", "wind_speed_unit": "m/s",
        "temperature_range_source": "daily", "temperature_estimated": False,
        "temperature_range_date": start.isoformat(), "temperature_range_updated_at": stamp,
        "temperature_max": 28.0,
        "temperature_min": 20.0,
        "humidity": 65.0,
        "pressure": 1008.0,
        "wind_speed": 2.0,
        "weather_condition": "多云",
        "data_source": "QWeather",
        "observed_at": utcnow().isoformat(),
        "air_observed_at": utcnow().isoformat(),
        "air_quality_available": True,
        "aqi": 40,
        "pm25": 15,
        "quality_version": 1,
        "is_mock": False,
    }
    qweather_days = [
        {
            "date": (start + timedelta(days=idx)).isoformat(), "update_time": stamp,
            **batch, "temperature_max": 28.0, "temperature_unit": "°C",
            "temperature_min": 20.0,
            "temperature_mean": 24.0,
            "humidity": 65.0,
            "condition": "多云",
            "wind_speed": 2.0,
            "data_source": "QWeather",
            "is_mock": False,
        }
        for idx in range(7)
    ]

    # 直接运行真实天气分，防止测试替身宣称已经完成门诊校准。
    monkeypatch.setattr("services.api_service.get_weather_with_cache", lambda _c: (live_weather, False))
    monkeypatch.setattr(
        "services.api_service.get_qweather_forecast_with_cache",
        lambda _c, days=7: (qweather_days[:days], False, meta),
    )
    monkeypatch.setattr(
        "services.warning_service.get_warning_snapshot", lambda _c: snapshot,
    )

    with authenticated_client.session_transaction() as session:
        session["_csrf_token"] = "comprehensive-cap-csrf"

    response = authenticated_client.post(
        "/api/alert/comprehensive",
        json={"city": "都昌"},
        headers={"X-CSRF-Token": "comprehensive-cap-csrf"},
    )
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["alert"]["level"] == "red"
    assert payload["alert"]["text"] == "站内行动等级 · 红色"
    assert payload["alert"]["is_official"] is False
    assert payload["partial"] is False
    assert payload["forecast_summary"]["weather_available"]
    assert payload["estimate_status"] == "weather_reference_only"
    assert payload["alert"]["rr"] is None and payload["alert"]["cap_gate"]["score_tier"] is None
    assert payload["alert"]["official_warnings"][0]["id"] == "hot"
    assert payload["alert"]["cap_gate"]["cap_upgraded"] is True
    assert payload["alert"]["cap_gate"]["final_tier"] == 4


def test_ai_ask_emergency_triage_provides_120_and_township_clinic_guidance(
    app,
    authenticated_client,
    monkeypatch,
):
    from core.db_models import Notification
    import services.ai_question_service as ai_mod

    app.config["SILICONFLOW_API_KEY"] = "test-ai-key"
    app.config["AI_ALLOWED_MODELS"] = ["deepseek-ai/DeepSeek-V3.2"]
    app.config["FEATURE_EMERGENCY_TRIAGE"] = True
    app.config["FEATURE_NOTIFICATIONS"] = True

    class FakeAI:
        def __init__(self, *args, **kwargs):
            pass

        def ask(self, _question, _model):
            return "请立即关注安全。"

    monkeypatch.setattr(ai_mod, "AIQuestionService", FakeAI)
    with authenticated_client.session_transaction() as session:
        session["_csrf_token"] = "ai-triage-120-csrf"

    response = authenticated_client.post(
        "/api/ai/ask",
        json={"question": "我突然胸痛和呼吸困难，该怎么办", "model": "deepseek-ai/DeepSeek-V3.2"},
        headers={"X-CSRF-Token": "ai-triage-120-csrf"},
    )
    assert response.status_code == 200
    payload = response.get_json()
    triage = payload["triage"]
    assert triage["is_emergency"] is True
    combined_actions = " ".join(triage["actions"])
    assert "120" in combined_actions
    assert "卫生院" in combined_actions
    assert triage["emergency_contacts"]["emergency_number"] == "120"
    assert "卫生院" in triage["emergency_contacts"]["local_clinic_guidance"]

    note = Notification.query.filter_by(category="triage").first()
    assert note is not None
    assert "120" in note.message
    assert "卫生院" in note.message


@pytest.mark.parametrize("route", ["/api/v1/ai/ask", "/api/ai/ask"])
@pytest.mark.parametrize("enabled", [False, True])
def test_urgent_message_never_waits_for_vendor_or_notification(
    route, enabled, app, authenticated_client, monkeypatch,
):
    def blocked(*args, **kwargs):
        pytest.fail("本地紧急提示不依赖外部服务")

    def failed_note(*args, **kwargs):
        assert set(kwargs["meta"]) == {"emergency_number"}
        raise RuntimeError("notification unavailable")

    app.config.update(SILICONFLOW_API_KEY="", AI_ALLOWED_MODELS=[], FEATURE_EMERGENCY_TRIAGE=enabled)
    monkeypatch.setattr("services.ai_question_service.AIQuestionService.ask", blocked)
    monkeypatch.setattr("services.api_service.create_notification", failed_note)
    response = authenticated_client.post(
        route, json={"question": "家人突然胸痛，呼吸困难，怎么办？"},
        headers={"X-CSRF-Token": "test-csrf-token"},
    )
    data = response.get_json()
    assert response.status_code == 200 and data['local_guidance'] is True
    assert response.cache_control.private and response.cache_control.no_store
    assert "120" in data['answer'] and "家人突然胸痛" not in response.get_data(as_text=True)
    assert ("triage" in data) is enabled


@pytest.mark.parametrize("question", ["老人怎样预防中暑？", "热射病是什么", "高温天如何预防脱水"])
def test_topic_alone_is_not_a_reported_emergency(question):
    from services.emergency_triage import triage_symptoms
    assert not triage_symptoms(question)["is_emergency"]
    assert triage_symptoms(question + "家人现在意识模糊")["is_emergency"]


@pytest.mark.parametrize("age,disease,reason", [
    (59, 'general', 'age_out_of_scope'), (73, None, 'outcome_not_aligned'),
    (72, 'respiratory', 'disease_specific_curve_unavailable'),
    (None, 'digestive', 'disease_specific_curve_unavailable'),
])
def test_public_dlnm_refuses_individual_use_of_legacy_curve(authenticated_client, monkeypatch, age, disease, reason):
    class Legacy:
        def calculate_rr(self, *args, **kwargs):
            return 1.25, {'is_cases_60plus_aligned': False, 'outcome_scope': 'elderly_cases_legacy'}
        def identify_extreme_weather_events(self, temp):
            return []
        def get_risk_thresholds(self):
            return {}
    monkeypatch.setattr('services.dlnm_risk_service.get_dlnm_service', Legacy)
    for path in ('/api/v1/dlnm/risk', '/api/dlnm/risk'):
        response = authenticated_client.post(
            path, json={'temperature': 0, 'age': age, 'disease_type': disease},
            headers={'X-CSRF-Token': 'test-csrf-token'},
        )
        data = response.get_json()
        assert data['success'] is True and data['individual_adjustment'] is False
        assert not data['available'] and data['rr'] is None and data['breakdown']['reason'] == reason
