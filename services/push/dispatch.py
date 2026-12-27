# -*- coding: utf-8 -*-
"""试点预警推送流水线。

策略：
- 只读取都昌县共享的 MiniProgramSnapshot
- 优先使用快照预警，否则使用高温/低温阈值
- 按 (alert_id, user_id, channel) 对所有投递状态做数据库级单次占位
- 记录投递与用户主动送达确认（AlertDelivery + /t/<token>）
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import secrets
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from flask import current_app, has_app_context
from sqlalchemy.exc import IntegrityError

from core.db_models import AlertDelivery, FamilyMemberProfile, Pair, User, WeatherAlert
from core.extensions import db
from core.time_utils import ensure_utc_aware, utcnow
from core.usage import log_usage_event
from core.weather import (
    is_qweather_production_ready,
    normalize_health_model_weather,
)
from services.miniprogram_auth import current_privacy_version
from services.miniprogram_service import canonical_location, get_bootstrap_payload
from services.push.locks import push_owner_lock
from services.reminder_links import public_link
from services.push.wxpusher import send as wxpusher_send

logger = logging.getLogger(__name__)

DELIVERY_CHANNEL = "wxpusher"
DELIVERY_CLAIM_TTL = timedelta(minutes=10)
DELIVERY_TERMINAL_STATES = frozenset({"sent", "failed", "uncertain"})
DELIVERY_AUTHORIZATION_REVOKED = "push authorization revoked"
DELIVERY_LOCAL_FAILURES = frozenset({
    "missing uid",
    "missing WXPUSHER_APP_TOKEN",
    "invalid WXPUSHER_APP_TOKEN",
    "invalid WXPUSHER_API_BASE",
    "push owner lock unavailable",
    DELIVERY_AUTHORIZATION_REVOKED,
})


def _cfg(key: str, default=None):
    if has_app_context():
        return current_app.config.get(key, default)
    return default


def max_delivery_attempts() -> int:
    """返回包含首次发送在内的硬上限，任何配置都不能超过两次。"""
    try:
        configured = int(_cfg('WXPUSHER_MAX_DELIVERY_ATTEMPTS', 2))
    except (TypeError, ValueError):
        configured = 2
    return max(1, min(configured, 2))


def normalize_delivery_attempt_count(value: Any) -> int:
    """历史空值或非正数也按已发送过一次处理。"""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = 1
    return max(1, parsed)


def delivery_attempt_count_expression():
    """生成与 Python 归一规则一致的 SQL 表达式。"""
    return db.case(
        (AlertDelivery.attempt_count.is_(None), 1),
        (AlertDelivery.attempt_count < 1, 1),
        else_=AlertDelivery.attempt_count,
    )


def _generate_delivery_token() -> str:
    # 生成 32 到 43 个字符的 URL 安全令牌。
    for _ in range(5):
        token = secrets.token_urlsafe(24)
        if not AlertDelivery.query.filter_by(delivery_token=token).first():
            return token
    # 极低概率碰撞时改用更长令牌。
    return secrets.token_urlsafe(32)


def _build_tracking_url(delivery_token: str) -> str:
    return public_link(f"/t/{delivery_token}")


def _load_delivery_fresh(delivery_id: int) -> Optional[AlertDelivery]:
    return db.session.execute(
        db.select(AlertDelivery)
        .where(AlertDelivery.id == delivery_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _recover_stale_sending(now) -> int:
    """每轮调度先回收过期发送占位，避免旧预警永久悬空。"""
    cutoff = now - DELIVERY_CLAIM_TTL
    changed = db.session.execute(
        db.update(AlertDelivery)
        .where(
            AlertDelivery.status == "sending",
            db.or_(
                AlertDelivery.sent_at.is_(None),
                AlertDelivery.sent_at < cutoff,
            ),
        )
        .values(
            status="uncertain",
            error="发送占位已过期，供应商是否接收未知，禁止自动重试",
            reviewed_at=None,
            reviewed_by_user_id=None,
            review_action=None,
        )
        # SQLite 读取为无时区 datetime，禁止 ORM 在 Python 端重复比较。
        .execution_options(synchronize_session=False)
    ).rowcount
    db.session.commit()
    if changed:
        logger.warning("已将 %s 条过期发送占位转入人工复核", changed)
    return int(changed or 0)


def _existing_delivery_decision(delivery: AlertDelivery, now) -> Dict[str, Any]:
    """对已有占位做保守决策，任何不明确结果都禁止自动重发。"""
    state = str(delivery.status or "").strip().lower()
    delivery_id = int(delivery.id)

    if state == "sent":
        db.session.commit()
        return {"action": "skip", "state": "sent", "review_required": False}

    if state == "retry_ready":
        retry_limit = max_delivery_attempts()
        normalized_attempt_count = normalize_delivery_attempt_count(
            delivery.attempt_count
        )
        attempt_count_expression = delivery_attempt_count_expression()
        if normalized_attempt_count >= retry_limit:
            changed = db.session.execute(
                db.update(AlertDelivery)
                .where(
                    AlertDelivery.id == delivery_id,
                    AlertDelivery.status == "retry_ready",
                    attempt_count_expression >= retry_limit,
                )
                .values(
                    status="failed",
                    error="已达到人工重试上限，禁止再次发送",
                    reviewed_at=now,
                    reviewed_by_user_id=None,
                    review_action="retry_limit_reached",
                )
            ).rowcount
            if changed == 1:
                db.session.commit()
                return {
                    "action": "skip",
                    "state": "failed",
                    "review_required": False,
                }
            db.session.rollback()
            refreshed = _load_delivery_fresh(delivery_id)
            if refreshed is None:
                db.session.rollback()
                return {"action": "skip", "state": "missing", "review_required": False}
            return _existing_delivery_decision(refreshed, now)

        # 管理员允许重试与调度 claim 可能并发，必须只让一次 CAS 成功。
        claimed = db.session.execute(
            db.update(AlertDelivery)
            .where(
                AlertDelivery.id == delivery_id,
                AlertDelivery.status == "retry_ready",
                attempt_count_expression < retry_limit,
            )
            .values(
                status="sending",
                error=None,
                sent_at=now,
                attempt_count=attempt_count_expression + 1,
                reviewed_at=None,
                reviewed_by_user_id=None,
                review_action=None,
            )
        ).rowcount
        if claimed == 1:
            db.session.commit()
            return {
                "action": "send",
                "state": "sending",
                "review_required": False,
                "delivery_id": delivery_id,
                "delivery_token": delivery.delivery_token,
                "pair_id": delivery.pair_id,
            }
        db.session.rollback()
        refreshed = _load_delivery_fresh(delivery_id)
        if refreshed is None:
            db.session.rollback()
            return {"action": "skip", "state": "missing", "review_required": False}
        return _existing_delivery_decision(refreshed, now)

    if state == "sending":
        claimed_at = ensure_utc_aware(delivery.sent_at) if delivery.sent_at else None
        if claimed_at is not None and claimed_at >= now - DELIVERY_CLAIM_TTL:
            db.session.commit()
            return {
                "action": "skip",
                "state": "sending",
                "review_required": False,
            }

        # 进程可能在供应商已接收后崩溃。租约过期只能转人工协调，不能重发。
        changed = db.session.execute(
            db.update(AlertDelivery)
            .where(
                AlertDelivery.id == delivery_id,
                AlertDelivery.status == "sending",
                AlertDelivery.sent_at == delivery.sent_at,
            )
            .values(
                status="uncertain",
                error="发送占位已过期，供应商是否接收未知，禁止自动重试",
            )
        ).rowcount
        if changed == 1:
            db.session.commit()
            logger.warning("投递 %s 的发送占位已过期，已转人工确认", delivery_id)
            return {
                "action": "skip",
                "state": "uncertain",
                "review_required": True,
            }
        db.session.rollback()
        refreshed = _load_delivery_fresh(delivery_id)
        if refreshed is None:
            db.session.rollback()
            return {"action": "skip", "state": "missing", "review_required": False}
        return _existing_delivery_decision(refreshed, now)

    if state in DELIVERY_TERMINAL_STATES:
        db.session.commit()
        return {
            "action": "skip",
            "state": state,
            "review_required": (
                state == "uncertain"
                or (state == "failed" and not delivery.review_action)
            ),
        }

    delivery.status = "uncertain"
    delivery.error = delivery.error or "投递状态无法识别，禁止自动重试"
    db.session.commit()
    return {
        "action": "skip",
        "state": "uncertain",
        "review_required": True,
    }


def _claim_delivery(
    *,
    alert_id: int,
    user_id: int,
    pair_id: Optional[int],
    now,
) -> Dict[str, Any]:
    """用短事务占位；返回 send 时数据库写事务已经提交。"""
    existing = AlertDelivery.query.filter_by(
        alert_id=alert_id,
        user_id=user_id,
        channel=DELIVERY_CHANNEL,
    ).first()
    if existing is not None:
        return _existing_delivery_decision(existing, now)

    for _attempt in range(5):
        delivery_token = _generate_delivery_token()
        delivery = AlertDelivery(
            alert_id=alert_id,
            user_id=user_id,
            pair_id=pair_id,
            channel=DELIVERY_CHANNEL,
            status="sending",
            error=None,
            delivery_token=delivery_token,
            # sending 状态暂借 sent_at 记录占位时间，结束后改为本次结果时间。
            sent_at=now,
            attempt_count=1,
        )
        db.session.add(delivery)
        try:
            db.session.flush()
            delivery_id = int(delivery.id)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            # 并发调度会命中三元唯一约束；令牌碰撞则换新令牌再试。
            existing = AlertDelivery.query.filter_by(
                alert_id=alert_id,
                user_id=user_id,
                channel=DELIVERY_CHANNEL,
            ).first()
            if existing is not None:
                return _existing_delivery_decision(existing, now)
            continue
        return {
            "action": "send",
            "state": "sending",
            "review_required": False,
            "delivery_id": delivery_id,
            "delivery_token": delivery_token,
            "pair_id": pair_id,
        }

    raise RuntimeError("无法建立唯一投递占位")


def _finalize_delivery(
    delivery_id: int,
    result: Dict[str, Any],
    now,
    *,
    pair_id: Optional[int] = None,
) -> str:
    """只从 sending 状态 CAS 固化结果，并提交持有中的 owner 锁事务。"""
    ok = bool(result.get("ok"))
    error = str(result.get("error") or "").strip()
    if ok:
        state = "sent"
        stored_error = None
    elif error in DELIVERY_LOCAL_FAILURES:
        # 本地前置条件失败可以确定没有发出，仍需人工修复并明确重置后才能重试。
        state = "failed"
        stored_error = error[:1000]
    else:
        # 网络超时和供应商错误都可能发生在对方接收之后，统一按不明确处理。
        state = "uncertain"
        stored_error = (error or "供应商未返回可确认的投递结果")[:1000]

    values = {
        "status": state,
        "error": stored_error,
        "sent_at": now,
    }
    if pair_id is not None:
        values["pair_id"] = pair_id
    if error == DELIVERY_AUTHORIZATION_REVOKED:
        values.update(
            review_action="auth_revoked",
            reviewed_at=now,
            reviewed_by_user_id=None,
        )
    changed = db.session.execute(
        db.update(AlertDelivery)
        .where(
            AlertDelivery.id == delivery_id,
            AlertDelivery.status == "sending",
        )
        .values(**values)
    ).rowcount
    if changed == 1:
        db.session.commit()
        return state

    # 用户主动确认或其他 CAS 可能抢先完成，绝不覆盖已有事实。
    db.session.rollback()
    current = _load_delivery_fresh(delivery_id)
    if current is None:
        db.session.rollback()
        return "missing"
    current_state = str(current.status or "").strip().lower() or "uncertain"
    db.session.rollback()
    return current_state


def _reload_authorized_pairs(
    user_id: int,
    candidate_pair_ids: List[int],
) -> List[Pair]:
    """在 owner 锁内重新读取有效关系及成员级第三方推送授权。"""
    if not candidate_pair_ids:
        return []
    pair_query = db.select(Pair).where(
        Pair.id.in_(candidate_pair_ids),
        Pair.caregiver_id == user_id,
        Pair.status == "active",
    )
    pairs = list(
        db.session.execute(
            pair_query.execution_options(populate_existing=True)
        ).scalars()
    )
    profile_map = _load_family_member_profile_map(pairs)
    for profile in profile_map.values():
        db.session.refresh(profile)
    return [pair for pair in pairs if _pair_allows_family_push(pair, profile_map)]


def _reload_push_authorization(
    user_id: int,
    candidate_pair_ids: List[int],
):
    """在 file lock 内读取一次稳定授权快照，随后立即结束数据库事务。"""
    user = db.session.execute(
        db.select(User)
        .where(User.id == user_id, User.deleted_at.is_(None))
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if user is None:
        return None
    authorized_pairs = _reload_authorized_pairs(user_id, candidate_pair_ids)
    uid = (getattr(user, "wxpusher_uid", None) or "").strip()
    uid_is_verified = getattr(user, 'wxpusher_uid_verified_at', None) is not None
    consent_is_current = bool(
        getattr(user, "wxpusher_consented_at", None) is not None
        and getattr(user, "wxpusher_consent_version", None)
        == current_privacy_version()
    )
    if (
        not getattr(user, "push_enabled", False)
        or not uid
        or not uid_is_verified
        or not consent_is_current
        or not authorized_pairs
    ):
        return None
    pair = authorized_pairs[0]
    return {
        "uid": uid,
        "pair_id": int(pair.id),
        "member_id": getattr(pair, "member_id", None),
    }


def _warning_severity_rank(level: str, severity: str = "") -> int:
    # 官方中文色级优先，其次使用 CAP 严重度。
    level = str(level or "")
    if "红" in level:
        return 4
    if "橙" in level:
        return 3
    if "黄" in level:
        return 2
    if "蓝" in level:
        return 1
    cap_rank = {
        "extreme": 5,
        "severe": 4,
        "moderate": 3,
        "minor": 2,
        "unknown": 0,
    }
    return cap_rank.get(str(severity or "").strip().lower(), 0)


def _choose_primary_warning(warnings: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not warnings:
        return None
    return sorted(
        warnings,
        key=lambda w: (
            _warning_severity_rank(w.get("level"), w.get("severity")),
            len(str(w.get("text") or "")),
        ),
        reverse=True,
    )[0]


def _parse_warning_datetime(value: Any) -> Optional[datetime]:
    """把供应商预警时间解析为 UTC aware datetime。"""
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value or '').strip()
        if not text:
            return None
        if text.endswith(('Z', 'z')):
            text = f'{text[:-1]}+00:00'
        try:
            parsed = datetime.fromisoformat(text)
        except (TypeError, ValueError):
            logger.info('忽略无法解析的和风预警时间：%s', value)
            return None

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        # 和风中国城市预警的无偏移时间按中国标准时间解释。
        parsed = parsed.replace(tzinfo=ZoneInfo('Asia/Shanghai'))
    return parsed.astimezone(timezone.utc)


def _active_warning_window(
    warning: Dict[str, Any],
    now: datetime,
) -> Optional[Tuple[datetime, datetime]]:
    """只有有效期完整且当前生效的预警才能标记为官方。"""
    starts_at = _parse_warning_datetime((warning or {}).get('start_time'))
    ends_at = _parse_warning_datetime((warning or {}).get('end_time'))
    if starts_at is None or ends_at is None or ends_at < starts_at:
        return None
    current = ensure_utc_aware(now)
    if current < starts_at or current > ends_at:
        return None
    return starts_at, ends_at


def _threshold_alert(weather_data: Dict[str, Any]) -> Optional[Tuple[str, str, str]]:
    """返回阈值规则对应的预警类型、级别与说明。"""
    if not is_qweather_production_ready(weather_data):
        return None
    try:
        tmax = weather_data.get("temperature_max")
        tmin = weather_data.get("temperature_min")
        tmax_v = float(tmax) if tmax is not None else None
        tmin_v = float(tmin) if tmin is not None else None
    except Exception:
        tmax_v = None
        tmin_v = None
    if tmax_v is not None and not math.isfinite(tmax_v):
        tmax_v = None
    if tmin_v is not None and not math.isfinite(tmin_v):
        tmin_v = None

    if tmax_v is not None and tmax_v >= 35:
        return (
            "heat_threshold",
            "阈值",
            f"最高气温预计 ≥ 35°C（当前估计 {tmax_v:.1f}°C）",
        )
    if tmin_v is not None and tmin_v <= 5:
        return (
            "cold_threshold",
            "阈值",
            f"最低气温预计 ≤ 5°C（当前估计 {tmin_v:.1f}°C）",
        )
    return None


def _get_or_create_weather_alert(
    now,
    location_key: str,
    alert_type: str,
    alert_level: str,
    description: str,
    dedupe_hours: int = 6,
    dedupe_key: Optional[str] = None,
    exact_dedupe: bool = False,
    source: str = 'Legacy',
    is_official: bool = False,
    starts_at: Optional[datetime] = None,
    ends_at: Optional[datetime] = None,
) -> WeatherAlert:
    """创建预警记录；官方修订精确去重，阈值提醒保留滚动窗口。"""
    # 查询与写入使用相同长度，避免 v1 长事件名绕过去重。
    alert_type = str(alert_type or "")[:50]
    alert_level = str(alert_level or "")[:20]
    source = str(source or 'Legacy').strip()[:50] or 'Legacy'
    is_official = bool(is_official)
    if exact_dedupe and not dedupe_key:
        raise ValueError("官方预警精确去重必须提供修订键")
    dedupe_key = dedupe_key or _build_alert_dedupe_key(
        now=now,
        location_key=location_key,
        alert_type=alert_type,
        alert_level=alert_level,
        dedupe_hours=dedupe_hours,
    )
    if exact_dedupe:
        # 官方事件只能命中同一修订键，禁止回退到粗粒度时间窗。
        exact = WeatherAlert.query.filter_by(dedupe_key=dedupe_key).first()
        if exact is not None:
            # 升级前已有精确修订键时补齐来源，不根据旧文案猜测。
            exact.source = source
            exact.is_official = is_official
            exact.starts_at = starts_at
            exact.ends_at = ends_at
            db.session.flush()
            return exact
    else:
        cutoff = now - timedelta(hours=max(int(dedupe_hours), 1))
        recent = WeatherAlert.query.filter(
            WeatherAlert.location == location_key,
            WeatherAlert.alert_type == alert_type,
            WeatherAlert.alert_level == alert_level,
            WeatherAlert.source == source,
            WeatherAlert.is_official.is_(is_official),
            WeatherAlert.alert_date >= cutoff,
        ).order_by(WeatherAlert.alert_date.desc()).first()
        if recent:
            return recent

    record = WeatherAlert(
        alert_date=now,
        location=location_key,
        alert_type=alert_type,
        alert_level=alert_level,
        description=description,
        affected_communities=json.dumps([location_key], ensure_ascii=False),
        disease_correlation=json.dumps({}, ensure_ascii=False),
        dedupe_key=dedupe_key,
        source=source,
        is_official=is_official,
        starts_at=starts_at,
        ends_at=ends_at,
    )
    db.session.add(record)
    try:
        db.session.flush()
        return record
    except IntegrityError:
        # 并发入口可能同时越过 recent 查询，唯一键只允许一个 winner。
        db.session.rollback()
        winner = WeatherAlert.query.filter_by(dedupe_key=dedupe_key).first()
        if winner is None:
            raise
        winner.source = source
        winner.is_official = is_official
        winner.starts_at = starts_at
        winner.ends_at = ends_at
        db.session.flush()
        return winner


def _normalize_alert_component(value: Any, *, folded: bool = False) -> str:
    """规范化预警键字段，消除全半角与无意义空白差异。"""
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    normalized = " ".join(normalized.split())
    return normalized.casefold() if folded else normalized


def _normalize_alert_time(value: Any) -> str:
    """将有时区的 ISO 时间统一为 UTC，无法解析时保留规范化文本。"""
    normalized = _normalize_alert_component(value)
    if not normalized:
        return ""
    candidate = normalized[:-1] + "+00:00" if normalized.endswith(("Z", "z")) else normalized
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return normalized
    if parsed.tzinfo is None:
        return normalized
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00",
        "Z",
    )


def _normalized_supersedes(warning: Dict[str, Any]) -> List[str]:
    """稳定排序官方替代事件标识，列表顺序变化不应制造新修订。"""
    raw_value = warning.get("supersedes")
    values = raw_value if isinstance(raw_value, (list, tuple, set)) else [raw_value]
    return sorted({
        normalized
        for value in values
        if (normalized := _normalize_alert_component(value))
    })


def _official_revision_markers(warning: Dict[str, Any]) -> List[List[str]]:
    """只读取允许列出的官方版本字段，避免把整段原始载荷写入键材料。"""
    raw = warning.get("raw") if isinstance(warning.get("raw"), dict) else {}
    values = [
        ("revision_id", warning.get("revision_id"), False),
        ("revision", warning.get("revision"), False),
        ("version", warning.get("version"), False),
        ("update_time", warning.get("update_time"), True),
        ("sent_time", warning.get("sent_time"), True),
        ("raw_revision_id", raw.get("revisionId"), False),
        ("raw_revision", raw.get("revision"), False),
        ("raw_version", raw.get("version"), False),
        ("raw_sequence", raw.get("sequence"), False),
        ("raw_update_time", raw.get("updateTime"), True),
        ("raw_sent", raw.get("sent"), True),
        ("raw_pub_time", raw.get("pubTime"), True),
        ("raw_issued_time", raw.get("issuedTime"), True),
    ]
    markers = []
    for label, value, is_time in values:
        if isinstance(value, (str, int, float)):
            normalized = (
                _normalize_alert_time(value)
                if is_time
                else _normalize_alert_component(value)
            )
            if normalized:
                markers.append([label, normalized])
    return markers


def _official_content_revision_digest(warning: Dict[str, Any]) -> str:
    """摘要公开预警内容变化，键中不保留标题、正文或行动说明明文。"""
    content = [
        _normalize_alert_component(warning.get("title")),
        _normalize_alert_component(warning.get("text")),
        _normalize_alert_component(warning.get("instruction")),
        _normalize_alert_component(warning.get("response"), folded=True),
        _normalize_alert_component(warning.get("status"), folded=True),
    ]
    encoded = json.dumps(
        content,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _build_alert_dedupe_key(
    *,
    now,
    location_key: str,
    alert_type: str,
    alert_level: str,
    dedupe_hours: int,
    warning: Optional[Dict[str, Any]] = None,
) -> str:
    """官方事件使用精确修订摘要；阈值事件使用固定时间窗摘要。"""
    if warning is not None:
        material = [
            "official-v2",
            _normalize_alert_component(location_key, folded=True),
            _normalize_alert_component(warning.get("source_id")),
            _normalize_alert_time(warning.get("start_time")),
            _normalize_alert_time(warning.get("end_time")),
            _normalize_alert_component(str(alert_type or "")[:50]),
            _normalize_alert_component(str(alert_level or "")[:20]),
            _normalize_alert_component(warning.get("message_type"), folded=True),
            _normalized_supersedes(warning),
            _official_revision_markers(warning),
            _normalize_alert_component(warning.get("severity"), folded=True),
            _normalize_alert_component(warning.get("certainty"), folded=True),
            _normalize_alert_component(warning.get("urgency"), folded=True),
            _official_content_revision_digest(warning),
        ]
    else:
        window_seconds = max(int(dedupe_hours), 1) * 3600
        window_id = int(ensure_utc_aware(now).timestamp()) // window_seconds
        material = [
            "threshold",
            _normalize_alert_component(location_key, folded=True),
            _normalize_alert_component(str(alert_type or "")[:50]),
            _normalize_alert_component(str(alert_level or "")[:20]),
            str(window_id),
        ]
    encoded = json.dumps(
        material,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _load_family_member_profile_map(pairs: List[Pair]) -> Dict[int, FamilyMemberProfile]:
    """只加载推送授权所需画像，避免读取不必要的成员身份信息。"""
    member_ids = sorted({p.member_id for p in pairs if getattr(p, "member_id", None)})
    if not member_ids:
        return {}
    from core.db_models import FamilyMember
    from services.miniprogram_auth import current_privacy_version
    # 未同意的遗留画像不进入推送决策；县级公开预警仍由第三方传输同意控制。
    rows = FamilyMemberProfile.query.join(FamilyMember, FamilyMember.id == FamilyMemberProfile.member_id).filter(
        FamilyMemberProfile.member_id.in_(member_ids),
        FamilyMember.health_sensitive_consented_at.isnot(None),
        FamilyMember.health_sensitive_consent_version == current_privacy_version(),
    ).all()
    return {profile.member_id: profile for profile in rows}


def _pair_allows_family_push(pair: Pair, profile_map: Dict[int, FamilyMemberProfile]) -> bool:
    """成员级开关和隐私级别必须先于第三方推送生效。"""
    member_id = getattr(pair, "member_id", None)
    if not member_id:
        return True
    profile = profile_map.get(member_id)
    if profile is None:
        return True
    if getattr(profile, "alert_enabled", True) is False:
        return False
    privacy_level = str(getattr(profile, "privacy_level", None) or "family").strip().lower()
    return privacy_level == "family"


def _load_dispatch_snapshot(now) -> Optional[Tuple[Dict[str, Any], Dict[str, str]]]:
    """只接收新鲜、可用且属于都昌县的持久化快照。"""
    canonical = canonical_location()
    try:
        payload = get_bootstrap_payload(now=now)
    except Exception:
        logger.exception("读取小程序天气快照失败，本轮推送已关闭")
        return None

    if not isinstance(payload, dict):
        logger.warning("小程序天气快照格式无效，本轮推送已关闭")
        return None
    if (
        not payload.get("snapshot_id")
        or payload.get("available") is not True
        or bool(payload.get("stale", True))
    ):
        logger.info("小程序天气快照缺失、不可用或已陈旧，本轮推送已关闭")
        return None

    location = payload.get("location")
    if not isinstance(location, dict):
        logger.warning("小程序天气快照缺少地点范围，本轮推送已关闭")
        return None
    snapshot_name = str(location.get("name") or "").strip()
    snapshot_code = str(location.get("code") or "").strip()
    if snapshot_name != canonical["name"] or snapshot_code != canonical["code"]:
        logger.warning("小程序天气快照不属于当前都昌县范围，本轮推送已关闭")
        return None
    current = payload.get("current")
    source_status = payload.get("source_status")
    if not isinstance(source_status, dict):
        logger.warning("小程序天气快照缺少来源状态，本轮推送已关闭")
        return None
    weather_status = source_status.get("weather") or {}
    forecast_status = source_status.get("forecast") or {}
    warning_status = source_status.get("warnings") or {}
    forecast_providers = {
        str(provider).strip().casefold()
        for provider in (forecast_status.get("providers") or [])
    }
    trusted_sources = bool(
        is_qweather_production_ready(current)
        and weather_status.get("available") is True
        and weather_status.get("is_mock") is not True
        and str(weather_status.get("provider") or "").strip().casefold()
        == "qweather"
        and forecast_status.get("available") is True
        and forecast_providers == {"qweather"}
        and warning_status.get("available") is True
        and str(warning_status.get("provider") or "").strip().casefold()
        == "qweather"
        and str(warning_status.get("status") or "").strip().casefold()
        in {"ok", "success"}
    )
    if not trusted_sources:
        logger.warning("小程序天气快照来源不完整或不可信，本轮推送已关闭")
        return None
    return payload, canonical


def _warning_window_text(warning: Dict[str, Any]) -> str:
    """只展示完整、顺序正确的预警有效期，不能把发布时间当成生效时间。"""
    raw = warning.get("raw")
    if isinstance(raw, dict) and not any(
        raw.get(key) for key in ("onsetTime", "effectiveTime", "startTime", "start")
    ):
        return ""
    local = ZoneInfo("Asia/Shanghai")

    def parse(value: Any) -> Optional[datetime]:
        if isinstance(value, str) and ":" not in value:
            return None
        instant = _parse_warning_datetime(value)
        return instant.astimezone(local) if instant else None

    try:
        start = parse(warning.get("start_time"))
        end = parse(warning.get("end_time"))
    except (TypeError, ValueError, OverflowError):
        return ""
    if not start or not end or end <= start:
        return ""

    def label(instant: datetime) -> str:
        year = f"{instant.year}年" if start.year != end.year else ""
        return f"{year}{instant.month}月{instant.day}日 {instant:%H:%M}"

    return f"预警有效期 {label(start)} 至 {label(end)}（北京时间）"


def _warning_level_text(warning: Dict[str, Any]) -> str:
    """严重程度与预警颜色分开，不把严重程度换算为颜色。"""
    level = str(warning.get("level") or warning.get("severity") or "").strip()
    severity = {"extreme": "极端", "severe": "严重", "moderate": "中等", "minor": "轻微"}
    key = level.lower()
    if key in severity:
        return f"（严重程度：{severity[key]}）"
    colors = {"red": "红色", "orange": "橙色", "yellow": "黄色", "blue": "蓝色", "unknown": ""}
    return colors.get(key, level)


def _render_push_content(
    display_name: str,
    elder_names: List[str],
    warning: Optional[Dict[str, Any]],
    threshold_desc: Optional[str],
    location_query: str,
) -> Tuple[str, str]:
    title = (warning.get("title") or "天气预警") if warning else "天气提醒"
    title = f"【宜老天气通】{display_name} {title}".strip()

    # 第三方推送只用已核实的粗粒度地区，不带老人姓名或家庭地址。
    lines = [
        "请把下面的天气提醒转告家里的老人。",
        f"地点：{display_name}",
    ]

    if warning:
        level = _warning_level_text(warning)
        wtype = warning.get("type") or ""
        if level or wtype:
            lines.append(f"官方预警：{wtype}{level}".strip())
        text = (warning.get("text") or "").strip()
        if text:
            lines.append(text[:220] + ("…" if len(text) > 220 else ""))
        window = _warning_window_text(warning)
        if window:
            lines.append(window)
        lines.append("数据来源：和风天气（QWeather）。预警可能延迟或过期，请以当地官方最新发布为准。")
    elif threshold_desc:
        lines.append(f"站内气温提醒：{threshold_desc}")
        lines.append("如需查看官方预警，请查当地气象部门的最新消息。")

    lines.append("这是日常提醒，不能代替医生的诊断。如有明显不适，请及时就医。")
    content = "\n".join(lines)
    return title[:80], content


def dispatch_alerts(now=None, dedupe_hours: int = 6) -> Dict[str, Any]:
    """从唯一的都昌县数据库快照计算并发送预警。"""
    if not has_app_context():
        raise RuntimeError("dispatch_alerts must run inside Flask app context")

    # 功能关闭时必须在任何数据库查询、状态回收和第三方外呼之前返回。
    if not bool(current_app.config.get("FEATURE_WXPUSHER", False)):
        return {
            "status": "disabled",
            "pairs": 0,
            "locations": 0,
            "alerts": 0,
            "deliveries": 0,
            "sent": 0,
            "failed": 0,
            "review_required": 0,
            "recovered_stale_sending": 0,
        }

    fixed_reference_time = now is not None
    reference_time = ensure_utc_aware(now or utcnow())
    recovered_stale_sending = _recover_stale_sending(reference_time)
    pairs = Pair.query.filter_by(status="active").all()
    if not pairs:
        return {
            "status": "idle_no_pairs",
            "pairs": 0,
            "locations": 0,
            "alerts": 0,
            "deliveries": 0,
            "sent": 0,
            "failed": 0,
            "review_required": 0,
            "recovered_stale_sending": recovered_stale_sending,
        }

    profile_map = _load_family_member_profile_map(pairs)
    eligible_pairs = [pair for pair in pairs if _pair_allows_family_push(pair, profile_map)]
    # ORM 对象会在预警提交后过期，提前固化候选 ID，锁外不再访问旧关系对象。
    by_user: Dict[int, List[int]] = defaultdict(list)
    for pair in eligible_pairs:
        if getattr(pair, "caregiver_id", None):
            by_user[int(pair.caregiver_id)].append(int(pair.id))

    stats = {
        "status": "idle_no_recipients",
        "pairs": len(pairs),
        "locations": 1 if eligible_pairs else 0,
        "alerts": 0,
        "deliveries": 0,
        "sent": 0,
        "failed": 0,
        "review_required": 0,
        "recovered_stale_sending": recovered_stale_sending,
    }
    if not eligible_pairs:
        return stats

    loaded = _load_dispatch_snapshot(reference_time)
    if loaded is None:
        stats["status"] = "snapshot_unavailable"
        return stats
    snapshot, canonical = loaded
    location_code = canonical["code"]
    display_name = canonical["name"]

    raw_warnings = snapshot.get("warnings")
    warnings = (
        [warning for warning in raw_warnings if isinstance(warning, dict)]
        if isinstance(raw_warnings, list)
        else []
    )
    active_warnings = []
    for warning in warnings:
        window = _active_warning_window(warning, reference_time)
        if window is not None:
            active_warnings.append((warning, window))
    primary_warning = _choose_primary_warning(
        [warning for warning, _window in active_warnings]
    )
    official_window = next(
        (
            window
            for warning, window in active_warnings
            if warning is primary_warning
        ),
        None,
    )
    weather_data = snapshot.get("current")
    threshold_weather = normalize_health_model_weather(
        weather_data if isinstance(weather_data, dict) else {}
    )
    threshold = _threshold_alert(threshold_weather or {})

    if primary_warning and official_window:
        alert_type = primary_warning.get("type") or "qweather_warning"
        alert_level = primary_warning.get("level") or primary_warning.get("severity") or ""
        description = primary_warning.get("title") or primary_warning.get("text") or "官方预警"
        source = 'QWeather'
        is_official = True
        starts_at, ends_at = official_window
    elif threshold:
        alert_type, alert_level, description = threshold
        source = 'AppThreshold'
        is_official = False
        starts_at = reference_time
        ends_at = None
    else:
        if warnings:
            logger.warning('快照预警缺少完整当前有效期，官方派发分支已关闭')
        stats["status"] = "idle_no_alert"
        return stats

    weather_alert = _get_or_create_weather_alert(
        now=reference_time,
        location_key=location_code,
        alert_type=alert_type,
        alert_level=alert_level,
        description=description,
        dedupe_hours=dedupe_hours,
        dedupe_key=_build_alert_dedupe_key(
            now=reference_time,
            location_key=location_code,
            alert_type=alert_type,
            alert_level=alert_level,
            dedupe_hours=dedupe_hours,
            warning=primary_warning,
        ),
        exact_dedupe=primary_warning is not None,
        source=source,
        is_official=is_official,
        starts_at=starts_at,
        ends_at=ends_at,
    )
    weather_alert_id = int(weather_alert.id)
    # 新预警必须先独立提交，后续 10 秒外呼期间不得持有 SQLite 写锁。
    db.session.commit()
    stats["alerts"] += 1

    # 所有授权家庭共享都昌县县级快照，避免按地址产生天气调用扇出。
    for user_id, candidate_pair_ids in by_user.items():

        threshold_desc = threshold[2] if (not primary_warning and threshold) else None
        title, content = _render_push_content(
            display_name=display_name,
            # WxPusher 是第三方渠道，不外发老人姓名或细粒度地址。
            elder_names=[],
            warning=primary_warning,
            threshold_desc=threshold_desc,
            location_query=display_name,
        )

        pair_id = None
        member_id = None
        attempted = False
        result = {"ok": False, "error": "push owner lock unavailable"}
        status = "failed"
        # 旧快照读取事务必须先结束，再进入统一的 file lock -> DB 顺序。
        db.session.rollback()
        try:
            with push_owner_lock(user_id):
                authorization = _reload_push_authorization(
                    user_id,
                    candidate_pair_ids,
                )
                db.session.rollback()
                if authorization is None:
                    # 撤权先完成时不创建占位，也绝不进入第三方外呼。
                    continue

                pair_id = authorization["pair_id"]
                member_id = authorization["member_id"]
                claim_time = (
                    reference_time
                    if fixed_reference_time
                    else ensure_utc_aware(utcnow())
                )
                claim = _claim_delivery(
                    alert_id=weather_alert_id,
                    user_id=user_id,
                    pair_id=pair_id,
                    now=claim_time,
                )
                if claim["action"] != "send":
                    if claim.get("review_required"):
                        stats["failed"] += 1
                        stats["review_required"] += 1
                    continue

                delivery_id = int(claim["delivery_id"])
                tracking_url = _build_tracking_url(str(claim["delivery_token"]))
                # claim 已提交；外呼期间不得持有 SQLite 读写事务。
                db.session.rollback()
                attempted = True
                try:
                    result = wxpusher_send(
                        authorization["uid"],
                        title=title,
                        content=content,
                        url=tracking_url or None,
                    )
                except Exception as exc:  # pragma: no cover - 正式客户端已自行收敛异常
                    logger.exception("WxPusher 外呼异常，投递结果按 uncertain 处理")
                    result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                if not isinstance(result, dict):
                    result = {"ok": False, "error": "供应商返回格式无效"}
                completion_time = (
                    reference_time
                    if fixed_reference_time
                    else ensure_utc_aware(utcnow())
                )
                status = _finalize_delivery(
                    delivery_id,
                    result,
                    completion_time,
                    pair_id=pair_id,
                )
        except (OSError, RuntimeError, ValueError):
            db.session.rollback()
            logger.exception("推送 owner 锁或投递占位不可用，本轮外呼已关闭")
            stats["failed"] += 1
            continue

        if not attempted:
            continue
        ok = status == "sent"

        stats["deliveries"] += 1
        if ok:
            stats["sent"] += 1
            log_usage_event(
                "push_sent",
                user_id=user_id,
                pair_id=pair_id,
                member_id=member_id,
                source="cron",
                meta={
                    "channel": DELIVERY_CHANNEL,
                    "alert_id": weather_alert_id,
                    "alert_type": alert_type,
                    "location_code": location_code,
                },
            )
        else:
            stats["failed"] += 1
            if status == "uncertain":
                stats["review_required"] += 1
            log_usage_event(
                "push_failed",
                user_id=user_id,
                pair_id=pair_id,
                member_id=member_id,
                source="cron",
                meta={
                    "channel": DELIVERY_CHANNEL,
                    "alert_id": weather_alert_id,
                    "alert_type": alert_type,
                    "location_code": location_code,
                    "error": result.get("error") or "",
                },
            )

    stats["status"] = "delivery_failed" if stats["failed"] else "completed"
    return stats
