# -*- coding: utf-8 -*-
"""MiniProgram API (no CSRF; Bearer API token auth).

Endpoints:
- GET  /mp/api/v1/me
- GET  /mp/api/v1/elders
- POST /mp/api/v1/elders
- PATCH /mp/api/v1/elders/<pair_id>
- GET  /mp/api/v1/alerts?pair_id=...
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
from core.security import hash_identifier
from core.time_utils import ensure_utc_aware, utcnow
from core.usage import log_usage_event, verify_api_token
from core.input_limits import validate_event_meta
from core.resource_budget import ResourceLimitError, setting
from core.weather import get_weather_with_cache
from services.alert_temperature import validated_point, verified_daily
from services.api_service import PILOT_EVENT_TYPES
from services.warning_service import get_warning_snapshot
from services.user._common import _create_pair_record
from utils.parsers import safe_json_loads
from utils.validators import sanitize_input

bp = Blueprint("mp_api", __name__, url_prefix="/mp/api/v1")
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
        row = WeatherCache.query.filter_by(location=DEFAULT_CITY_LABEL).first()
        ttl = current_app.config.get("WEATHER_CACHE_TTL_MINUTES", WEATHER_CACHE_TTL_MINUTES)
        if (row and row.is_mock is False and row.fetched_at
                and timedelta(0) <= utcnow() - ensure_utc_aware(row.fetched_at) < timedelta(minutes=ttl)):
            return safe_json_loads(row.payload)
    except Exception:
        # 不记录地址、供应商响应或异常文本。不让补充信息失败覆盖预警。
        current_app.logger.warning("小程序暂时不能核对参考点的日预报")
    return {}


def _daily_summary(data, point, now):
    """温度只作站内参考。旧缓存没有参考点、预报日或更新时间时不补值。"""
    data = data if isinstance(data, dict) else {}
    evidence = verified_daily(data, point, now)
    if evidence is None:
        return dict(weather_available=False, is_mock=data.get("is_mock") is True,
                    temperature_min=None, temperature_max=None, trigger=None, triggers=[],
                    forecast_date=None, updated_at=None, expires_at=None)
    low, high, stamp = evidence
    local = now.astimezone(_BEIJING)
    today = local.date().isoformat()
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    expires = min(midnight.astimezone(timezone.utc), stamp + timedelta(hours=12))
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
        Pair.caregiver_id == g.api_user_id,
        Pair.member_id.is_(None) | (FamilyMember.user_id == g.api_user_id),
    )


def _pair_for_user(pair_id: int):
    return _owned_pairs().filter(Pair.id == pair_id).first()


@bp.route('/token/revoke', methods=['POST'], endpoint='revoke_token')
@limiter.limit(lambda: current_app.config.get('RATE_LIMIT_MP_WRITE', '30 per minute'), key_func=_mp_rate_limit_key)
@require_api_token
def revoke_token():
    """退出绑定时在服务端撤销当前凭证。"""
    g.api_token.revoked_at = utcnow()
    db.session.commit()
    return jsonify({'success': True, 'data': {'revoked': True}})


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
    # 推送需要明确的开关选择，字符串 "false" 和数字均不能作为同意。
    if not isinstance(payload, dict) or type(payload.get("push_enabled")) is not bool:
        return jsonify({"success": False, "error": "invalid_push_enabled"}), 400
    wx_uid = sanitize_input(payload.get("wxpusher_uid"), max_length=80)
    wx_uid = (wx_uid.strip() if isinstance(wx_uid, str) else None) or None
    push_enabled = payload["push_enabled"]
    if push_enabled and not wx_uid:
        push_enabled = False

    user.wxpusher_uid = wx_uid
    user.push_enabled = bool(push_enabled)
    db.session.commit()
    log_usage_event(
        "settings_updated",
        user_id=user.id,
        source="miniprogram",
        meta={"fields": ["wxpusher_uid", "push_enabled"]},
    )
    return jsonify({"success": True, "data": {"wxpusher_uid": user.wxpusher_uid, "push_enabled": bool(user.push_enabled)}})


@bp.route("/elders", endpoint="elders_list")
@limiter.limit(lambda: current_app.config.get("RATE_LIMIT_MP_READ", "120 per minute"), key_func=_mp_rate_limit_key)
@require_api_token
def elders_list():
    page = max(1, min(request.args.get("page", 1, type=int), 10000))
    page_size = min(50, max(1, setting("PAIR_LIST_PAGE_SIZE", 20)))
    query = _owned_pairs().add_entity(FamilyMember).filter(Pair.status == "active")
    if "pair_id" in request.args:
        pair_id = request.args.get("pair_id", type=int)
        if pair_id is None or not 0 < pair_id <= 9223372036854775807:
            return jsonify({"success": False, "error": "invalid_pair_id"}), 400
        # 详情查询继续使用本人名下的有效绑定，避免依赖列表所在页。
        query = query.filter(Pair.id == pair_id)
        page = 1
    pairs = query.order_by(Pair.created_at.desc(), Pair.id.desc()).offset(
        (page - 1) * page_size).limit(page_size + 1).all()
    has_more = len(pairs) > page_size
    pairs = pairs[:page_size]

    # 一页的所有家人共享一次县级参考点查询，空页不请求天气。
    point = _reference_point()
    data = _daily_weather(point) if pairs else {}
    now = utcnow()
    summary = _daily_summary(data, point, now)
    result = []
    for p, member in pairs:
        result.append(
            {
                "pair_id": p.id,
                "location_query": p.location_query,
                "community_code": p.community_code,
                "member": (
                    {
                        "id": member.id,
                        "name": member.name,
                        "relation": member.relation,
                        "age": member.age,
                        "gender": member.gender,
                        "chronic_diseases": safe_json_loads(member.chronic_diseases, []),
                    }
                    if member
                    else None
                ),
                "today": summary,
            }
        )

    return _private_json(result, now, page=page, has_more=has_more)


@bp.route("/elders", methods=["POST"], endpoint="elders_create")
@limiter.limit(lambda: current_app.config.get("RATE_LIMIT_MP_WRITE", "30 per minute"), key_func=_mp_rate_limit_key)
@require_api_token
def elders_create():
    payload = request.get_json(silent=True) or {}
    name = sanitize_input(payload.get("name"), max_length=50) or ""
    relation = sanitize_input(payload.get("relation"), max_length=20) or ""
    location_query = sanitize_input(payload.get("location_query"), max_length=200) or ""
    if not name or not location_query:
        return jsonify({"success": False, "error": "missing_fields"}), 400

    age = payload.get("age")
    try:
        age = int(age) if age is not None and str(age).strip() else None
    except Exception:
        age = None
    gender = sanitize_input(payload.get("gender"), max_length=10)
    chronic = payload.get("chronic_diseases")
    chronic = chronic if isinstance(chronic, list) else []
    chronic = [sanitize_input(item, max_length=50) for item in chronic if item]
    chronic = [c for c in chronic if c]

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
    except ResourceLimitError:
        db.session.rollback()
        return jsonify({"success": False, "error": "pair_limit_reached"}), 429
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
    )

    return jsonify({"success": True, "data": {"pair_id": pair.id, "member_id": member.id}})


@bp.route("/elders/<int:pair_id>", methods=["PATCH"], endpoint="elders_patch")
@limiter.limit(lambda: current_app.config.get("RATE_LIMIT_MP_WRITE", "30 per minute"), key_func=_mp_rate_limit_key)
@require_api_token
def elders_patch(pair_id: int):
    pair = _pair_for_user(pair_id)
    if not pair:
        return jsonify({"success": False, "error": "not_found"}), 404

    payload = request.get_json(silent=True) or {}
    location_query = sanitize_input(payload.get("location_query"), max_length=200)
    if location_query is not None:
        pair.location_query = location_query
        if location_query:
            pair.community_code = location_query[:100]

    chronic = payload.get("chronic_diseases")
    if chronic is not None and pair.member_id:
        chronic = chronic if isinstance(chronic, list) else []
        chronic = [sanitize_input(item, max_length=50) for item in chronic if item]
        chronic = [c for c in chronic if c]
        member = FamilyMember.query.filter_by(id=pair.member_id, user_id=g.api_user_id).first()
        if member:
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


@bp.route("/alerts", endpoint="alerts_list")
@limiter.limit(lambda: current_app.config.get("RATE_LIMIT_MP_ALERTS", "30 per minute"), key_func=_mp_rate_limit_key)
@require_api_token
def alerts_list():
    ids = request.args.getlist("pair_id")
    if (len(ids) != 1 or not re.fullmatch(r"[1-9][0-9]{0,18}", ids[0])
            or int(ids[0]) > 9223372036854775807):
        return jsonify({"success": False, "error": "invalid_pair_id"}), 400
    pair = _pair_for_user(int(ids[0]))
    if not pair or pair.status != "active":
        return jsonify({"success": False, "error": "not_found"}), 404

    point = _reference_point()
    weather = _daily_weather(point, cache_only=True)
    snapshot = get_warning_snapshot(point)
    now = utcnow()
    return _private_json({
        **snapshot,
        "location": {"query": _REFERENCE, "code": None, "provider": "QWeather"},
        "weather": _daily_summary(weather, point, now),
    }, now)


@bp.route("/events", methods=["POST"], endpoint="events")
@limiter.limit(lambda: current_app.config.get("RATE_LIMIT_MP_EVENTS", "60 per minute"), key_func=_mp_rate_limit_key)
@require_api_token
def events():
    try:
        payload = request.get_json(silent=True) or {}
    except RecursionError:
        return jsonify({'success': False, 'error': 'meta_too_deep'}), 400
    if not isinstance(payload, dict):
        return jsonify({'success': False, 'error': 'invalid_payload'}), 400
    event_type = sanitize_input(payload.get("event_type"), max_length=50) or ""
    if event_type not in PILOT_EVENT_TYPES:
        return jsonify({"success": False, "error": "invalid_event_type"}), 400
    pair_id = payload.get("pair_id")
    member_id = payload.get("member_id")
    try:
        meta = validate_event_meta(payload.get("meta"))
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400

    resolved_pair_id = None
    if pair_id is not None:
        try:
            pair_id_int = int(pair_id)
        except Exception:
            pair_id_int = None
        if pair_id_int:
            pair = _pair_for_user(pair_id_int)
            if pair:
                resolved_pair_id = pair.id

    resolved_member_id = None
    if member_id is not None:
        try:
            member_id_int = int(member_id)
        except Exception:
            member_id_int = None
        if member_id_int:
            member = FamilyMember.query.filter_by(id=member_id_int, user_id=g.api_user_id).first()
            if member:
                resolved_member_id = member.id

    log_usage_event(
        event_type,
        user_id=g.api_user_id,
        pair_id=resolved_pair_id,
        member_id=resolved_member_id,
        source="miniprogram",
        meta=meta,
    )
    return jsonify({"success": True})
