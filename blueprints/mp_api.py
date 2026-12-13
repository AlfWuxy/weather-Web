# -*- coding: utf-8 -*-
"""MiniProgram API (no CSRF; Bearer API token auth).

Endpoints:
- GET  /mp/api/v1/me
- GET  /mp/api/v1/elders
- POST /mp/api/v1/elders
- PATCH /mp/api/v1/elders/<pair_id>
- GET  /mp/api/v1/alerts?pair_id=...
- GET  /mp/api/v1/pending
- POST /mp/api/v1/pairs/<pair_id>/events
- POST /mp/api/v1/events
"""

from __future__ import annotations

import json
import re
from datetime import timedelta, timezone
from functools import wraps

from flask import Blueprint, current_app, g, jsonify, request

from core.audit import _get_client_ip
from core.constants import DEFAULT_CITY_LABEL, WEATHER_CACHE_TTL_MINUTES
from core.db_models import FamilyMember, FamilyMemberProfile, Pair, User, WeatherCache
from core.extensions import db, limiter
from core.heat_inputs import parse_stamp
from core.security import hash_identifier
from core.time_utils import ensure_utc_aware, utcnow
from core.usage import log_usage_event, verify_api_token
from core.weather import get_weather_with_cache
from services.action_events import InvalidTransition, record_event, today_state
from services.alert_temperature import validated_point, verified_daily
from services.family_revision import DailyReview, cached_week
from services.warning_service import get_warning_snapshot, reference_pair, unavailable_snapshot
from services.weather_alerts import parse_alert_time, recheck_snapshot
from services.user._common import _create_pair_record
from utils.parsers import safe_json_loads
from utils.validators import sanitize_input

bp = Blueprint("mp_api", __name__, url_prefix="/mp/api/v1")
MP_EVENT_META_MAX_CHARS = 2048
MP_CHRONIC_DISEASES_MAX_ITEMS = 20
MP_CLIENT_EVENT_TYPES = frozenset(
    {
        "template_view",
        "template_copy",
        "feedback_submitted",
    }
)
MP_CAREGIVER_STAGES = frozenset(
    {
        "delivered",
        "help_acknowledged",
        "caregiver_verified",
        "closed",
    }
)
MP_PENDING_TODAY_KEYS = (
    "delivered",
    "seen",
    "understood",
    "self_reported",
    "help_requested",
    "help_acknowledged",
    "caregiver_verified",
    "closed",
)
_GENDER_ALIASES = {
    "男": "男性",
    "男性": "男性",
    "女": "女性",
    "女性": "女性",
    "其他": "其他",
    "未知": "未知",
}
_MISSING = object()


_BEIJING = timezone(timedelta(hours=8))
_REFERENCE = "都昌县参考点"


def _reference_point():
    """只取服务器为都昌配置的公共点，不读取家庭档案地点或设备定位。"""
    point = current_app.config.get("QWEATHER_CANONICAL_LOCATION") or current_app.config.get("DEFAULT_LOCATION")
    return validated_point(point)


def _daily_weather(point, *, cache_only=False):
    """预警详情只读已有的日预报，避免为补充温度等待实况、空气等多个接口。"""
    if not point:
        return {}
    try:
        if not cache_only:
            return get_weather_with_cache(point)[0]
        row = WeatherCache.query.filter_by(location=DEFAULT_CITY_LABEL).order_by(
            WeatherCache.fetched_at.desc(), WeatherCache.id.desc(),
        ).first()
        ttl = current_app.config.get("WEATHER_CACHE_TTL_MINUTES", WEATHER_CACHE_TTL_MINUTES)
        if (row and row.is_mock is False and row.fetched_at
                and timedelta(0) <= utcnow() - ensure_utc_aware(row.fetched_at) < timedelta(minutes=ttl)):
            data = safe_json_loads(row.payload)
            if isinstance(data, dict):
                # 缓存本身的到期时刻也必须传给客户端。报文自带的更短期限仍然有效。
                end = ensure_utc_aware(row.fetched_at) + timedelta(minutes=ttl)
                if 'expires_at' not in data or (parse_stamp(data['expires_at']) and parse_stamp(data['expires_at']) > end):
                    data['expires_at'] = end.isoformat()
                return data
    except Exception:
        db.session.rollback()
        # 不记录地址、供应商响应或异常文本。不让补充信息失败覆盖预警。
        current_app.logger.warning("小程序暂时不能核对参考点的日预报")
    return {}


def _read_daily(point, *, cache_only=False):
    """先取县点现有资料，查询官方预警后再次验期。未知地点不读任何天气。"""
    if not point:
        return None
    raw = _daily_weather(point, cache_only=cache_only)
    now = utcnow()
    return DailyReview(raw, cached_week(point, now), point, now)


def _daily_summary(data, point, now):
    """温度只作站内参考。旧缓存没有参考点、预报日或更新时间时不补值。"""
    if isinstance(data, DailyReview) and data.point == point:
        decision = data.at(now)
        evidence = decision.daily
        deadline = data.expiry(decision)
        data = data.raw
    else:
        data = data if isinstance(data, dict) else {}
        evidence = verified_daily(data, point, now)
        deadline = parse_stamp(data.get('expires_at'))
    if evidence is None:
        return dict(weather_available=False, is_mock=data.get("is_mock") is True,
                    temperature_min=None, temperature_max=None, trigger=None, triggers=[],
                    forecast_date=None, updated_at=None, expires_at=None)
    low, high, stamp = evidence
    local = now.astimezone(_BEIJING)
    today = local.date().isoformat()
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    expires = min(midnight.astimezone(timezone.utc), stamp + timedelta(hours=12))
    if deadline:
        expires = min(expires, deadline)
    # 站内当日参考线固定为 35°C 和 5°C，独立于连续高温日配置。单值只表达一项。
    triggers = [code for code, reached in (("heat", high >= 35), ("cold", low <= 5)) if reached]
    return dict(weather_available=True, is_mock=False, temperature_min=low, temperature_max=high,
                trigger=triggers[0] if len(triggers) == 1 else None, triggers=triggers,
                forecast_date=today, updated_at=stamp.isoformat(), expires_at=expires.isoformat())


def _private_json(data, now, **extra):
    response = jsonify(success=True, data=data, served_at=now.isoformat(), **extra)
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _bearer_token() -> str:
    auth = request.headers.get("Authorization") or ""
    auth = auth.strip()
    if not auth:
        return ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _mp_rate_limit_key() -> str:
    """外层限流使用稳定客户端 IP，避免轮换无效 Bearer 换桶。"""
    client_ip = _get_client_ip() or request.remote_addr or "unknown"
    return f"mp-ip:{hash_identifier(client_ip)}"


def require_api_token(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        token = _bearer_token()
        record = verify_api_token(token)
        if not record:
            return jsonify({"success": False, "error": "unauthorized"}), 401
        try:
            record.last_used_at = utcnow()
            db.session.commit()
        except Exception:
            db.session.rollback()
        g.api_token = record
        g.api_user_id = record.user_id
        return fn(*args, **kwargs)

    return wrapper


def _owned_pairs():
    """分页前核对绑定和成员的归属。允许未建档的绑定，排除错连或丢失的档案。"""
    return Pair.query.outerjoin(FamilyMember, FamilyMember.id == Pair.member_id).filter(
        Pair.caregiver_id == g.api_user_id, Pair.status == "active",
        Pair.member_id.is_(None) | (FamilyMember.user_id == g.api_user_id),
    )


def _pair_for_user(pair_id: int):
    return _owned_pairs().filter(Pair.id == pair_id).populate_existing().first()


def _weather_binding(pair):
    # 仅在本次请求中比对，不把家庭备注作为天气请求参数或缓存键。
    return pair.member_id, pair.community_code, pair.location_query


def _query_pair_id():
    values = request.args.getlist("pair_id")
    if len(values) != 1 or not re.fullmatch(r"[1-9][0-9]{0,18}", values[0]):
        return None
    value = int(values[0])
    return value if value <= 9223372036854775807 else None


def _parse_strict_bool(value) -> bool:
    """严格解析布尔值，同时兼容小程序可能提交的字符串形式。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized == "true":
            return True
        if normalized == "false":
            return False
    raise ValueError("push_enabled must be a boolean")


def _parse_optional_age(value):
    """严格解析可选年龄，拒绝布尔值、小数和越界值。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise ValueError("invalid_age")
    if isinstance(value, int):
        age = value
    elif isinstance(value, str) and re.fullmatch(r"\d{1,3}", value.strip()):
        age = int(value.strip())
    else:
        raise ValueError("invalid_age")
    if age < 1 or age > 150:
        raise ValueError("invalid_age")
    return age


def _parse_optional_gender(value):
    """严格解析可选性别，并归一化为数据库现有枚举。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str):
        raise ValueError("invalid_gender")
    normalized = _GENDER_ALIASES.get(value.strip())
    if not normalized:
        raise ValueError("invalid_gender")
    return normalized


def _parse_chronic_diseases(value):
    """严格解析慢病类别列表，避免错误类型被静默当成清空。"""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MP_CHRONIC_DISEASES_MAX_ITEMS:
        raise ValueError("invalid_chronic_diseases")

    result = []
    seen = set()
    for item in value:
        if not isinstance(item, str):
            raise ValueError("invalid_chronic_diseases")
        raw = item.strip()
        if not raw or len(raw) > 50:
            raise ValueError("invalid_chronic_diseases")
        cleaned = sanitize_input(raw, max_length=50)
        if not cleaned:
            raise ValueError("invalid_chronic_diseases")
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _parse_required_location(value):
    """严格解析必填地点，拒绝空字符串和非文本值。"""
    if not isinstance(value, str):
        raise ValueError("invalid_location_query")
    location = sanitize_input(value, max_length=200)
    location = location.strip() if isinstance(location, str) else ""
    if not location:
        raise ValueError("invalid_location_query")
    return location


def _parse_positive_id(value, error_code):
    """严格解析客户端提交的正整数关联 ID。"""
    if isinstance(value, bool):
        raise ValueError(error_code)
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and re.fullmatch(r"[1-9]\d*", value.strip()):
        parsed = int(value.strip())
    else:
        raise ValueError(error_code)
    if not 0 < parsed <= 9223372036854775807:
        raise ValueError(error_code)
    return parsed


def _elder_label(member):
    """家属自设称呼（relation），绝不返回档案姓名。"""
    if member is None:
        return ""
    relation = getattr(member, "relation", None)
    if not isinstance(relation, str):
        return ""
    return relation.strip()


def _pending_today(state):
    source = state or {}
    return {key: bool(source.get(key)) for key in MP_PENDING_TODAY_KEYS}


def _template_copy_meta_invalid(meta):
    # 只记复制类别，不收话术、姓名、地址。未核实角色和发出渠道时保留未知。
    allowed = {
        "script_version": {"v1", "v2"},
        "messenger_role": {"unknown", "child", "grandchild", "spouse", "neighbor", "village_cadre", "village_doctor", "self"},
        "channel": {"clipboard", "wechat_text", "wechat_voice", "phone_call", "in_person"},
        "scenario": {"heat", "cold", "heat_cold", "routine", "unavailable"},
    }
    return not isinstance(meta, dict) or set(meta) != set(allowed) or any(
        not isinstance(meta[key], str) or meta[key] not in choices for key, choices in allowed.items()
    )


@bp.route("/me", endpoint="me")
@limiter.limit(lambda: current_app.config.get("RATE_LIMIT_MP_READ", "120 per minute"), key_func=_mp_rate_limit_key)
@require_api_token
def me():
    user = db.session.get(User, g.api_user_id)
    if not user:
        return jsonify({"success": False, "error": "user_not_found"}), 404
    return jsonify(
        {
            "success": True,
            "data": {
                "id": user.id,
                "username": user.username,
                "wxpusher_uid": user.wxpusher_uid,
                "push_enabled": bool(user.push_enabled),
            },
        }
    )


@bp.route("/me", methods=["PATCH"], endpoint="me_patch")
@limiter.limit(lambda: current_app.config.get("RATE_LIMIT_MP_WRITE", "30 per minute"), key_func=_mp_rate_limit_key)
@require_api_token
def me_patch():
    """Update pilot push settings (WxPusher UID + enabled flag)."""
    user = db.session.get(User, g.api_user_id)
    if not user:
        return jsonify({"success": False, "error": "user_not_found"}), 404
    payload = request.get_json(silent=True)
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        return jsonify({"success": False, "error": "invalid_payload"}), 400

    updated_fields = []
    wx_uid = user.wxpusher_uid
    push_enabled = bool(user.push_enabled)

    if "wxpusher_uid" in payload:
        wx_uid = sanitize_input(payload.get("wxpusher_uid"), max_length=80)
        wx_uid = (wx_uid.strip() if isinstance(wx_uid, str) else None) or None
        updated_fields.append("wxpusher_uid")

    if "push_enabled" in payload:
        try:
            push_enabled = _parse_strict_bool(payload.get("push_enabled"))
        except ValueError:
            return jsonify({"success": False, "error": "invalid_push_enabled"}), 400
        updated_fields.append("push_enabled")

    # UID 被移除时必须关闭推送，避免保留无法投递的开启状态。
    if not wx_uid:
        push_enabled = False
        if "wxpusher_uid" in updated_fields and "push_enabled" not in updated_fields:
            updated_fields.append("push_enabled")

    if updated_fields:
        user.wxpusher_uid = wx_uid
        user.push_enabled = push_enabled
        db.session.commit()
        log_usage_event(
            "settings_updated",
            user_id=user.id,
            source="miniprogram",
            meta={"fields": updated_fields},
        )
    return jsonify({"success": True, "data": {"wxpusher_uid": user.wxpusher_uid, "push_enabled": bool(user.push_enabled)}})


@bp.route("/elders", endpoint="elders_list")
@limiter.limit(lambda: current_app.config.get("RATE_LIMIT_MP_READ", "120 per minute"), key_func=_mp_rate_limit_key)
@require_api_token
def elders_list():
    query = _owned_pairs().add_entity(FamilyMember).order_by(Pair.created_at.desc(), Pair.id.desc())
    page, has_more = 1, False
    if "pair_id" in request.args:
        pair_id = _query_pair_id()
        if not pair_id:
            return jsonify({"success": False, "error": "invalid_pair_id"}), 400
        pairs = query.filter(Pair.id == pair_id).all()
    elif "page" in request.args:
        page = max(1, min(request.args.get("page", 1, type=int), 10000))
        page_size = min(50, max(1, int(current_app.config.get("PAIR_LIST_PAGE_SIZE", 20))))
        pairs = query.offset((page - 1) * page_size).limit(page_size + 1).all()
        has_more = len(pairs) > page_size
        pairs = pairs[:page_size]
    else:
        # 旧编辑页依靠未分页列表取成员。新列表和话术页仅取各自所需信息。
        pairs = query.all()

    point = _reference_point()
    scopes = {pair.id: _weather_binding(pair) for pair, _member in pairs if reference_pair(pair)}
    if scopes:
        # 查询完成时可能已撤销授权或修改档案。只重读本页，不把后续页面挪到本页。
        keys = {pair.id: pair.member_id for pair, _ in pairs}
        data = _read_daily(point)
        current = query.filter(Pair.id.in_(keys)).populate_existing().all()
        pairs = [(pair, member) for pair, member in current if pair.member_id == keys[pair.id]]
    else:
        data = {}
    if point != _reference_point():
        data = {}
    now = utcnow()
    summary = _daily_summary(data, point, now)
    result = []
    brief = request.args.get("view") == "summary"
    for pair, member in pairs:
        unchanged = reference_pair(pair) and scopes.get(pair.id) == _weather_binding(pair)
        daily = summary if unchanged else _daily_summary({}, None, now)
        row = {"pair_id": pair.id, "today": daily, "member": None}
        if member:
            row["member"] = {"name": member.name, "relation": member.relation}
        if not brief:
            row.update(location_query=pair.location_query, community_code=pair.community_code)
            if member:
                row["member"].update(id=member.id, age=member.age, gender=member.gender,
                                     chronic_diseases=safe_json_loads(member.chronic_diseases, []))
        result.append(row)
    return _private_json(result, now, page=page, has_more=has_more)


@bp.route("/elders", methods=["POST"], endpoint="elders_create")
@limiter.limit(lambda: current_app.config.get("RATE_LIMIT_MP_WRITE", "30 per minute"), key_func=_mp_rate_limit_key)
@require_api_token
def elders_create():
    payload = request.get_json(silent=True)
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        return jsonify({"success": False, "error": "invalid_payload"}), 400

    name = sanitize_input(payload.get("name"), max_length=50) or ""
    relation = sanitize_input(payload.get("relation"), max_length=20) or ""
    if not name:
        return jsonify({"success": False, "error": "missing_fields"}), 400

    try:
        location_query = _parse_required_location(payload.get("location_query"))
        age = _parse_optional_age(payload.get("age"))
        gender = _parse_optional_gender(payload.get("gender"))
        chronic = _parse_chronic_diseases(payload.get("chronic_diseases"))
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400

    try:
        member = FamilyMember(
            user_id=g.api_user_id,
            name=name,
            relation=relation,
            age=age,
            gender=gender,
            chronic_diseases=(json.dumps(chronic, ensure_ascii=False) if chronic else None),
            created_at=utcnow(),
        )
        db.session.add(member)
        db.session.flush()  # 获取 member.id，但不提交

        profile = FamilyMemberProfile.query.filter_by(member_id=member.id).first()
        if not profile:
            profile = FamilyMemberProfile(member_id=member.id, alert_enabled=True)
            db.session.add(profile)

        pair = _create_pair_record(
            caregiver_id=g.api_user_id,
            location_query=location_query,
            member_id=member.id,
            flush=True
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify({"success": False, "error": "create_failed"}), 500

    log_usage_event(
        "elder_profile_created",
        user_id=g.api_user_id,
        member_id=member.id,
        source="miniprogram",
        meta={"via": "mp_api"},
    )
    log_usage_event(
        "pair_created",
        user_id=g.api_user_id,
        pair_id=pair.id,
        member_id=member.id,
        source="miniprogram",
        meta={"via": "mp_api"},
    )

    return jsonify({"success": True, "data": {"pair_id": pair.id, "member_id": member.id}})


@bp.route("/elders/<int:pair_id>", methods=["PATCH"], endpoint="elders_patch")
@limiter.limit(lambda: current_app.config.get("RATE_LIMIT_MP_WRITE", "30 per minute"), key_func=_mp_rate_limit_key)
@require_api_token
def elders_patch(pair_id: int):
    pair = _pair_for_user(pair_id)
    if not pair:
        return jsonify({"success": False, "error": "not_found"}), 404

    payload = request.get_json(silent=True)
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        return jsonify({"success": False, "error": "invalid_payload"}), 400

    location_query = _MISSING
    age = _MISSING
    gender = _MISSING
    chronic = _MISSING
    try:
        if "location_query" in payload:
            location_query = _parse_required_location(payload.get("location_query"))
        if "age" in payload:
            age = _parse_optional_age(payload.get("age"))
        if "gender" in payload:
            gender = _parse_optional_gender(payload.get("gender"))
        if "chronic_diseases" in payload:
            chronic = _parse_chronic_diseases(payload.get("chronic_diseases"))
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400

    member = None
    if age is not _MISSING or gender is not _MISSING or chronic is not _MISSING:
        member = FamilyMember.query.filter_by(id=pair.member_id, user_id=g.api_user_id).first()
        if not member:
            return jsonify({"success": False, "error": "member_not_found"}), 404

    # 所有字段校验完成后才写入 ORM，避免后续失败留下部分更新。
    if location_query is not _MISSING:
        pair.location_query = location_query
        pair.community_code = location_query[:100]

    if member:
        if age is not _MISSING:
            member.age = age
        if gender is not _MISSING:
            member.gender = gender
        if chronic is not _MISSING:
            member.chronic_diseases = json.dumps(chronic, ensure_ascii=False) if chronic else None

    db.session.commit()
    log_usage_event(
        "elder_profile_updated",
        user_id=g.api_user_id,
        pair_id=pair.id,
        member_id=pair.member_id,
        source="miniprogram",
        meta={"updated_fields": list(payload.keys())[:20]},
    )
    return jsonify({"success": True})


def _legacy_warning_cards(snapshot):
    """旧版仅能显示标题和正文，遇到空数组会直接写无预警。单独标出状态说明，绝不作为预警处理。"""
    def local(value):
        return parse_alert_time(value).astimezone(_BEIJING).strftime("%Y-%m-%d %H:%M:%S")

    status = snapshot["status"]
    credits = ["QWeather", *snapshot["attributions"]]
    if snapshot["checked_at"]:
        credits.append("北京时间 " + local(snapshot["checked_at"]) + " 查询")
    credits.append("信息可能延迟。请核对当地最新发布，更新小程序后重新查询。")
    cards = []
    for row in snapshot["warnings"] + snapshot["changes"]:
        phase = {"active": "正在生效", "upcoming": "尚未生效", "cancelled": "撤销通知"}[row["phase"]]
        lines = [row["sender"], "发布于 " + local(row["issued_time"])]
        if row["onset_time"]:
            lines.append("天气预计开始于 " + local(row["onset_time"]))
        lines.extend([row["text"], row["instruction"], *credits])
        cards.append({
            **row, "title": f"【{phase}】{row['title']}", "text": "\n".join(filter(None, lines)),
            "start_time": local(row["start_time"]), "end_time": local(row["end_time"]),
        })
    if cards:
        return cards
    title = {"empty": "本次查询未返回预警", "ended": "本次返回的预警已结束"}.get(status, "暂时无法核实预警")
    return [{"message_type": "status", "is_official": False, "title": title,
             "type": "查询状态", "text": "\n".join(credits)}]


@bp.route("/alerts", endpoint="alerts_list")
@limiter.limit(lambda: current_app.config.get("RATE_LIMIT_MP_ALERTS", "30 per minute"), key_func=_mp_rate_limit_key)
@require_api_token
def alerts_list():
    pair_id = _query_pair_id()
    if not pair_id:
        return jsonify({"success": False, "error": "invalid_pair_id"}), 400
    pair = _pair_for_user(pair_id)
    if not pair:
        return jsonify({"success": False, "error": "not_found"}), 404

    scope = _weather_binding(pair)
    in_scope = reference_pair(pair)
    point = _reference_point() if in_scope else None
    weather = _read_daily(point, cache_only=True)
    try:
        snapshot = get_warning_snapshot(point) if in_scope else unavailable_snapshot()
    except Exception:
        snapshot = unavailable_snapshot()
    current = _pair_for_user(pair_id)
    if not current or current.member_id != scope[0]:
        return jsonify({"success": False, "error": "not_found"}), 404
    if scope != _weather_binding(current) or not reference_pair(current) or point != _reference_point():
        in_scope, point, weather, snapshot = False, None, None, unavailable_snapshot()

    now = utcnow()
    try:
        if snapshot.get("status") != "unavailable":
            snapshot = recheck_snapshot(snapshot, now)
        else:
            snapshot = unavailable_snapshot()
    except Exception:
        # 预警失效后仍保留同一地点下独立核验过的天气。
        snapshot = unavailable_snapshot()
    if request.args.getlist("snapshot") != ["v1"]:
        # 旧版只在显示层使用状态卡，订阅、计分和新版接口均使用原快照。
        snapshot = dict(snapshot, warnings=_legacy_warning_cards(snapshot))
    return _private_json({
        **snapshot,
        "scope": "reference_point" if in_scope else "out_of_scope",
        "location": {"query": _REFERENCE if in_scope else None, "code": None, "provider": "QWeather"},
        "weather": _daily_summary(weather, point, now),
    }, now)


@bp.route("/events", methods=["POST"], endpoint="events")
@limiter.limit(lambda: current_app.config.get("RATE_LIMIT_MP_EVENTS", "60 per minute"), key_func=_mp_rate_limit_key)
@require_api_token
def events():
    payload = request.get_json(silent=True)
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        return jsonify({"success": False, "error": "invalid_payload"}), 400

    event_type = sanitize_input(payload.get("event_type"), max_length=50) or ""
    if event_type not in MP_CLIENT_EVENT_TYPES:
        return jsonify({"success": False, "error": "invalid_event_type"}), 400

    if "meta" in payload and payload.get("meta") is not None and not isinstance(payload.get("meta"), (dict, list)):
        return jsonify({"success": False, "error": "invalid_meta"}), 400
    meta = payload.get("meta")
    if meta is not None:
        try:
            meta_json = json.dumps(meta, ensure_ascii=False)
        except (TypeError, ValueError):
            return jsonify({"success": False, "error": "invalid_meta"}), 400
        if len(meta_json) > MP_EVENT_META_MAX_CHARS:
            return jsonify({"success": False, "error": "meta_too_large"}), 400

    if event_type == "template_copy" and "meta" in payload:
        if _template_copy_meta_invalid(meta):
            return jsonify({"success": False, "error": "invalid_meta"}), 400

    pair = None
    resolved_pair_id = None
    if "pair_id" in payload:
        try:
            pair_id = _parse_positive_id(payload.get("pair_id"), "invalid_pair_id")
        except ValueError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400
        pair = _pair_for_user(pair_id)
        if not pair:
            return jsonify({"success": False, "error": "not_found"}), 404
        resolved_pair_id = pair.id

    member = None
    resolved_member_id = None
    if "member_id" in payload:
        try:
            member_id = _parse_positive_id(payload.get("member_id"), "invalid_member_id")
        except ValueError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400
        member = FamilyMember.query.filter_by(id=member_id, user_id=g.api_user_id).first()
        if not member:
            return jsonify({"success": False, "error": "member_not_found"}), 404
        resolved_member_id = member.id

    if pair and member and pair.member_id != member.id:
        return jsonify({"success": False, "error": "pair_member_mismatch"}), 400

    event = log_usage_event(
        event_type,
        user_id=g.api_user_id,
        pair_id=resolved_pair_id,
        member_id=resolved_member_id,
        source="miniprogram",
        meta=meta,
    )
    if event is None:
        return jsonify({"success": False, "error": "event_write_failed"}), 503
    return jsonify({"success": True})


@bp.route("/pending", endpoint="pending")
@limiter.limit(lambda: current_app.config.get("RATE_LIMIT_MP_READ", "120 per minute"), key_func=_mp_rate_limit_key)
@require_api_token
def pending():
    from core.time_utils import today_local
    from services.action_events import pending_help, unverified_help_days
    from services.user._common import CARE_ROLES

    owner = db.session.get(User, g.api_user_id)
    if not owner or owner.role not in CARE_ROLES:
        return jsonify({"success": False, "error": "forbidden"}), 403
    day = today_local()
    pairs = _owned_pairs().add_entity(FamilyMember).order_by(Pair.created_at.desc(), Pair.id.desc()).all()
    # 只带关系称谓。早期关系字段允许自由填写，不能当作受控标签直接带到求助卡。
    labels = {
        "爸", "妈", "爸爸", "妈妈", "父亲", "母亲", "爷爷", "奶奶", "祖父", "祖母", "外公", "外婆",
        "外祖父", "外祖母", "姥姥", "姥爷", "岳父", "岳母", "公公", "婆婆", "丈夫", "妻子", "爱人",
        "配偶", "叔叔", "阿姨", "伯父", "伯母", "家人", "亲属", "长辈", "邻居", "朋友", "本人",
    }
    items = []
    for pair, member in pairs:
        label = _elder_label(member)
        items.append(
            {
                "pair_id": pair.id,
                "elder_label": label if label in labels else "",
                "today": _pending_today(today_state(pair, day)),
                "pending_help": pending_help(pair),
                "unverified_help_days": [d.isoformat() for d in unverified_help_days(pair)],
            }
        )

    if today_local() != day:
        return jsonify({"success": False, "error": "day_changed"}), 409
    # 保留旧版的 pairs 和 today。跨日待办独立列出，不覆盖当日状态。
    payload = {"business_day": day.isoformat(), "pairs": items}
    response = jsonify({"success": True, "data": payload, "pairs": items})
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.route("/pairs/<int:pair_id>/events", methods=["POST"], endpoint="pair_events")
@limiter.limit(lambda: current_app.config.get("RATE_LIMIT_MP_WRITE", "30 per minute"), key_func=_mp_rate_limit_key)
@require_api_token
def pair_events(pair_id: int):
    from services.user._common import CARE_ROLES
    from services.user.caregiver_service import care_event_json, care_event_scope, refresh_care_counts

    owner = db.session.get(User, g.api_user_id)
    if not owner or owner.role not in CARE_ROLES:
        return jsonify({"success": False, "error": "forbidden"}), 403
    payload = care_event_json()
    if not isinstance(payload, dict):
        return jsonify({"success": False, "error": "invalid_payload"}), 400

    pair = _pair_for_user(pair_id)
    if not pair:
        return jsonify({"success": False, "error": "not_found"}), 404

    stage = payload.get("stage")
    if not isinstance(stage, str) or stage not in MP_CAREGIVER_STAGES:
        return jsonify({"success": False, "error": "forbidden"}), 403

    try:
        scope = care_event_scope(payload, stage, mini=True)
    except ValueError:
        return jsonify({"success": False, "error": "invalid_payload"}), 400

    try:
        event = record_event(
            pair,
            stage,
            "caregiver",
            "miniprogram",
            script_version=payload.get("script_version"),
            **scope,
        )
    except InvalidTransition as exc:
        db.session.rollback()
        return exc.to_response()

    if stage == "delivered" and getattr(event, "was_created", True):
        log_usage_event(
            "caregiver_delivered",
            user_id=g.api_user_id,
            pair_id=pair.id,
            member_id=getattr(pair, "member_id", None),
            source="miniprogram",
            meta={
                "messenger_role": payload.get("messenger_role"),
                "channel": payload.get("channel"),
                "event": "delivered",
            },
        )

    day = event.local_date
    refreshed = refresh_care_counts(pair, day)
    state = _pending_today(today_state(pair, day))
    return jsonify(
        {
            "success": True,
            "data": {
                "event_id": event.id, "state": state, "business_day": day.isoformat(),
                "summary_updated": refreshed,
            },
        }
    )
