# -*- coding: utf-8 -*-
"""仅向已选择家庭推送的照护人转述县级参考点信息。官方消息与站内气温规则分开处理。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import json
import logging
import re
import secrets
from zoneinfo import ZoneInfo

from flask import current_app, has_app_context

from core.constants import DEFAULT_CITY_LABEL
from core.db_models import AlertDelivery, FamilyMember, FamilyMemberProfile, Pair, User, WeatherAlert
from core.extensions import db
from core.heat_inputs import COLD_DAY_C, HOT_DAY_C
from core.time_utils import ensure_utc_aware, utcnow
from core.usage import log_usage_event
from core.weather import get_qweather_forecast_with_cache, get_weather_with_cache, is_demo_mode
from services.alert_temperature import forecast_preparation, validated_point, verified_observation
from services.forecast_revision import at_weather_read, resolve_daily
from services.push.dispatch_guard import dispatch_slot
from services.push.wxpusher import accepted as _accepted, send as wxpusher_send
from services.warning_service import REFERENCE_LABEL, get_warning_snapshot, reference_pair
from services.weather_alerts import parse_alert_time, recheck_snapshot, safe_public_text


_LOCAL = ZoneInfo("Asia/Shanghai")
_AREA = REFERENCE_LABEL
logger = logging.getLogger(__name__)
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
    source: str
    starts_at: datetime
    ends_at: datetime | None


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


def _threshold_alert(weather, now=None, forecast=None):
    """只有通过独立来源与时效核验的气温才可触发站内提醒。"""
    now = now or utcnow()
    point = _cfg("QWEATHER_CANONICAL_LOCATION") or _cfg("DEFAULT_LOCATION")
    decision = resolve_daily(weather, forecast, point, now)
    return _temperature_notice(verified_observation(weather, point, now), decision.daily, now)


def _temperature_notice(observation, daily, now):
    readings = []
    if observation:
        temp, observed = observation
        readings.append((f"{observed.astimezone(_LOCAL):%m月%d日 %H:%M} 实况", temp))
    if daily:
        low, high, updated = daily
        today = now.astimezone(_LOCAL).date()
        readings.extend([(f"{today:%m月%d日} 预报最高", high), (f"{today:%m月%d日} 预报最低", low)])
    hot = any(t >= HOT_DAY_C for _, t in readings)
    cold = any(t <= COLD_DAY_C for _, t in readings)
    if not (hot or cold):
        return None
    kind = "heat_cold_threshold" if hot and cold else "heat_threshold" if hot else "cold_threshold"
    facts = "，".join(f"{label} {t:g}°C" for label, t in readings)
    if daily:
        facts += f"（日预报更新于 {updated.astimezone(_LOCAL):%m月%d日 %H:%M}）"
    return kind, "行动阈值", f"达到站内行动阈值，{facts}"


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
    parts.append(sorted(w["supersedes"]))
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:24]


def _build_notice(snapshot, weather, now, seen=frozenset(), *, forecast=None, urgent_only=False, previous=None):
    """用本次核对时间区分无结果与不可用。排队期间再过期的消息也不发。"""
    try:
        snapshot = recheck_snapshot(snapshot, now)
        status = snapshot["status"]
    except (ValueError, TypeError, OverflowError):
        status = "unavailable"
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
    if urgent_only:
        # 沿用静默规则，只转述已生效、明确为红色或极其严重的官方消息。
        # 颜色和 CAP 各自判断，不改写预警严重度。
        ongoing = [w for w in ongoing if w["phase"] == "active" and (
            w["level"] == "红色" or w["severity"] == "Extreme"
        )]
    ongoing.sort(key=_rating, reverse=True)
    warnings = [w for w in ongoing if _version(w) not in seen]
    if warnings:
        primary = warnings[0]
        lines.append("官方预警转述")
        kind = "warning"
        source = "QWeather"
        starts_at = parse_alert_time(primary["start_time"])
        ends_at = parse_alert_time(primary["end_time"])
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
            descriptions.extend([
                f"{sender} · {w['title']} · {_when(w['issued_time'])} {label}",
                f"预警有效期 {_when(w['start_time'])} 至 {_when(w['end_time'])}",
                w["text"],
            ])
        descriptions.extend(credits)
        # 记录当前这批的版本，便于分辨一条消失与真正增加。只记录公开消息摘要。
        description = "\n".join(descriptions + ["版本 " + " ".join(sorted(versions))])
    else:
        if urgent_only:
            return None
        point = _cfg("QWEATHER_CANONICAL_LOCATION") or _cfg("DEFAULT_LOCATION")
        decision = resolve_daily(weather, forecast, point, now, previous=previous)
        result = _temperature_notice(verified_observation(weather, point, now), decision.daily, now)
        if result and (result[0] in seen or (
                result[0] == "heat_cold_threshold" and {"heat_threshold", "cold_threshold"} <= seen)):
            result = None
        source = "AppThreshold"
        if not result and decision.days >= 3 and not decision.conflict:
            result = forecast_preparation(*forecast, point, now, include_today=not decision.superseded_first)
            source = "ForecastPrep"
        if not result or result[0] in seen:
            return None
        kind, level, description = result
        starts_at, ends_at = now, None
        versions = frozenset()
        title = {"heat_threshold": "站内高温提醒", "cold_threshold": "站内低温提醒"}.get(kind, "站内温度提醒")
        if source == "ForecastPrep":
            title = "站内明后天备勤提醒"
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
        lines.extend([f"{title} · {description}。", state, "请按当地气象部门最新消息安排出行。"])
        description += "\n" + "\n".join(credits)
    if status in {"active", "ended", "empty"}:
        lines.append(f"预警核对时间 {_when(snapshot['checked_at'])}")
    lines.extend(["", "数据来源", *credits])
    content = "\n".join(lines)
    # 发现疑似个人手机号或身份证号码时不转发，也不删改供应商要求完整展示的署名。
    if not safe_public_text(content):
        return None
    return _Notice(kind, level, description, f"【宜老天气通】{_AREA} {title}"[:80], content, versions,
                   source, starts_at, ends_at)


def _prior_versions(user_id, cutoff, now):
    """按成功投递时刻去重。只向这一位订阅者转述其尚未收到的消息版本。"""
    recent = db.session.query(WeatherAlert.alert_type, WeatherAlert.description, AlertDelivery.sent_at).join(
        AlertDelivery, AlertDelivery.alert_id == WeatherAlert.id
    ).filter(
        WeatherAlert.location == _AREA, AlertDelivery.user_id == user_id, AlertDelivery.channel == "wxpusher",
        AlertDelivery.status == "sent", AlertDelivery.sent_at >= cutoff, AlertDelivery.sent_at <= now,
    )
    seen = set()
    for kind, description, sent_at in recent:
        if kind == "warning":
            _, marker, versions = (description or "").rpartition("\n版本 ")
            if marker:
                seen.update(versions.split())
        elif ensure_utc_aware(sent_at).astimezone(_LOCAL).date() != now.astimezone(_LOCAL).date():
            # 站内“今日”和“明后天”随当地午夜变更，昨天的提示不能吞掉新一天。
            continue
        elif kind == "heat_cold_threshold":
            seen.update({"heat_threshold", "cold_threshold"})
        else:
            seen.add(kind)
    return seen


def _description_is_more_precise(existing: str | None, incoming: str | None) -> bool:
    """只用信息更充分的文案覆盖旧文案，避免官方记录被空值或短标题降级。"""
    old_text = str(existing or "").strip()
    new_text = str(incoming or "").strip()
    if not new_text or new_text == old_text:
        return False
    if not old_text or old_text in {"官方预警", "天气预警"}:
        return True
    return len(new_text) >= len(old_text)


def _get_or_create_weather_alert(
    now,
    location_key: str,
    alert_type: str,
    alert_level: str,
    description: str,
    dedupe_hours: int = 6,
    *,
    source: str = "Legacy",
    exact_version: bool = False,
    is_official: bool = False,
    starts_at: datetime | None = None,
    ends_at: datetime | None = None,
) -> WeatherAlert:
    """按 location+type+level+source+official+时间窗去重。

    同级窗口内复用同一行。黄改红这类 level 变化必须新建，禁止复用旧 id，
    也禁止把旧行原地改级别，否则 delivery 会把升级当成已推送而静默跳过。
    """
    cutoff = now - timedelta(hours=max(int(dedupe_hours), 1))
    # 来源和官方性必须进入去重键，避免应用阈值与官方预警互相吞并。
    type_key = str(alert_type or "")[:50]
    level_key = str(alert_level or "")[:20]
    source_key = str(source or "Legacy").strip()[:50] or "Legacy"
    official_key = bool(is_official)
    query = WeatherAlert.query.filter(
        WeatherAlert.location == location_key,
        WeatherAlert.alert_type == type_key,
        WeatherAlert.alert_level == level_key,
        WeatherAlert.source == source_key,
        WeatherAlert.is_official.is_(official_key),
        WeatherAlert.alert_date >= cutoff,
        WeatherAlert.alert_date <= now,
    )
    if exact_version:
        # 新链路同色同日也可能有不同消息、发布机构和更替关系。
        query = query.filter(WeatherAlert.description == description)
    recent = query.order_by(WeatherAlert.alert_date.desc()).first()
    if recent:
        if official_key and not exact_version:
            # 同一官方来源的最新非空时间代表供应商校正，空值不得抹掉已有有效期。
            if starts_at is not None and recent.starts_at != starts_at:
                recent.starts_at = starts_at
            if ends_at is not None and recent.ends_at != ends_at:
                recent.ends_at = ends_at
            if _description_is_more_precise(recent.description, description):
                recent.description = str(description).strip()
            db.session.flush()
        return recent

    # 级别、来源、官方性不同，或窗口内无同键记录时都必须新建。
    record = WeatherAlert(
        alert_date=now,
        location=location_key,
        alert_type=type_key,
        alert_level=level_key,
        description=description,
        source=source_key,
        is_official=official_key,
        starts_at=starts_at,
        ends_at=ends_at,
        affected_communities=json.dumps([location_key], ensure_ascii=False),
        disease_correlation=json.dumps({}, ensure_ascii=False),
    )
    db.session.add(record)
    db.session.flush()
    return record


def _member_allows(profile, at, *, urgent=False):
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
    clock = r"([01]?[0-9]|2[0-4])\s*[:：]\s*([0-5][0-9])"
    match = re.fullmatch(clock + r"\s*[-–—~～至]\s*" + clock, profile.quiet_hours.strip())
    if not match:
        return False
    h1, m1, h2, m2 = map(int, match.groups())
    if (h1 == 24 and m1) or (h2 == 24 and m2):
        return False
    start, end = h1 % 24 * 60 + m1, h2 * 60 + m2
    if start == end:
        return False
    local = at.astimezone(_LOCAL)
    minute = local.hour * 60 + local.minute
    quiet = start <= minute < end if start < end else minute >= start or minute < end
    return urgent or not quiet


def _subscribers(at, owner=None):
    """只取授权与归属检查所需列。家庭地址不送入地理编码。"""
    rows = db.session.query(
        Pair.id, Pair.caregiver_id, Pair.member_id, Pair.community_code, Pair.location_query, Pair.elder_code,
        User.wxpusher_uid, FamilyMember.user_id.label("member_owner"),
        FamilyMemberProfile.privacy_level, FamilyMemberProfile.alert_enabled,
        FamilyMemberProfile.contact_prefs, FamilyMemberProfile.quiet_hours,
    ).join(User, Pair.caregiver_id == User.id).outerjoin(
        FamilyMember, Pair.member_id == FamilyMember.id
    ).outerjoin(FamilyMemberProfile, Pair.member_id == FamilyMemberProfile.member_id).filter(
        Pair.status == "active", Pair.is_test.is_(False),
        User.push_enabled.is_(True), ~User.username.ilike(r"qa\_%", escape="\\"),
    )
    if owner is not None:
        rows = rows.filter(Pair.caregiver_id == owner)
    subscribers = {}
    for row in rows:
        uid = (row.wxpusher_uid or "").strip()
        if not uid or any((v or "").strip().lower().startswith("qa_")
                          for v in (row.elder_code, row.community_code, row.location_query)):
            continue
        if not reference_pair(row):
            continue
        if row.member_id is not None and (
                row.member_owner != row.caregiver_id or not _member_allows(row, at, urgent=True)):
            continue
        _, eligible, regular = subscribers.setdefault(row.caregiver_id, (uid, set(), set()))
        key = (row.id, row.member_id)
        eligible.add(key)
        if row.member_id is None or _member_allows(row, at):
            regular.add(key)
    return subscribers


def dispatch_alerts(now=None, dedupe_hours: int = 6):
    """每位照护人每轮最多一条。发送前复核授权和时间，不附姓名、地址或健康字段。"""
    if not has_app_context():
        raise RuntimeError("dispatch_alerts 必须在应用上下文内运行")
    stats = {"pairs": 0, "locations": 0, "alerts": 0, "deliveries": 0,
             "sent": 0, "failed": 0, "skipped_quiet_hours": 0, "event_errors": 0}
    if is_demo_mode():
        return stats
    point = validated_point(_cfg("QWEATHER_CANONICAL_LOCATION") or _cfg("DEFAULT_LOCATION"))
    if not point or not (_cfg("CITY_LOCATION_MAP") or {}).get(DEFAULT_CITY_LABEL):
        return dict(stats, skipped="missing_reference")
    at = ensure_utc_aware(now) if now is not None else None
    with dispatch_slot() as blocked:
        if blocked:
            return dict(stats, skipped=blocked)
        subscribers = _subscribers(at or utcnow())
        if not subscribers:
            return stats
        stats["pairs"] = sum(len(pairs) for _, pairs, _ in subscribers.values())
        return _dispatch_batch(at, dedupe_hours, subscribers, point, stats)


def _mark_delivery(user_id, delivery, pair_id, member_id, now):
    """仅在单一绑定能明确对应这次渠道受理时记事件。不把受理当成已读。"""
    if not pair_id:
        return
    from services.action_events import record_event

    pair = Pair.query.filter_by(id=pair_id, member_id=member_id, caregiver_id=user_id,
                               status="active", is_test=False).first()
    if pair is not None:
        record_event(pair, "delivered", "system", "wxpusher", script_version="alert-v1",
                     alert_id=delivery.alert_id, delivery_id=delivery.id, now=now)


def _last_consent(user_id, checked, at):
    """静默时段精确到分钟。授权查询跨分钟时重新核验一次，持续跨界或时钟回拨就不发。"""
    started = at or utcnow()
    if started < checked:
        return None, None
    for _ in range(2):
        consent = _subscribers(started, owner=user_id).get(user_id)
        finished = at or utcnow()
        if not consent or finished < started:
            break
        if finished.replace(second=0, microsecond=0) == started.replace(second=0, microsecond=0):
            return consent, finished
        started = finished
    return None, None


def _dispatch_batch(at, dedupe_hours, subscribers, point, stats):
    stats["locations"] = 1
    snapshot = get_warning_snapshot(point)
    stats["warning_status"] = snapshot["status"]
    records = set()
    weather, forecast, previous = None, None, None
    for user_id, (uid, original, regular) in subscribers.items():
        checked = at or utcnow()
        cutoff = checked - timedelta(hours=max(int(dedupe_hours), 1))
        seen = _prior_versions(user_id, cutoff, checked)
        # 新官方消息优先。每轮只在需要时核对一次实况和一次日预报。
        notice = _build_notice(snapshot, weather, checked, seen, forecast=forecast, urgent_only=not regular,
                               previous=previous)
        if not notice and not regular:
            stats["skipped_quiet_hours"] += 1
            continue
        if not notice and forecast is None:
            # 附带的日极值可能已被订正。即使旧极值已达线，也先核对独立的日预报。
            try:
                weather, _ = get_weather_with_cache(DEFAULT_CITY_LABEL)
                weather = at_weather_read(weather, at or utcnow())
            except Exception:
                weather = None
                db.session.rollback()
            try:
                days, _, meta = get_qweather_forecast_with_cache(DEFAULT_CITY_LABEL, days=7)
                forecast = days, meta
            except Exception:
                db.session.rollback()
                forecast = [], {}
            checked = at or utcnow()
            previous = resolve_daily(weather, forecast, point, checked)
            notice = _build_notice(snapshot, weather, checked, seen, forecast=forecast, previous=previous)
        if not notice:
            continue
        token = _generate_delivery_token()
        db.session.commit()
        # 排队期间可能进入静默、解绑、更换收件人，或消息和温度过期。
        tracking = _build_tracking_url(token) or None
        consent, sending = _last_consent(user_id, checked, at)
        if not consent or consent[0] != uid:
            continue
        eligible = original.intersection(consent[1])
        if not eligible:
            continue
        normal = eligible.intersection(consent[2])
        notice = _build_notice(snapshot, weather, sending, seen, forecast=forecast, urgent_only=not normal,
                               previous=previous)
        if not notice:
            if not normal:
                stats["skipped_quiet_hours"] += 1
            continue
        try:
            result = wxpusher_send(uid, title=notice.title, content=notice.content,
                                   url=tracking)
            ok = _accepted(result, uid)
        except Exception:
            ok = False
        # 同批多条官方预警各自有时限，单一表头时间对应首条，不能用它恢复当前状态。
        alert_id = _get_or_create_weather_alert(
            now=sending, location_key=_AREA, alert_type=notice.kind, alert_level=notice.level,
            description=notice.description, dedupe_hours=dedupe_hours, source=notice.source,
            exact_version=True, is_official=bool(notice.versions), starts_at=notice.starts_at, ends_at=notice.ends_at,
        ).id
        records.add(alert_id)
        stats["alerts"] = len(records)
        status = "sent" if ok else "failed"
        pairs = normal or eligible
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
        if ok and pair_id:
            try:
                _mark_delivery(user_id, delivery, pair_id, member_id, sending)
            except Exception:
                # 渠道回执已经入库，闭环记录失败不应导致再次发送。
                db.session.rollback()
                stats["event_errors"] += 1
                logger.warning("已记录渠道受理，未能写入对应的行动事件")
        log_usage_event(
            "push_sent" if ok else "push_failed", user_id=user_id, pair_id=delivery.pair_id,
            member_id=member_id, source="cron",
            meta={"channel": "wxpusher", "alert_id": delivery.alert_id,
                  "alert_type": "warning" if notice.versions else "threshold"},
        )
    return stats
