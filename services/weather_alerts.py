"""按 QWeather Weather Alert v1 处理单次返回的消息关系与各自的有效期。"""

from datetime import datetime, timedelta, timezone
from graphlib import TopologicalSorter
from unicodedata import normalize
import re

from core.provider_flags import valid_source_flags


_CLOCK = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?"
    r"(?:Z|[+-](?:(?:0[0-9]|1[0-3]):[0-5][0-9]|14:00))"
)
_COLORS = {
    "white": "白色", "gray": "灰色", "green": "绿色", "blue": "蓝色", "yellow": "黄色",
    "amber": "琥珀色", "orange": "橙色", "red": "红色", "purple": "紫色", "black": "黑色",
}
_CAP = {
    "severity": {"Extreme", "Severe", "Moderate", "Minor", "Unknown"},
    "certainty": {"Observed", "Likely", "Possible", "Unlikely", "Unknown"},
    "urgency": {"Immediate", "Expected", "Future", "Past", "Unknown"},
}


def parse_alert_time(value):
    """仅接受有明确时区的时间。拒绝缺省时区、非法偏移和 UTC 换算越界。"""
    if not isinstance(value, str) or not _CLOCK.fullmatch(value) or value.endswith("-00:00"):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
        # 微信和推送均以北京时间展示，排除转为本地时区会越界的日期。
        dt.astimezone(timezone(timedelta(hours=8)))
        return dt
    except (ValueError, OverflowError):
        return None


def _require(condition):
    if not condition:
        raise ValueError("预警数据不完整或相互矛盾")


def _text(value, required=False):
    if value is None and not required:
        return ""
    _require(isinstance(value, str) and (not required or value.strip()))
    _require(not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", value))
    # 不把疑似私人号码带入共享缓存、家庭端和转发材料，也不截短原文或署名。
    compact = re.sub(r"[\s()\u200b\u200c\u200d\-\u2010-\u2015]", "", normalize("NFKC", value))
    _require(not re.search(r"(?<!\d)(?:1[3-9]\d{9}|\d{17}[\dXx])(?!\d)", compact))
    _require(not re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", compact))
    return value


def safe_public_text(value):
    """复用同一组检查，在转发边界再次检查合成后的正文和署名。"""
    try:
        _text(value, required=True)
    except ValueError:
        return False
    return True


def _identifier(value):
    _require(_text(value, True) == value.strip() and not any(c.isspace() for c in value))
    return value


def _project(item):
    """只保留必要字段。颜色与严重性相互独立，不能从颜色反推严重性。"""
    _require(valid_source_flags(item, "QWeather"))
    msg, event, color = item.get("messageType"), item.get("eventType"), item.get("color")
    _require(valid_source_flags(msg, "QWeather") and valid_source_flags(event, "QWeather"))
    _require(color is None or valid_source_flags(color, "QWeather"))
    level = _text((color or {}).get("code")).lower()
    cap, missing = {}, []
    for name, allowed in _CAP.items():
        value = _text(item.get(name)).capitalize()
        if value not in allowed:
            missing.append(name)
            value = "Unknown"
        cap[name] = value
    return {
        "id": item.get("id"), "message_type": msg.get("code"), "supersedes": msg.get("supersedes", []),
        "title": item.get("headline"), "type": event.get("name"), "level": _COLORS.get(level, ""),
        "sender": _text(item.get("senderName")), "text": _text(item.get("description")),
        "instruction": _text(item.get("instruction")),
        "issued_time": item.get("issuedTime"), "start_time": item.get("effectiveTime"),
        "onset_time": _text(item.get("onsetTime")), "end_time": item.get("expireTime"),
        **cap, "missing_cap": missing,
    }


def project_alerts(payload):
    """仅明确的 zeroResult 才可表示本次查询无结果。拒绝旧协议、错误响应及混合格式。"""
    _require(valid_source_flags(payload, "QWeather") and not {"code", "error", "warning", "warnings"}.intersection(payload))
    meta = payload.get("metadata")
    _require(valid_source_flags(meta, "QWeather"))
    rows = payload.get("alerts", [])
    _require(isinstance(rows, list))
    return {
        "zero": meta.get("zeroResult"),
        "attributions": meta.get("attributions", []),
        "messages": [_project(row) for row in rows],
    }


def _checked_message(item, checked):
    """同样校验缓存和新消息。事件可能在发布前已经开始，不把四个时间合为一个。"""
    _require(valid_source_flags(item, "QWeather"))
    kind = item.get("message_type")
    _require(kind in ("alert", "update", "cancel"))
    supersedes = item.get("supersedes")
    _require(isinstance(supersedes, list) and bool(supersedes) == (kind != "alert"))
    previous = [_identifier(ref) for ref in supersedes]
    _require(len(previous) == len(set(previous)))
    _require(item.get("level") in ("", *_COLORS.values()))
    _require(all(isinstance(item.get(k), str) and item[k] in allowed for k, allowed in _CAP.items()))

    missing = item.get("missing_cap", [])
    _require(isinstance(missing, list) and all(
        isinstance(name, str) and name in _CAP and item[name] == "Unknown" for name in missing
    ))
    _require(len(missing) == len(set(missing)))
    provenance = {
        f"{name}_source": "default_unknown" if name in missing else "upstream_cap" for name in _CAP
    }

    issued = parse_alert_time(item.get("issued_time"))
    effective = parse_alert_time(item.get("start_time"))
    onset = parse_alert_time(item.get("onset_time"))
    expires = parse_alert_time(item.get("end_time"))
    _require(issued and issued <= checked and effective and expires and effective < expires)
    _require(item.get("onset_time") == "" or onset is not None)
    return {
        "id": _identifier(item.get("id")), "message_type": kind, "supersedes": previous,
        "level": item["level"], "title": _text(item.get("title"), True), "type": _text(item.get("type"), True),
        "sender": _text(item["sender"]), "text": _text(item["text"]), "instruction": _text(item["instruction"]),
        "issued_time": issued.isoformat(), "start_time": effective.isoformat(),
        "onset_time": onset.isoformat() if onset else "", "end_time": expires.isoformat(),
        **{k: item[k] for k in _CAP},
        # 保留旧版 CAP 字段来源。未知值不从颜色补算，也不当成“很有可能”。
        "cap_provenance": {**provenance, "imputed_fields": list(missing), "has_imputed_fields": bool(missing)},
    }


def _replacement_times(index, now):
    """由新到旧传播最早的替换时刻。后继即使已过期，也不能让前任复活。"""
    previous = {key: row["supersedes"] for key, row in index.items()}
    owner, current_owner, cutoff = {}, {}, {}
    for key in reversed(tuple(TopologicalSorter(previous).static_order())):
        if key not in index:  # 服务方可以只返回最新版本，不能补造前一版的内容。
            continue
        row = index[key]
        last = owner.setdefault(key, key)
        begins = parse_alert_time(row["start_time"])
        effective = min(begins, cutoff.get(key, begins))
        if effective <= now:
            active = current_owner.setdefault(key, key)
        for target in previous[key]:
            if target in index:
                _require(parse_alert_time(index[target]["issued_time"]) <= parse_alert_time(row["issued_time"]))
            # 两条不可协调的现行分支，不能只凭将来的一次合并就任选其一。
            _require(owner.setdefault(target, last) == last)
            if effective <= now:
                _require(current_owner.setdefault(target, active) == active)
            cutoff[target] = min(effective, cutoff.get(target, effective))
    return cutoff


def current_snapshot(body, checked, now, expires):
    """按读取时刻重建状态，缓存中的空数组也须通过来源与时限校验。"""
    _require(valid_source_flags(body, "QWeather") and checked <= now < expires)
    rows = body.get("messages")
    _require(isinstance(rows, list) and body.get("zero") is (not rows))
    credits = body.get("attributions")
    _require(isinstance(credits, list))
    index = {}
    for item in rows:
        row = _checked_message(item, checked)
        _require(index.setdefault(row["id"], row) == row)

    cutoff = _replacement_times(index, now)
    warnings, changes, switches = [], [], []
    for key, row in index.items():
        start = parse_alert_time(row["start_time"])
        end = parse_alert_time(row["end_time"])
        # 被提前覆盖、从未生效的版本不作为“即将生效”展示。
        if end <= now or key in cutoff and cutoff[key] <= max(start, now):
            continue
        if row["message_type"] != "alert" and start > now:
            switches.append(start)
        if row["message_type"] == "cancel":
            if start <= now:
                changes.append(dict(row, phase="cancelled"))
        elif row["urgency"] != "Past":
            warnings.append(dict(row, phase="upcoming" if start > now else "active"))
    status = "active" if warnings else ("ended" if rows else "empty")
    if switches:
        # 客户端仅取筛选后的消息。切换时必须让服务端依据完整原批次重新判定。
        expires = min([expires, *switches] + [parse_alert_time(r["end_time"]) for r in warnings + changes])
        if not warnings and not changes:
            # 只有尚未生效的撤销，且无可核实的原消息，不能提前断言结束。
            status = "unavailable"
    return {
        "status": status,
        "warnings": warnings, "changes": changes,
        "attributions": [_text(credit, True) for credit in credits],
        "checked_at": checked.isoformat(), "expires_at": expires.isoformat(),
    }


def recheck_snapshot(snapshot, now):
    """在响应边界重新判断时效。不能把失效、过去或已撤销的条目重新算进当前风险。"""
    _require(valid_source_flags(snapshot, "QWeather") and snapshot.get("status") in ("active", "ended", "empty"))
    checked, expires = (parse_alert_time(snapshot.get(key)) for key in ("checked_at", "expires_at"))
    _require(checked and expires and checked <= now < expires <= checked + timedelta(minutes=20))
    warnings, changes = snapshot.get("warnings"), snapshot.get("changes")
    _require(isinstance(warnings, list) and isinstance(changes, list))
    _require((snapshot["status"] == "active") == bool(warnings))
    _require(snapshot["status"] != "empty" or not changes)
    rows = []
    for entries, cancelled in ((warnings, False), (changes, True)):
        for row in entries:
            _require(isinstance(row, dict) and (row.get("message_type") == "cancel") == cancelled)
            provenance = row.get("cap_provenance")
            _require(isinstance(provenance, dict))
            missing = provenance.get("imputed_fields")
            _require(isinstance(missing, list) and provenance.get("has_imputed_fields") is bool(missing))
            _require(all(provenance.get(f"{name}_source") == (
                "default_unknown" if name in missing else "upstream_cap") for name in _CAP))
            rows.append(dict(row, missing_cap=missing))
    body = {"messages": rows, "zero": not rows, "attributions": snapshot.get("attributions")}
    updated = current_snapshot(body, checked, now, expires)
    # 原响应明确包含过期消息时，不能把已经过滤的空列表误写成 zeroResult。
    if not rows and snapshot["status"] == "ended":
        updated["status"] = "ended"
    return updated
