# -*- coding: utf-8 -*-
"""仅向已选择家庭推送的照护人转述县级参考点信息。官方消息与站内气温规则分开处理。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import hashlib
import json
import re
import secrets
from zoneinfo import ZoneInfo

from flask import current_app, has_app_context

from config import COMMUNITY_COORDS_GCJ
from core.constants import DEFAULT_CITY_LABEL
from core.db_models import AlertDelivery, FamilyMember, FamilyMemberProfile, Pair, User, WeatherAlert
from core.extensions import db
from core.resource_budget import ResourceLease, _insert_ignore, release_lease
from core.time_utils import ensure_utc_aware, utcnow
from core.usage import log_usage_event
from core.weather import get_weather_with_cache, is_demo_mode
from services.alert_temperature import validated_point, verified_daily, verified_observation
from services.location_resolver import resolve_location
from services.push.wxpusher import send as wxpusher_send
from services.warning_service import get_warning_snapshot
from services.weather_alerts import parse_alert_time


_LOCAL = ZoneInfo("Asia/Shanghai")
_AREA = "都昌县参考点"
_SLOT = "weather-alert-dispatch"
_COUNTY_LABELS = {
    "都昌", DEFAULT_CITY_LABEL, "九江市都昌县", "江西省九江市都昌县", "其他村庄", *COMMUNITY_COORDS_GCJ,
}
_SEVERITY = {"Extreme": 4, "Severe": 3, "Moderate": 2, "Minor": 1}
_URGENCY = {"Immediate": 3, "Expected": 2, "Future": 1}


@dataclass(frozen=True)
class _Notice:
    kind: str
    level: str
    description: str
    title: str
    content: str
    versions: frozenset[str]


def _cfg(key: str, default=None):
    if has_app_context():
        return current_app.config.get(key, default)
    return default


def _generate_delivery_token() -> str:
    for _ in range(5):
        token = secrets.token_urlsafe(24)
        if not AlertDelivery.query.filter_by(delivery_token=token).first():
            return token
    return secrets.token_urlsafe(32)


def _build_tracking_url(delivery_token: str) -> str:
    base = (_cfg("PUBLIC_BASE_URL") or "").strip()
    if not base:
        return ""
    return f"{base.rstrip('/')}/t/{delivery_token}"


def _threshold_alert(weather, now=None):
    """只有通过独立来源与时效核验的气温才可触发站内提醒。"""
    now = now or utcnow()
    point = _cfg("QWEATHER_CANONICAL_LOCATION") or _cfg("DEFAULT_LOCATION")
    observation = verified_observation(weather, point, now)
    daily = verified_daily(weather, point, now)
    readings = []
    if observation:
        temp, observed = observation
        readings.append((f"{observed.astimezone(_LOCAL):%m月%d日 %H:%M} 实况", temp))
    if daily:
        low, high, updated = daily
        today = now.astimezone(_LOCAL).date()
        readings.extend([(f"{today:%m月%d日} 预报最高", high), (f"{today:%m月%d日} 预报最低", low)])
    hot = any(t >= 35 for _, t in readings)
    cold = any(t <= 5 for _, t in readings)
    if not (hot or cold):
        return None
    kind = "heat_cold_threshold" if hot and cold else "heat_threshold" if hot else "cold_threshold"
    facts = "，".join(f"{label} {t:g}°C" for label, t in readings)
    if daily:
        facts += f"（日预报更新于 {updated.astimezone(_LOCAL):%m月%d日 %H:%M}）"
    return kind, "站内温度提醒", facts


def _rating(w):
    # 只决定阅读顺序。保留每条预警，颜色与严重程度互不推断。
    return (
        w["urgency"] == "Immediate", _SEVERITY.get(w["severity"], 0),
        _URGENCY.get(w["urgency"], 0), w["phase"] == "active",
        parse_alert_time(w["issued_time"]), w["id"],
    )


def _when(value):
    stamp = parse_alert_time(value).astimezone(_LOCAL)
    return stamp.strftime("%m月%d日 %H:%M:%S" if stamp.second or stamp.microsecond else "%m月%d日 %H:%M")


def _version(w):
    # 同一消息从即将生效过渡到生效时不重复打扰，更新或升级则不被旧消息拦截。
    parts = [w[k] for k in ("id", "message_type", "issued_time", "start_time", "end_time",
                              "severity", "urgency", "certainty", "level", "onset_time",
                              "type", "title", "sender", "text", "instruction")]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:24]


def _build_notice(snapshot, weather, now, seen=frozenset()):
    """用本次核对时间区分无结果与不可用。排队期间再过期的消息也不发。"""
    checked = parse_alert_time(snapshot.get("checked_at"))
    expires = parse_alert_time(snapshot.get("expires_at"))
    status = snapshot.get("status") if checked and expires and checked <= now < expires else "unavailable"
    credits = ["QWeather"]
    if status in {"active", "ended", "empty"}:
        credits.extend(snapshot["attributions"])
    lines = [f"{_AREA} · 北京时间", "请核对家人所在位置的最新预警、去程和返程安排。"]
    ongoing = []
    if status == "active":
        for item in snapshot["warnings"]:
            end = parse_alert_time(item.get("end_time"))
            start = parse_alert_time(item.get("start_time"))
            if (item.get("message_type") not in ("alert", "update") or item.get("urgency") == "Past"
                    or not end or not start or now >= end):
                continue
            try:
                # 极端日期换算为北京时间可能越界。不要让一条异常消息挡住其余预警。
                end.astimezone(_LOCAL)
                if item["onset_time"]:
                    _when(item["onset_time"])
            except OverflowError:
                continue
            ongoing.append(dict(item, phase="upcoming" if start > now else "active"))
    ongoing.sort(key=_rating, reverse=True)
    warnings = [w for w in ongoing if _version(w) not in seen]
    if warnings:
        primary = warnings[0]
        kind = "warning"
        level = primary["level"] or primary["severity"]
        phase = "尚未生效" if primary["phase"] == "upcoming" else "已生效"
        title = f"官方预警转述（{phase}）{primary['title']}"
        if len(warnings) > 1:
            title = f"共 {len(warnings)} 条 · {title}"
        versions = frozenset(_version(w) for w in warnings)
        descriptions = []
        for w in warnings:
            sender = w["sender"] or "发布机构未列，请核对当地发布"
            timing = "尚未生效" if w["phase"] == "upcoming" else "已生效"
            label = "更新" if w["message_type"] == "update" else "发布"
            color = f" · {w['level']}" if w["level"] and w["level"] not in w["title"] else ""
            lines.extend([
                "", f"【{timing}】{w['title']}{color}", f"{sender} · {_when(w['issued_time'])} {label}",
                f"预警有效期 {_when(w['start_time'])} 至 {_when(w['end_time'])}",
            ])
            if w["onset_time"]:
                lines.append(f"天气预计开始于 {_when(w['onset_time'])}")
            lines.extend(s for s in (w["instruction"], w["text"]) if s)
            descriptions.append(f"{sender} · {w['title']} · {_when(w['issued_time'])} {label}")
        descriptions.extend(credits)
        # 记录当前这批的版本，便于分辨一条消失与真正增加。只记录公开消息摘要。
        description = "\n".join(descriptions + ["版本 " + " ".join(sorted(versions))])
    else:
        result = _threshold_alert(weather, now)
        if not result:
            return None
        kind, level, description = result
        if kind in seen or kind == "heat_cold_threshold" and {"heat_threshold", "cold_threshold"} <= seen:
            return None
        versions = frozenset()
        title = {"heat_threshold": "站内高温提醒", "cold_threshold": "站内低温提醒"}.get(kind, level)
        state = {
            "empty": "本次参考点查询没有返回预警。",
            "ended": "本次返回的预警已结束。",
            "active": "此前预警的有效期已过，请核对最新发布。",
        }.get(status, "暂时无法核实官方预警。")
        if ongoing:
            # 独立气温提醒仍需提示已有预警，不重发整篇已发送的指引。
            state = "参考点仍有已发布的预警。"
            for w in ongoing:
                timing = "尚未生效" if w["phase"] == "upcoming" else "已生效"
                sender = w["sender"] or "发布机构未列，请核对当地发布"
                state += (f"\n【{timing}】{w['title']} · {sender} · {_when(w['issued_time'])} 发布"
                          f"\n预警有效期 {_when(w['start_time'])} 至 {_when(w['end_time'])}")
        lines.extend([f"站内温度提醒 · {description}。", state, "请按当地气象部门最新消息安排出行。"])
        description += "\n" + "\n".join(credits)
    if status in {"active", "ended", "empty"}:
        lines.append(f"预警核对时间 {_when(snapshot['checked_at'])}")
    lines.extend(["", "数据来源", *credits])
    content = "\n".join(lines)
    # 发现疑似个人手机号或身份证号码时不转发，也不删改供应商要求完整展示的署名。
    if re.search(r"(?<![0-9])(?:1[3-9][0-9]{9}|[0-9]{17}[0-9Xx])(?![0-9])", content):
        return None
    return _Notice(kind, level, description, f"【宜老天气通】{_AREA} {title}"[:80], content, versions)


def _prior_versions(user_id, cutoff, now):
    """按成功投递时刻去重。只向这一位订阅者转述其尚未收到的消息版本。"""
    recent = db.session.query(WeatherAlert.alert_type, WeatherAlert.description).join(
        AlertDelivery, AlertDelivery.alert_id == WeatherAlert.id
    ).filter(
        WeatherAlert.location == _AREA, AlertDelivery.user_id == user_id, AlertDelivery.channel == "wxpusher",
        AlertDelivery.status == "sent", AlertDelivery.sent_at >= cutoff, AlertDelivery.sent_at <= now,
    )
    seen = set()
    for kind, description in recent:
        if kind == "warning":
            _, marker, versions = (description or "").rpartition("\n版本 ")
            if marker:
                seen.update(versions.split())
        elif kind == "heat_cold_threshold":
            seen.update({"heat_threshold", "cold_threshold"})
        else:
            seen.add(kind)
    return seen


def _alert_record(notice, now, cutoff):
    recent = WeatherAlert.query.filter(
        WeatherAlert.location == _AREA, WeatherAlert.alert_type == notice.kind,
        WeatherAlert.alert_level == notice.level, WeatherAlert.description == notice.description,
        WeatherAlert.alert_date >= cutoff, WeatherAlert.alert_date <= now,
    ).first()
    if recent:
        return recent
    record = WeatherAlert(
        alert_date=now, location=_AREA, alert_type=notice.kind, alert_level=notice.level,
        description=notice.description, affected_communities="[]", disease_correlation="{}",
    )
    db.session.add(record)
    db.session.flush()
    return record


def _member_allows(profile, at):
    if not profile or profile.alert_enabled is not True or profile.privacy_level != "family":
        return False
    # 兼容早期只有预警开关的资料。已选择渠道的家庭必须允许微信和同步通知。
    if profile.contact_prefs is not None:
        try:
            prefs = json.loads(profile.contact_prefs)
        except (TypeError, ValueError, RecursionError):
            return False
        if (not isinstance(prefs, dict) or prefs.get("notify_family") is not True
                or not isinstance(prefs.get("channels"), list) or "微信" not in prefs["channels"]):
            return False
    if not profile.quiet_hours:
        return True
    # 静默时段以北京时间为准。遇到无法判断的设置不擅自发送。
    clock = r"([01]?[0-9]|2[0-3]):([0-5][0-9])"
    match = re.fullmatch(clock + r"\s*[-–—~至]\s*" + clock, profile.quiet_hours.strip())
    if not match:
        return False
    h1, m1, h2, m2 = map(int, match.groups())
    start, end = h1 * 60 + m1, h2 * 60 + m2
    local = at.astimezone(_LOCAL)
    minute = local.hour * 60 + local.minute
    return not (start <= minute < end) if start < end else end <= minute < start


def _subscribers(at, owner=None):
    """只取授权与归属检查所需列。校验公开县名，家庭地址不送入地理编码。"""
    rows = db.session.query(
        Pair.id, Pair.caregiver_id, Pair.member_id, Pair.community_code, Pair.location_query, Pair.elder_code,
        User.wxpusher_uid, FamilyMember.user_id.label("member_owner"),
        FamilyMemberProfile.privacy_level, FamilyMemberProfile.alert_enabled,
        FamilyMemberProfile.contact_prefs, FamilyMemberProfile.quiet_hours,
    ).join(User, Pair.caregiver_id == User.id).outerjoin(
        FamilyMember, Pair.member_id == FamilyMember.id
    ).outerjoin(FamilyMemberProfile, Pair.member_id == FamilyMemberProfile.member_id).filter(
        Pair.status == "active", User.push_enabled.is_(True), ~User.username.ilike(r"qa\_%", escape="\\"),
    )
    if hasattr(Pair, "is_test"):
        rows = rows.filter(Pair.is_test.is_(False))
    if owner is not None:
        rows = rows.filter(Pair.caregiver_id == owner)
    subscribers = {}
    verified = {}
    for row in rows:
        uid = (row.wxpusher_uid or "").strip()
        if not uid or any((v or "").strip().lower().startswith("qa_")
                          for v in (row.elder_code, row.community_code, row.location_query)):
            continue
        if row.member_id is not None and (row.member_owner != row.caregiver_id or not _member_allows(row, at)):
            continue
        labels = _cfg("CITY_LOCATION_MAP")
        if owner is None:
            if row.caregiver_id not in verified:
                try:
                    fixed = resolve_location(DEFAULT_CITY_LABEL, user_id=row.caregiver_id)
                    verified[row.caregiver_id] = (fixed.get("provider") == "map"
                                                  and fixed.get("location_code") == labels[DEFAULT_CITY_LABEL])
                except Exception:
                    verified[row.caregiver_id] = False
            if not verified[row.caregiver_id]:
                continue
        if (row.community_code or "").strip() not in _COUNTY_LABELS:
            continue
        if row.location_query in labels and row.location_query not in _COUNTY_LABELS:
            continue
        _, pairs = subscribers.setdefault(row.caregiver_id, (uid, set()))
        pairs.add((row.id, row.member_id))
    return subscribers


def _claim_dispatch(owner):
    """与地理编码隔离的定时任务互斥键。进程中断后自动过期，不持库锁等外部回执。"""
    now = utcnow()
    until = now + timedelta(minutes=2)
    table = ResourceLease.__table__
    with db.engine.begin() as conn:
        _insert_ignore(conn, table, {"key": _SLOT, "owner": "", "expires_at": now})
        claimed = conn.execute(table.update().where(
            table.c.key == _SLOT, (table.c.expires_at <= now) | (table.c.owner == owner),
        ).values(owner=owner, expires_at=until))
    return until if claimed.rowcount == 1 else None


def _accepted(result, uid):
    """只记渠道受理。渠道明确返回单项失败时，不能仅凭最外层成功就停止重试。"""
    if not isinstance(result, dict) or result.get("ok") is not True:
        return False
    raw = result.get("raw")
    if raw is None:
        return True
    items = raw.get("data") if isinstance(raw, dict) else None
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return False
    item = items[0]
    if item.get("uid") != uid or not ("code" in item or "status" in item):
        return False
    return (("code" not in item or item["code"] in (1000, "1000"))
            and ("status" not in item or str(item["status"]).lower() == "success"))


def dispatch_alerts(now=None, dedupe_hours: int = 6):
    """每位照护人每轮最多一条。发送前复核授权和时间，不附姓名、地址或健康字段。"""
    if not has_app_context():
        raise RuntimeError("dispatch_alerts must run inside Flask app context")
    at = ensure_utc_aware(now) if now is not None else None
    stats = {"pairs": Pair.query.filter_by(status="active").count(), "locations": 0, "alerts": 0,
             "deliveries": 0, "sent": 0, "failed": 0}
    point = validated_point(_cfg("QWEATHER_CANONICAL_LOCATION") or _cfg("DEFAULT_LOCATION"))
    if not point or not (_cfg("CITY_LOCATION_MAP") or {}).get(DEFAULT_CITY_LABEL):
        return stats
    subscribers = _subscribers(at or utcnow())
    if not subscribers or is_demo_mode():
        return stats

    owner = secrets.token_hex(16)
    lease = _claim_dispatch(owner)
    if not lease:
        return dict(stats, skipped="dispatcher_busy")
    try:
        return _dispatch_batch(at, dedupe_hours, subscribers, point, stats, owner, lease)
    finally:
        release_lease((_SLOT, owner))


def _dispatch_batch(at, dedupe_hours, subscribers, point, stats, owner, lease):
    stats["locations"] = 1
    snapshot = get_warning_snapshot(point)
    stats["warning_status"] = snapshot["status"]
    records = set()
    weather = None
    weather_checked = False

    for user_id, (uid, original) in subscribers.items():
        left = lease - utcnow()
        if left <= timedelta(0):
            return dict(stats, skipped="dispatcher_expired")
        if left < timedelta(seconds=30):
            lease = _claim_dispatch(owner)
            if not lease:
                return dict(stats, skipped="dispatcher_busy")
        checked = at or utcnow()
        cutoff = checked - timedelta(hours=max(int(dedupe_hours), 1))
        seen = _prior_versions(user_id, cutoff, checked)
        # 优先发送新的官方预警。旧预警持续期间仍独立核对气温，全县每轮最多取一次。
        if not _build_notice(snapshot, weather, checked, seen):
            if weather_checked:
                continue
            weather_checked = True
            try:
                weather, _ = get_weather_with_cache(DEFAULT_CITY_LABEL)
            except Exception:
                weather = None
            if not _build_notice(snapshot, weather, at or utcnow(), seen):
                continue
        token = _generate_delivery_token()
        db.session.commit()
        # 等待令牌和数据库提交期间可能进入静默、解绑或更换接收账户，用这次发送的时刻复核。
        sending = at or utcnow()
        consent = _subscribers(sending, owner=user_id).get(user_id)
        if not consent or consent[0] != uid:
            continue
        pairs = original.intersection(consent[1])
        if not pairs:
            continue
        if utcnow() >= lease:
            return dict(stats, skipped="dispatcher_expired")
        # 排除排队期间已过期的条目，保留同批仍能核实的其他提醒。
        notice = _build_notice(snapshot, weather, sending, seen)
        if not notice:
            continue
        try:
            result = wxpusher_send(uid, title=notice.title, content=notice.content,
                                   url=_build_tracking_url(token) or None)
            ok = _accepted(result, uid)
        except Exception:
            ok = False
        # 回执和对应的提醒摘要在一个事务中保存，不在网络等待期间占用数据库写锁。
        alert_id = _alert_record(notice, sending, cutoff).id
        records.add(alert_id)
        stats["alerts"] = len(records)
        status = "sent" if ok else "failed"
        # 同一人订阅了多条照护关系时，没有证据确定是哪一名成员收到了信息。
        pair_id, member_id = next(iter(pairs)) if len(pairs) == 1 else (None, None)
        delivery = AlertDelivery(
            alert_id=alert_id, user_id=user_id, pair_id=pair_id,
            channel="wxpusher", status=status, error=None if ok else "delivery_failed",
            delivery_token=token, sent_at=sending,
        )
        db.session.add(delivery)
        db.session.commit()
        stats["deliveries"] += 1
        stats[status] += 1
        log_usage_event(
            "push_sent" if ok else "push_failed", user_id=user_id, pair_id=delivery.pair_id,
            member_id=member_id, source="cron",
            meta={"channel": "wxpusher", "alert_id": delivery.alert_id,
                  "alert_type": "warning" if notice.versions else "threshold"},
        )
    return stats
