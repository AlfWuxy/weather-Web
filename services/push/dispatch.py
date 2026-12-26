# -*- coding: utf-8 -*-
"""Alert dispatch pipeline (pilot).

Strategy:
- Prefer official QWeather warnings (/warning/now)
- Otherwise use simple threshold rules (heat/cold)
- Deduplicate per (alert_id, user_id) for successful sends
- Track deliveries and clicks (AlertDelivery + /t/<token>)
"""

from __future__ import annotations

import json
import logging
import secrets
from collections import defaultdict
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

from flask import has_app_context

from core.config import app_setting

from core.db_models import AlertDelivery, FamilyMember, FamilyMemberProfile, Pair, User, WeatherAlert
from core.extensions import db
from core.time_utils import utcnow
from core.usage import log_usage_event, pair_event_references
from core.weather import get_weather_with_cache, is_qweather_online_weather
from services.location_resolver import resolve_location
from services.warning_service import get_qweather_warnings
from services.push.wxpusher import send as wxpusher_send

logger = logging.getLogger(__name__)


def _generate_delivery_token() -> str:
    # 32~43 chars; URL-safe.
    for _ in range(5):
        token = secrets.token_urlsafe(24)
        if not AlertDelivery.query.with_entities(AlertDelivery.id).filter_by(delivery_token=token).first():
            return token
    # Extremely unlikely; fall back to longer token.
    return secrets.token_urlsafe(32)


def _build_tracking_url(delivery_token: str) -> str:
    base = (app_setting("PUBLIC_BASE_URL") or "").strip()
    if not base:
        return ""
    return f"{base.rstrip('/')}/t/{delivery_token}"


def _warning_severity_rank(level: str) -> int:
    # Common CN warning levels: 红色 > 橙色 > 黄色 > 蓝色
    level = str(level or "")
    if "红" in level:
        return 4
    if "橙" in level:
        return 3
    if "黄" in level:
        return 2
    if "蓝" in level:
        return 1
    return 0


def _choose_primary_warning(warnings: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not warnings:
        return None
    return sorted(
        warnings,
        key=lambda w: (_warning_severity_rank(w.get("level")), len(str(w.get("text") or ""))),
        reverse=True,
    )[0]


def _threshold_alert(weather_data: Dict[str, Any]) -> Optional[Tuple[str, str, str]]:
    """Return (alert_type, alert_level, description) for threshold rules."""
    if not is_qweather_online_weather(weather_data):
        return None
    try:
        tmax = weather_data.get("temperature_max")
        tmin = weather_data.get("temperature_min")
        tmax_v = float(tmax) if tmax is not None else None
        tmin_v = float(tmin) if tmin is not None else None
    except Exception:
        tmax_v = None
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
) -> WeatherAlert:
    cutoff = now - timedelta(hours=max(int(dedupe_hours), 1))
    recent = WeatherAlert.query.filter(
        WeatherAlert.location == location_key,
        WeatherAlert.alert_type == alert_type,
        WeatherAlert.alert_date >= cutoff,
    ).order_by(WeatherAlert.alert_date.desc()).first()
    if recent:
        return recent

    record = WeatherAlert(
        alert_date=now,
        location=location_key,
        alert_type=str(alert_type or "")[:50],
        alert_level=str(alert_level or "")[:20],
        description=description,
        affected_communities=json.dumps([location_key], ensure_ascii=False),
        disease_correlation=json.dumps({}, ensure_ascii=False),
    )
    db.session.add(record)
    db.session.flush()
    return record


def _active_pair_settings():
    """仅从照护人名下的成员读取推送授权，地点绑定可以没有成员。"""
    return (
        db.session.query(
            Pair.id, Pair.caregiver_id, Pair.member_id, Pair.location_query, Pair.community_code,
            FamilyMemberProfile.alert_enabled.is_(True).label('alert_enabled'), FamilyMemberProfile.privacy_level,
        )
        .select_from(Pair)
        .outerjoin(FamilyMember, db.and_(FamilyMember.id == Pair.member_id, FamilyMember.user_id == Pair.caregiver_id))
        .outerjoin(FamilyMemberProfile, FamilyMemberProfile.member_id == FamilyMember.id)
        .filter(Pair.status == 'active')
    )


def _pair_allows_family_push(pair):
    if pair.member_id is None:
        return True
    return (pair.alert_enabled and isinstance(pair.privacy_level, str)
            and pair.privacy_level.strip().lower() == 'family')


def _pair_location(pair):
    return (pair.location_query or pair.community_code or '').strip()


def _current_recipient(user_id, candidates):
    """按原候选顺序复核地点、成员和账户开关，使用当前有效的接收地址。"""
    query = (
        _active_pair_settings().join(User, User.id == Pair.caregiver_id).add_columns(User.wxpusher_uid)
        .filter(Pair.caregiver_id == user_id, User.push_enabled.is_(True), User.wxpusher_uid.isnot(None))
    )
    for start in range(0, len(candidates), 500):
        batch = candidates[start:start + 500]
        rows = query.filter(Pair.id.in_([pair.id for pair in batch]))
        current = {row.id: row for row in rows if _pair_allows_family_push(row)}
        for original in batch:
            row = current.get(original.id)
            if row is None or row.member_id != original.member_id or _pair_location(row) != _pair_location(original):
                continue
            uid = row.wxpusher_uid.strip() if isinstance(row.wxpusher_uid, str) else ''
            return (row, uid) if uid else None
    return None


def _push_location_label(resolved: Dict[str, Any]) -> str:
    """第三方推送只使用静态公开地点标签，地址解析结果统一降为泛称。"""
    provider = str((resolved or {}).get("provider") or "").strip().lower()
    display_name = str((resolved or {}).get("display_name") or "").strip()
    if provider in {"map", "default"} and display_name:
        return display_name
    return "所在地区"


def _render_push_content(
    display_name: str,
    warning: Optional[Dict[str, Any]],
    threshold_desc: Optional[str],
) -> Tuple[str, str]:
    title = (warning.get("title") or "天气预警") if warning else "天气提醒"
    title = f"【宜老天气通】{display_name} {title}".strip()

    lines = [
        "你收到一条面向家中老人的天气行动提醒（请由你转述给家人）。",
        f"地点：{display_name}",
    ]

    if warning:
        level = warning.get("level") or ""
        wtype = warning.get("type") or ""
        if level or wtype:
            lines.append(f"官方预警：{wtype}{level}".strip())
        text = (warning.get("text") or "").strip()
        if text:
            lines.append(text[:220] + ("…" if len(text) > 220 else ""))
    elif threshold_desc:
        lines.append(f"阈值触发：{threshold_desc}")

    lines.append("提示：本工具不提供医疗诊断；如出现明显不适请及时就医或联系当地卫生服务。")
    content = "\n".join(lines)
    return title[:80], content


def dispatch_alerts(now=None, dedupe_hours: int = 6) -> Dict[str, Any]:
    """Main entry: compute + send alerts for all active pairs."""
    if not has_app_context():
        raise RuntimeError("dispatch_alerts must run inside Flask app context")

    now = now or utcnow()
    # 本轮只保留活跃编号，前一个地点解析期间后续配对仍可能撤权、换绑或迁址。
    pair_ids = db.session.scalars(db.select(Pair.id).where(Pair.status == 'active')).all()
    settings = _active_pair_settings()
    groups: Dict[str, Dict[str, Any]] = {}
    for pair_id in pair_ids:
        pair = settings.filter(Pair.id == pair_id).one_or_none()
        if pair is None or not _pair_allows_family_push(pair):
            continue
        query = _pair_location(pair)
        resolved = resolve_location(query, user_id=pair.caregiver_id)
        if query and resolved.get("provider") == "fallback":
            logger.warning("跳过未成功解析地点的推送分组，pair_id=%s", pair.id)
            continue
        code = resolved.get("location_code") or ""
        if not code:
            continue
        group = groups.setdefault(code, {"display_name": _push_location_label(resolved), "by_user": defaultdict(list)})
        if pair.caregiver_id:
            group["by_user"][pair.caregiver_id].append(pair)

    stats = {"pairs": len(pair_ids), "locations": len(groups), "alerts": 0, "deliveries": 0, "sent": 0, "failed": 0}

    for location_code, group in groups.items():
        # Prefer official warnings.
        warnings = get_qweather_warnings(location_code)
        primary_warning = _choose_primary_warning(warnings)

        weather_data, _ = get_weather_with_cache(location_code)
        threshold = _threshold_alert(weather_data)

        if primary_warning:
            alert_type = primary_warning.get("type") or "qweather_warning"
            alert_level = primary_warning.get("level") or ""
            description = primary_warning.get("title") or primary_warning.get("text") or "官方预警"
        elif threshold:
            alert_type, alert_level, description = threshold
        else:
            continue

        alert_id = _get_or_create_weather_alert(
            now=now,
            location_key=location_code,
            alert_type=alert_type,
            alert_level=alert_level,
            description=description,
            dedupe_hours=dedupe_hours,
        ).id
        stats["alerts"] += 1

        threshold_desc = threshold[2] if not primary_warning and threshold else None
        title, content = _render_push_content(group["display_name"], primary_warning, threshold_desc)
        for user_id, candidates in group["by_user"].items():
            sent_delivery = AlertDelivery.query.with_entities(AlertDelivery.id).filter_by(
                alert_id=alert_id, user_id=user_id, status="sent"
            ).first()
            if sent_delivery:
                continue

            delivery_token = _generate_delivery_token()
            tracking_url = _build_tracking_url(delivery_token)
            recipient = _current_recipient(user_id, candidates)
            if recipient is None:
                continue
            representative, wx_uid = recipient
            event_refs = pair_event_references(representative, user_id=user_id)

            result = wxpusher_send(wx_uid, title=title, content=content, url=tracking_url or None)
            ok = bool(result.get("ok"))
            status = "sent" if ok else "failed"

            delivery = AlertDelivery(
                alert_id=alert_id,
                user_id=user_id,
                pair_id=representative.id,
                channel="wxpusher",
                status=status,
                error=None if ok else (result.get("error") or None),
                delivery_token=delivery_token,
                sent_at=now,
            )
            db.session.add(delivery)
            db.session.commit()

            stats["deliveries"] += 1
            stats[status] += 1
            log_usage_event(
                f"push_{status}", **event_refs, source="cron",
                meta={"channel": "wxpusher", "alert_id": alert_id, "alert_type": alert_type},
            )

    return stats
