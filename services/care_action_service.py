# -*- coding: utf-8 -*-
"""Web 与小程序共用的照护行动写入规则。

本模块只在调用方已经持有账号 owner 锁时暂存 ORM 变更。事务提交、天气读取、
HTTP 响应和页面渲染继续由各自适配层负责。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from typing import Mapping

from core.action_codes import HELP_NOTE_OPTIONS, checked_answers
from core.db_models import DailyStatus, Debrief, Pair, UsageEvent
from core.extensions import db
from core.time_utils import utcnow


ACTION_SOURCES = frozenset({"web", "miniprogram"})
RELAY_STAGES = frozenset({"none", "caregiver", "backup", "community", "emergency"})
MAX_ELDER_ACTIONS = 20
MAX_ELDER_ACTION_LENGTH = 50
ABSENT = object()
WEB_ELDER_ACTION_LABELS = {
    "stay_cool": "优先留在凉爽的室内",
    "contact_now": "联系家人或邻里",
    "cooling_center": "提前确认能去哪里避暑",
    "stay_indoor": "避开最热的时段",
    "hydrate": "提前备好饮用水",
    "check_in": "约好今天的联系时间",
    "avoid_sun": "减少连续暴晒",
    "cooling": "准备遮阳降温物品",
    "watch_signs": "留意身体感受",
    "water": "按需备水和喝水",
    "ventilate": "先看天气再通风",
    "shade": "出门留意遮阳",
}
MINIPROGRAM_ELDER_ACTION_LABELS = {
    "drink_water": "少量多次喝水",
    "avoid_noon": "避开中午外出",
    "cool_rest": "到凉快处休息",
    "keep_warm": "及时添衣保暖",
    "avoid_fall": "减少湿滑路面外出",
    "safe_heating": "安全使用取暖设备",
    "check_weather": "出门前看天气",
    "carry_water": "随身带水",
    "contact_family": "和家人报个平安",
}
ELDER_ACTION_LABELS = {
    **WEB_ELDER_ACTION_LABELS,
    **MINIPROGRAM_ELDER_ACTION_LABELS,
}
KNOWN_ELDER_ACTION_IDS = frozenset(ELDER_ACTION_LABELS)
MINIPROGRAM_ELDER_ACTION_IDS = frozenset(MINIPROGRAM_ELDER_ACTION_LABELS)
RISK_LEVEL_ORDER = ("低风险", "中风险", "高风险", "极高")
_RISK_LEVEL_RANK = {
    level: rank for rank, level in enumerate(RISK_LEVEL_ORDER)
}


@dataclass(frozen=True)
class ActionMutation:
    """提交前冻结的响应与派生刷新所需标量。"""

    pair_id: int
    status_date: date
    community_code: str
    confirmed_at: datetime | None = None
    relay_stage: str | None = None
    debrief_id: int | None = None
    linked_pair_id: int | None = None


def is_effective_confirmation(status) -> bool:
    """只有确认时间和至少一项实际行动同时存在时才算有效确认。"""
    if status is None or not getattr(status, "confirmed_at", None):
        return False
    raw_count = getattr(status, "actions_done_count", 0)
    if isinstance(raw_count, bool):
        return False
    try:
        actions_done_count = int(raw_count or 0)
    except (TypeError, ValueError, OverflowError):
        return False
    return actions_done_count >= 1


def _require_active_pair(pair: Pair) -> None:
    if pair is None or pair.status != "active":
        raise ValueError("inactive_pair")


def _normalize_source(source: str) -> str:
    normalized = str(source or "").strip().lower()
    if normalized not in ACTION_SOURCES:
        raise ValueError("invalid_action_source")
    return normalized


def _stage_usage_event(*, pair: Pair, event_type: str, source: str, meta: Mapping, now):
    """在主事务内暂存最小匿名事件，不触发独立提交。"""
    event = UsageEvent(
        user_id=pair.caregiver_id,
        pair_id=None,
        member_id=None,
        event_type=event_type,
        meta_json=json.dumps(
            dict(meta),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ),
        source=_normalize_source(source),
        created_at=now,
    )
    db.session.add(event)
    return event


def get_or_create_daily_status(
    pair: Pair,
    status_date: date,
    risk_level=None,
    *,
    risk_level_factory=None,
    now=None,
) -> DailyStatus:
    """按照护关系和本地日期取得状态，并保存当日已观察风险峰值。"""
    _require_active_pair(pair)
    record = DailyStatus.query.filter_by(
        pair_id=pair.id,
        status_date=status_date,
    ).first()
    resolved_risk = risk_level
    if resolved_risk is None and callable(risk_level_factory):
        resolved_risk = risk_level_factory()
    if resolved_risk not in _RISK_LEVEL_RANK:
        resolved_risk = None

    if record is None:
        timestamp = now or utcnow()
        record = DailyStatus(
            pair_id=pair.id,
            status_date=status_date,
            community_code=pair.community_code,
            risk_level=resolved_risk,
            created_at=timestamp,
            updated_at=timestamp,
        )
        db.session.add(record)
        db.session.flush()
    else:
        # 聚合键始终跟随 Pair，避免不同客户端写出两套社区口径。
        record.community_code = pair.community_code
        current_rank = _RISK_LEVEL_RANK.get(record.risk_level, -1)
        next_rank = _RISK_LEVEL_RANK.get(resolved_risk, -1)
        # risk_level 的持久化语义是“当日峰值”；只接受调用方核验过的新鲜真实快照。
        if next_rank > current_rank:
            record.risk_level = resolved_risk
    return record


def stage_confirm_action(
    pair: Pair,
    status: DailyStatus,
    *,
    actions_done_count: int,
    source: str,
    elder_actions=ABSENT,
    now=None,
) -> ActionMutation:
    """暂存今日确认；具体自护项使用独立字段，避免覆盖照护端行动。"""
    _require_active_pair(pair)
    normalized_source = _normalize_source(source)
    if (
        not isinstance(actions_done_count, int)
        or isinstance(actions_done_count, bool)
        or actions_done_count < 0
    ):
        raise ValueError("invalid_actions_done_count")
    if actions_done_count == 0:
        # confirmed_at 是行动确认口径，不能由空清单激活。
        raise ValueError("actions_required")

    normalized_elder_actions = ABSENT
    if elder_actions is not ABSENT:
        if not isinstance(elder_actions, (list, tuple)):
            raise ValueError("invalid_elder_actions")
        if len(elder_actions) > MAX_ELDER_ACTIONS:
            raise ValueError("invalid_elder_actions")
        normalized_elder_actions = []
        seen_elder_actions = set()
        for item in elder_actions:
            if not isinstance(item, str):
                raise ValueError("invalid_elder_actions")
            normalized_item = item.strip()
            if not normalized_item or len(normalized_item) > MAX_ELDER_ACTION_LENGTH:
                raise ValueError("invalid_elder_actions")
            if normalized_item not in KNOWN_ELDER_ACTION_IDS:
                raise ValueError("unknown_elder_action")
            if normalized_item in seen_elder_actions:
                raise ValueError("duplicate_elder_action")
            seen_elder_actions.add(normalized_item)
            normalized_elder_actions.append(normalized_item)
        if actions_done_count != len(normalized_elder_actions):
            raise ValueError("elder_action_count_mismatch")

    timestamp = now or utcnow()
    status.confirmed_at = timestamp
    status.actions_done_count = actions_done_count
    if normalized_elder_actions is not ABSENT:
        status.elder_actions = json.dumps(
            normalized_elder_actions,
            ensure_ascii=False,
        )
    status.community_code = pair.community_code
    status.updated_at = timestamp
    pair.last_active_at = timestamp
    if actions_done_count >= 1:
        _stage_usage_event(
            pair=pair,
            event_type="checkin_confirmed",
            source=normalized_source,
            meta={"actions_done_count": min(actions_done_count, 1000)},
            now=timestamp,
        )
    return ActionMutation(
        pair_id=int(pair.id),
        status_date=status.status_date,
        community_code=str(pair.community_code),
        confirmed_at=timestamp,
    )


def stage_help_action(
    pair: Pair,
    status: DailyStatus,
    *,
    source: str,
    note=None,
    note_provided=False,
    now=None,
) -> ActionMutation:
    """暂存求助和匿名事件；空请求不会清除已有照护备注。"""
    _require_active_pair(pair)
    normalized_source = _normalize_source(source)
    if note_provided and note != "" and note not in HELP_NOTE_OPTIONS:
        raise ValueError("invalid_note")
    timestamp = now or utcnow()
    first_help_request = not bool(status.help_flag)
    status.help_flag = True
    if status.relay_stage in (None, "", "none"):
        status.relay_stage = "caregiver"
    if note_provided and note:
        status.caregiver_note = note
    status.community_code = pair.community_code
    status.updated_at = timestamp
    pair.last_active_at = timestamp
    safe_relay_stage = (
        status.relay_stage if status.relay_stage in RELAY_STAGES else "caregiver"
    )
    if first_help_request:
        _stage_usage_event(
            pair=pair,
            event_type="help_flagged",
            source=normalized_source,
            meta={"relay_stage": safe_relay_stage},
            now=timestamp,
        )
    return ActionMutation(
        pair_id=int(pair.id),
        status_date=status.status_date,
        community_code=str(pair.community_code),
        relay_stage=safe_relay_stage,
    )


def stage_debrief_action(
    pair: Pair,
    status: DailyStatus,
    *,
    answers: Mapping[str, str],
    difficulty: str,
    opt_in: bool,
    source: str,
    now=None,
) -> ActionMutation:
    """暂存当日复盘、展示关联与匿名反馈事件。"""
    _require_active_pair(pair)
    normalized_source = _normalize_source(source)
    if not isinstance(opt_in, bool):
        raise ValueError("invalid_debrief_optin")
    if (set(answers) - {"question_1", "question_2", "question_3"}
            or checked_answers({**answers, "difficulty": difficulty}) is None):
        raise ValueError("invalid_debrief_option")
    timestamp = now or utcnow()
    record = Debrief.query.filter_by(
        owner_user_id=pair.caregiver_id,
        origin_pair_id=pair.id,
        date=status.status_date,
    ).order_by(Debrief.id.desc()).first()
    if record is None:
        record = Debrief(
            owner_user_id=pair.caregiver_id,
            origin_pair_id=pair.id,
            pair_id=pair.id if opt_in else None,
            date=status.status_date,
            community_code=pair.community_code,
            created_at=timestamp,
        )
        db.session.add(record)

    record.owner_user_id = pair.caregiver_id
    record.origin_pair_id = pair.id
    record.community_code = pair.community_code
    record.pair_id = pair.id if opt_in else None
    record.question_1 = str(answers.get("question_1") or "")
    record.question_2 = str(answers.get("question_2") or "")
    record.question_3 = str(answers.get("question_3") or "")
    record.difficulty = str(difficulty or "")
    status.debrief_optin = opt_in
    status.community_code = pair.community_code
    status.updated_at = timestamp
    pair.last_active_at = timestamp
    _stage_usage_event(
        pair=pair,
        event_type="feedback_submitted",
        source=normalized_source,
        meta={
            "difficulty_len": min(len(record.difficulty), 300),
            "optin": opt_in,
        },
        now=timestamp,
    )
    db.session.flush()
    return ActionMutation(
        pair_id=int(pair.id),
        status_date=status.status_date,
        community_code=str(pair.community_code),
        debrief_id=int(record.id),
        linked_pair_id=int(record.pair_id) if record.pair_id is not None else None,
    )
