"""原站稳定薄加载器：只委托显式源码目录内的注册器，不复制业务接线。"""
from datetime import datetime, timedelta, timezone
from importlib import import_module
from importlib.machinery import PathFinder
from pathlib import Path
from zoneinfo import ZoneInfo
import sys


def _source_paths(paths, source):
    """导入前后核对来源，拒绝同名外部包、符号链接和不可追溯的模块。"""
    if not paths:
        raise ValueError("源码模块来源无法确认，请在独立进程加载指定目录")
    for value in paths:
        path = Path(value)
        if not path.is_absolute() or path != path.resolve() or not path.is_relative_to(source):
            raise ValueError("源码模块命名冲突或包含符号链接，请使用指定源码目录")


def _loaded_sources(source):
    for name, module in tuple(sys.modules.items()):
        if name.split(".")[0] not in {"integration", "yilao_agri"}:
            continue
        filename = getattr(module, "__file__", None)
        paths = ([filename] if filename else []) + list(getattr(module, "__path__", []))
        _source_paths(paths, source)


def register_agriculture_workbench(app, *, embed_template=None):
    """关闭时不导入交付代码；开启后由唯一注册器处理身份、存储与天气回调。"""
    app.config.setdefault("YILAO_AGRICULTURE_WORKBENCH_ENABLED", False)
    if app.config["YILAO_AGRICULTURE_WORKBENCH_ENABLED"] is not True:
        return None
    value = app.config.get("YILAO_AGRICULTURE_SOURCE_ROOT")
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        raise ValueError("YILAO_AGRICULTURE_SOURCE_ROOT需要显式绝对目录")
    source = Path(value)
    if source != source.resolve() or not source.is_dir():
        raise ValueError("源码目录须已存在，不能包含符号链接或路径跳转")
    package = source / "integration"
    entry = package / "weather_site_registration.py"
    if (not package.is_dir() or package != package.resolve()
            or not entry.is_file() or entry != entry.resolve()):
        raise ValueError("指定目录缺少可直接加载的真实注册器，或注册器包含符号链接")
    _loaded_sources(source)
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))
    if "integration" not in sys.modules:
        # 本交付使用命名空间包；别处的同名普通包可能抢先匹配，必须在执行前拒绝。
        specification = PathFinder.find_spec("integration", sys.path)
        if specification is None:
            raise ValueError("指定源码中的integration包无法定位")
        origins = list(specification.submodule_search_locations or [])
        if specification.origin is not None:
            origins.append(specification.origin)
        _source_paths(origins, source)
    module = import_module("integration.weather_site_registration")
    _loaded_sources(source)
    filename = getattr(module, "__file__", None)
    if not isinstance(filename, str) or Path(filename) != entry:
        raise ValueError("实际加载的注册器与指定源码文件不一致")
    register = getattr(module, "register_agriculture_workbench", None)
    if not callable(register):
        raise ValueError("指定源码未提供有效的农业工作台注册器")
    return register(app, embed_template=embed_template)


def _agri_time(value):
    """排程必须有带时区的起止时刻，不从操作系统的时区推断。"""
    if not isinstance(value, str):
        raise ValueError("缺少排程时刻")
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.utcoffset() is None:
        raise ValueError("排程时刻缺少时区")
    return moment.astimezone(timezone.utc)


def _planned_owner_work_minutes(view, now):
    """只统计本人在都昌当天的计划净工作时间。左闭右开，跨日按本地零点截断。"""
    if (view.get("mode") != "real" or view.get("status") != "draft"
            or view.get("displayable") is not True or view.get("timezone") != "Asia/Shanghai"
            or view.get("audience") != "authorized_owner_view"
            or view.get("alert_state") not in {"queried_clear", "active_alerts"}
            or not all(view.get("validation", {}).get(key) is True
                       for key in ("state_match", "engine", "independent"))):
        raise ValueError("计划尚未复核")
    expiry = _agri_time(view["valid_until"])
    if now.utcoffset() is None or not _agri_time(view["plan_created_at"]) <= now < expiry:
        raise ValueError("计划已过期或尚未生效")
    midnight = now.astimezone(ZoneInfo("Asia/Shanghai")).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    tomorrow = midnight + timedelta(days=1)
    total = timedelta()
    sessions = view.get("sessions")
    if not isinstance(sessions, list):
        raise ValueError("缺少排程")
    owner_ranges = []
    for session in sessions:
        participant = session["participant_number"]
        if type(participant) is not int or participant <= 0:
            raise ValueError("缺少有效的参与者序号")
        # 适配器明确按本人、帮手依次从 1 编号。
        if participant != 1:
            continue
        start, stop = _agri_time(session["start"]), _agri_time(session["end"])
        if not now < start < stop <= expiry:
            raise ValueError("开始时间已过或排程越界")
        owner_ranges.append((start, stop))
        cursor = start
        for phase in session["phases"]:
            left, right = _agri_time(phase["start"]), _agri_time(phase["end"])
            if left != cursor or not left < right <= stop:
                raise ValueError("阶段缺口、重叠或越界")
            cursor = right
            if phase["kind"] == "work":
                total += max(timedelta(), min(right, tomorrow) - max(left, midnight))
            elif phase["kind"] not in {"setup", "outbound", "rest", "wait", "cleanup", "return", "buffer"}:
                raise ValueError("未知阶段")
        if cursor != stop:
            raise ValueError("阶段未覆盖整段排程")

    owner_ranges.sort()
    if any(first[1] > second[0] for first, second in zip(owner_ranges, owner_ranges[1:])):
        raise ValueError("本人排程重叠")
    # 按整段时间差累加，最后才换算分钟，避免分段取整改变档位。
    return total / timedelta(minutes=1)


def extract_closed_agricultural_exposure_summary(
    app=None,
    user_id=None,
    *,
    user=None,
    mode="real",
):
    """本人会话只读桥接。不读取演示计划，不把账户外的人或已登记工作量加进来。"""
    def unavailable(source):
        return {
            "enabled": source != "disabled",
            "exposure_mode": "standard_baseline",
            "agri_intensity_code": None,
            "source": source,
        }

    from flask import current_app, has_app_context, has_request_context
    if app is None and has_app_context():
        app = current_app._get_current_object()
    if app is None or app.config.get("YILAO_AGRICULTURE_WORKBENCH_ENABLED") is not True:
        return unavailable("disabled")
    if mode != "real":
        return unavailable("invalid_mode")
    if not has_request_context() or current_app._get_current_object() is not app:
        return unavailable("real_account_required")

    try:
        from flask_login import current_user

        # 只从已验证会话取本人。传进来的标识只能核对，不能据此查询另一账户。
        owner = current_user._get_current_object()
        owner_id = getattr(owner, "id", None)
        if (type(owner_id) is not int or owner_id <= 0 or (user_id is None and user is None)
                or (user_id is not None and (type(user_id) is not int or user_id != owner_id))
                or (user is not None and user is not owner and user is not current_user)):
            return unavailable("user_unavailable")
        repository = app.extensions.get("yilao_agriculture_account_repository")
        if repository is None:
            return unavailable("repository_unavailable")

        # 仅复用已由原站注册器核对来源并加载的模块，不从请求中指定源码路径。
        registration = sys.modules.get("integration.weather_site_registration")
        adapter = sys.modules.get("integration.weather_web_adapter")
        bridge = sys.modules.get("integration.proposed_weather_web.agriculture_bridge")
        if not all((registration, adapter, bridge)):
            return unavailable("principal_bridge_unavailable")
        principal = registration.principal_for_site_user(owner)
        if (principal is None or principal.authenticated is not True or principal.guest is not False):
            return unavailable("real_account_required")
        owned_repo = repository.for_principal(principal, mode="real")
        snapshot = owned_repo.read_current_snapshot_for_owner(principal.subject)
        if snapshot is None:
            return unavailable("no_active_plan")
        if snapshot.owner_subject != principal.subject:
            return unavailable("owner_mismatch")

        state, plan = snapshot.state, snapshot.plan
        if (state.get("mode") != "real" or plan.get("mode") != "real"
                or plan.get("displayable") is not True or plan.get("stale") is not False
                or plan.get("status") != "complete"):
            return unavailable("plan_not_current")
        if (state["profile"].get("role") != "elder_self"
                or state["profile"].get("entered_by") != "self"
                or state["settings"].get("entered_by") != "self"
                or state["settings"].get("timezone") != "Asia/Shanghai"):
            return unavailable("owner_unconfirmed")

        # 读时重新核对状态版本、请求摘要、官方预警、天气有效期及两套排程复算。
        view = bridge.project_display(adapter.adapt_agriculture_plan(state, plan))
        if view.get("displayable") is not True:
            return unavailable("plan_not_current")
        minutes = _planned_owner_work_minutes(view, datetime.now(timezone.utc))
        if minutes <= 0:
            return unavailable("no_owner_work_today")

        # 保留旧版闭码以兼容调用方。分钟仅描述计划时长，不代表实做、强度或生理分。
        code = "light" if minutes <= 90 else "moderate" if minutes <= 210 else "heavy"
        return {
            "enabled": True,
            "exposure_mode": "planned_work_duration",
            "agri_intensity_code": code,
            "planned_work_minutes": minutes,
            "source": "owned_plan_summary",
        }
    except Exception:
        # 不记录或透传可能含账户、地块及个人资料的异常内容。
        return unavailable("unavailable")
