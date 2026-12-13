"""只用合成排程，验证本人、当日、净工作分钟和读时有效性。"""
from datetime import datetime, timedelta, timezone
import sys
from types import SimpleNamespace

from flask import Flask
from flask_login import LoginManager, UserMixin, login_user
import pytest

from services import agriculture_workbench as farm
from pathlib import Path


LOCAL = timezone(timedelta(hours=8))
NOW = datetime(2099, 8, 20, 5, tzinfo=LOCAL)


def _session(durations, *, start=NOW + timedelta(hours=1), participant=1):
    cursor = start
    phases = []
    for kind, minutes in durations:
        end = cursor + timedelta(minutes=minutes)
        phases.append({"kind": kind, "start": cursor.isoformat(), "end": end.isoformat()})
        cursor = end
    return {
        "participant_number": participant, "start": start.isoformat(), "end": cursor.isoformat(),
        "phases": phases, "unit": "kg", "quantity": 1, "task_number": 1,
    }


def _view(*sessions):
    return {
        "schema_version": "yilao-weather-web-display-1", "status": "draft",
        "mode": "real", "displayable": True, "timezone": "Asia/Shanghai",
        "valid_until": (NOW + timedelta(days=4)).isoformat(),
        "plan_created_at": (NOW - timedelta(minutes=5)).isoformat(),
        "exported_at": NOW.isoformat(), "audience": "authorized_owner_view",
        "alert_state": "queried_clear", "sessions": list(sessions), "tasks": [],
        "validation": {"state_match": True, "engine": True, "independent": True},
    }


def test_split_phases_overlaps_with_helpers_and_cross_midnight():
    # 同一时段拆成任意两个整分钟段，或 4 × 15 分钟、360 × 10 秒。
    for split in [[60], [15] * 4, [1 / 6] * 360, *([n, 60 - n] for n in range(1, 60))]:
        plan = _view(_session([("work", m) for m in split]))
        assert farm._planned_owner_work_minutes(plan, NOW) == 60

    tomorrow = NOW + timedelta(days=1, hours=1)
    across_midnight = _session(
        [("work", 75)],
        start=NOW.replace(hour=23, minute=30).astimezone(timezone.utc),
    )
    earlier = _session([
        ("setup", 10), ("outbound", 15), ("work", 45), ("wait", 30), ("rest", 30),
        ("work", 15), ("buffer", 10), ("return", 15), ("cleanup", 10),
    ])
    plan = _view(
        across_midnight, earlier, _session([("work", 300)], participant=2),
        _session([("work", 240)], start=tomorrow),
    )
    assert farm._planned_owner_work_minutes(plan, NOW.astimezone(timezone.utc)) == 90


@pytest.mark.parametrize("kind", [
    "duplicate", "overlap", "gap", "truncated", "unknown_kind", "missing_tz",
    "reverse", "extra_phase", "invalid_participant", "expired", "not_yet_created",
    "past", "unknown_alert", "demo", "wrong_timezone", "failed_verification",
])
def test_unverified_or_conflicting_intervals_are_not_summed(kind):
    row = _session([("work", 30), ("work", 30)])
    view = _view(row)
    phases = row["phases"]
    if kind == "duplicate":
        view["sessions"].append(row.copy())
    elif kind == "overlap":
        view["sessions"].append(_session([("work", 30)], start=NOW + timedelta(minutes=105)))
    elif kind == "gap":
        phases[1]["start"] = (NOW + timedelta(minutes=95)).isoformat()
    elif kind == "truncated":
        phases.pop()
    elif kind == "unknown_kind":
        phases[0]["kind"] = "unknown"
    elif kind == "missing_tz":
        phases[0]["start"] = "2099-08-20T06:00"
    elif kind == "reverse":
        phases.reverse()
    elif kind == "extra_phase":
        phases.append(phases[-1].copy())
    elif kind == "invalid_participant":
        row["participant_number"] = True
    elif kind == "expired":
        view["valid_until"] = NOW.isoformat()
    elif kind == "not_yet_created":
        view["plan_created_at"] = (NOW + timedelta(minutes=1)).isoformat()
    elif kind == "past":
        view["sessions"][0] = _session([("work", 30)], start=NOW)
    elif kind == "unknown_alert":
        view["alert_state"] = "unknown"
    elif kind == "demo":
        view["mode"] = "demonstration"
    elif kind == "wrong_timezone":
        view["timezone"] = "UTC"
    else:
        view["validation"]["engine"] = False
    with pytest.raises(ValueError):
        farm._planned_owner_work_minutes(view, NOW)


# 主站单独安装时测试既定的投影接口，开发目录另有配套模块时再把全部用例跑过一次。
_BRIDGE = Path(__file__).resolve().parents[1] / "vendor/yilao_agriculture/integration/proposed_weather_web/agriculture_bridge.py"


@pytest.fixture(params=["host", "adapter"] if _BRIDGE.is_file() else ["host"])
def session_bridge(monkeypatch, request):
    """用隔离的内存会话和白名单投影，不创建账户表，不访问外部服务。"""
    app = Flask(__name__)
    app.config.update(SECRET_KEY="synthetic-only", YILAO_AGRICULTURE_WORKBENCH_ENABLED=True)
    manager = LoginManager(app)

    class Owner(UserMixin):
        id = 17

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    owner = Owner()
    manager.user_loader(lambda _value: owner)
    result = SimpleNamespace(
        calls=[], principal=SimpleNamespace(authenticated=True, guest=False, subject="fixture-owner"),
        snapshot=SimpleNamespace(
            owner_subject="fixture-owner",
            state={
                "profile": {"role": "elder_self", "entered_by": "self"},
                "settings": {"timezone": "Asia/Shanghai", "entered_by": "self"},
                "mode": "real",
            },
            plan={"displayable": True, "stale": False, "status": "complete", "mode": "real"},
        ),
        view=_view(_session([("work", 60)])),
    )

    def for_principal(principal, *, mode):
        assert mode == "real" and principal is result.principal
        result.calls.append("read")
        return SimpleNamespace(read_current_snapshot_for_owner=lambda _: result.snapshot)

    def adapt(state, plan):
        assert state is result.snapshot.state and plan is result.snapshot.plan
        result.calls.append("verify")
        return result.view

    app.extensions["yilao_agriculture_account_repository"] = SimpleNamespace(for_principal=for_principal)
    monkeypatch.setattr(farm, "datetime", Clock)
    monkeypatch.setitem(sys.modules, "integration.weather_site_registration",
                        SimpleNamespace(principal_for_site_user=lambda actor: result.principal if actor is owner else None))
    monkeypatch.setitem(sys.modules, "integration.weather_web_adapter", SimpleNamespace(adapt_agriculture_plan=adapt))
    if request.param == "adapter":
        from vendor.yilao_agriculture.integration.proposed_weather_web.agriculture_bridge import project_display
    else:
        # 已有夹具是投影后的合成记录。只测主站对这份记录的接纳、时间检查和计数。
        def project_display(view):
            assert view is result.view and view["schema_version"] == "yilao-weather-web-display-1"
            return view
    monkeypatch.setitem(sys.modules, "integration.proposed_weather_web.agriculture_bridge",
                        SimpleNamespace(project_display=project_display))
    with app.test_request_context("/"):
        login_user(owner)
        yield result


@pytest.mark.parametrize("minutes,band", [
    (60, "light"), (90, "light"), (90.5, "moderate"), (120, "moderate"),
    (210, "moderate"), (211, "heavy"),
])
def test_verified_summary_is_limited_to_duration(session_bridge, minutes, band):
    session_bridge.view = _view(_session([("work", minutes)]))
    result = farm.extract_closed_agricultural_exposure_summary(user_id=17)
    assert result == {
        "enabled": True, "exposure_mode": "planned_work_duration",
        "agri_intensity_code": band, "planned_work_minutes": minutes,
        "source": "owned_plan_summary",
    }
    assert session_bridge.calls == ["read", "verify"]


@pytest.mark.parametrize("params", [
    {}, {"user_id": 18}, {"user_id": True}, {"user_id": "17"},
    {"user_id": 17, "mode": "demonstration"}, {"user_id": 17, "user": SimpleNamespace(id=17)},
])
def test_unknown_actor_or_mode_never_opens_repository(session_bridge, params):
    result = farm.extract_closed_agricultural_exposure_summary(**params)
    assert result["agri_intensity_code"] is None
    assert "planned_work_minutes" not in result
    assert not session_bridge.calls


@pytest.mark.parametrize("failure", ["stale", "owner", "family", "helper", "tomorrow", "unknown",
                                     "absent", "expired", "empty", "partial", "guest", "test_mode"])
def test_no_confirmed_owner_work_does_not_mean_rest(session_bridge, failure):
    snapshot = session_bridge.snapshot
    if failure == "stale":
        snapshot.plan["stale"] = True
    elif failure == "owner":
        snapshot.owner_subject = "other-fixture"
    elif failure == "family":
        snapshot.state["profile"]["entered_by"] = "family"
    elif failure == "helper":
        session_bridge.view["sessions"][0]["participant_number"] = 2
    elif failure == "tomorrow":
        session_bridge.view = _view(_session([("work", 120)], start=NOW + timedelta(days=1)))
    elif failure == "unknown":
        session_bridge.view["alert_state"] = "unknown"
    elif failure == "absent":
        session_bridge.snapshot = None
    elif failure == "expired":
        session_bridge.view["valid_until"] = NOW.isoformat()
    elif failure == "empty":
        session_bridge.view["sessions"] = []
    elif failure == "partial":
        snapshot.plan["status"] = "partial"
    elif failure == "guest":
        session_bridge.principal.guest = True
    elif failure == "test_mode":
        snapshot.state["mode"] = "demonstration"
    result = farm.extract_closed_agricultural_exposure_summary(user_id=17)
    assert result["agri_intensity_code"] is None
    assert result["exposure_mode"] == "standard_baseline"
    assert "planned_work_minutes" not in result
