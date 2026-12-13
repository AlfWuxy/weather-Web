# -*- coding: utf-8 -*-
"""Append-only 老人行动链（ActionEvent）。"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import statistics
from collections import defaultdict
from datetime import date, timedelta

from flask import current_app, has_app_context, jsonify
from sqlalchemy import func

from core.action_codes import ACTION_CODES
from core.db_models import ActionEvent, DailyStatus, Pair, User
from core.extensions import db
from core.time_utils import ensure_utc_aware, today_local, utcnow
from utils.parsers import safe_json_loads

logger = logging.getLogger(__name__)

STAGES = (
    'delivered',
    'seen',
    'understood',
    'action_selected',
    'self_reported',
    'help_requested',
    'help_acknowledged',
    'caregiver_verified',
    'closed',
)

ALLOWED_ACTORS = {
    'delivered': frozenset({'system', 'caregiver'}),
    'seen': frozenset({'system'}),
    'understood': frozenset({'elder'}),
    'action_selected': frozenset({'elder'}),
    'self_reported': frozenset({'elder'}),
    'help_requested': frozenset({'elder'}),
    'help_acknowledged': frozenset({'caregiver', 'community'}),
    'caregiver_verified': frozenset({'caregiver'}),
    'closed': frozenset({'caregiver', 'community'}),
}

ALLOWED_CHANNELS = frozenset({
    'web_shortcode',
    'web_token',
    'elder_mode',
    'miniprogram',
    'wxpusher',
    'manual',
})

# 需要当日已存在的前驱 stage；None 表示允许无前驱。
REQUIRED_PREDECESSORS = {
    'delivered': None,
    'seen': None,
    'understood': frozenset({'seen'}),
    'action_selected': frozenset({'seen', 'understood'}),
    'self_reported': frozenset({'seen', 'understood', 'action_selected'}),
    'help_requested': frozenset({'seen', 'understood', 'action_selected'}),
    'help_acknowledged': frozenset({'help_requested'}),
    'caregiver_verified': frozenset({
        'delivered',
        'seen',
        'understood',
        'action_selected',
        'self_reported',
        'help_requested',
        'help_acknowledged',
        'caregiver_verified',
    }),
    'closed': frozenset({'caregiver_verified', 'help_acknowledged'}),
}

META_WHITELIST = frozenset({
    'teachback_action_id',
    'verified_without_self_report',
    'misclick_suspect',
})

# rest 为既有自报值，undecided 仅表示尚未选定。
_ACTION_IDS = ACTION_CODES | {'rest', 'undecided'}
_SCRIPT_VERSIONS = frozenset({'v1', 'v2', 'alert-v1'})

IDEMPOTENCY_WINDOW = timedelta(seconds=60)
MISCLICK_WINDOW = timedelta(seconds=60)

FUNNEL_PRIMARY_STAGES = (
    'delivered',
    'seen',
    'understood',
    'action_selected',
    'self_reported',
    'caregiver_verified',
)
FUNNEL_HELP_STAGES = (
    'help_requested',
    'help_acknowledged',
    'closed',
)

LIMITATION_SENTENCE = '不代表老人安全或健康改善；未点击不等于未理解'


class InvalidTransition(Exception):
    """非法行动链转移。"""

    def __init__(self, from_stage, to_stage):
        self.from_stage = from_stage
        self.to_stage = to_stage
        super().__init__(f'invalid_transition:{from_stage}->{to_stage}')

    def to_response(self):
        return jsonify({
            'error': 'invalid_transition',
            'from': self.from_stage,
            'to': self.to_stage,
        }), 400


def _local_date_from(now):
    if now is None:
        return today_local()
    aware = ensure_utc_aware(now)
    if aware is None:
        return today_local()
    if has_app_context():
        from core.time_utils import utc_to_local_date
        local_date = utc_to_local_date(aware)
        return local_date or today_local()
    return aware.date()


def _sanitize_meta(meta):
    if not meta:
        return {}
    if not isinstance(meta, dict):
        return {}
    cleaned = {}
    action = meta.get('teachback_action_id')
    if isinstance(action, str) and action in _ACTION_IDS:
        cleaned['teachback_action_id'] = action
    for key in ('verified_without_self_report', 'misclick_suspect'):
        if type(meta.get(key)) is bool:
            cleaned[key] = meta[key]
    return cleaned


def _event_meta(event):
    return safe_json_loads(event.meta_json, {}) if event and event.meta_json else {}


# 求助只在原业务日内分轮。独立保留当天其他行动，不用早先确认替本轮结案。
_RESPONSES = frozenset({'help_acknowledged', 'caregiver_verified', 'closed'})
_ROUND_STAGES = _RESPONSES | {'help_requested'}


class _Day:
    """按 (created_at, id) 读取当天事件。新请求替换该日的上轮求助状态。"""

    def __init__(self):
        self.present = set()
        self.request = None
        self.attempts = 0
        self.latest = None
        self.responses = {}

    def add(self, event):
        self.latest = event
        if event.stage == 'help_requested':
            self.request = event
            self.attempts += 1
            self.responses.clear()
            self.present.difference_update(_RESPONSES)
        elif event.stage in _RESPONSES:
            if 'closed' in self.responses:
                return
            if event.stage == 'help_acknowledged' and not self.request:
                return
            if event.stage == 'closed':
                required = 'help_acknowledged' if self.request else 'caregiver_verified'
                if required not in self.responses:
                    return
            self.responses.setdefault(event.stage, event)
        self.present.add(event.stage)

    @property
    def open(self):
        return bool(self.request and 'closed' not in self.present)


def _timelines(pair_ids, through, *, since=None, help_only=True):
    if not pair_ids:
        return {}
    query = db.session.query(
        ActionEvent.id, ActionEvent.pair_id, ActionEvent.local_date,
        ActionEvent.stage, ActionEvent.created_at,
    ).filter(ActionEvent.pair_id.in_(pair_ids), ActionEvent.local_date <= through)
    if since is not None:
        query = query.filter(ActionEvent.local_date >= since)
    if help_only:
        query = query.filter(ActionEvent.stage.in_(_ROUND_STAGES))
    days = defaultdict(_Day)
    for event in query.order_by(ActionEvent.local_date, ActionEvent.created_at, ActionEvent.id):
        days[event.pair_id, event.local_date].add(event)
    return dict(days)


def _day(pair_id, local_date):
    return _timelines([pair_id], local_date, since=local_date, help_only=False).get(
        (pair_id, local_date), _Day()
    )


def _round_ref(request, *, purpose='help'):
    if not request or not has_app_context():
        return None
    secret = current_app.secret_key
    if isinstance(secret, str):
        secret = secret.encode('utf-8')
    if not isinstance(secret, bytes) or not secret:
        return None
    stamp = ensure_utc_aware(request.created_at).isoformat()
    message = f'{purpose}-round-v1/{request.pair_id}/{request.local_date.isoformat()}/{request.id}/{stamp}'
    return hmac.new(secret, message.encode('ascii'), hashlib.sha256).hexdigest()[:32]


def help_round_ref(pair, local_date=None):
    """返回指定业务日最后一次求助的标识。已结案保留，以便核对轮询回复。"""
    if pair is None or not pair.is_active:
        return None
    return _round_ref(_day(pair.id, local_date or today_local()).request)


def pending_help(pair):
    """仅供已核验权限的入口。逐业务日列出有事件依据的未结求助，先列历史日。"""
    if pair is None or not pair.is_active:
        return []
    items = []
    days = _timelines([pair.id], today_local())
    if not any(day.open for day in days.values()):
        return []
    # 变更地点不转移历史日报。家属仍可处理，但不要假设新社区能看见旧归属下的求助。
    listed = {row[0] for row in db.session.query(DailyStatus.status_date).filter(
        DailyStatus.pair_id == pair.id, DailyStatus.community_code == pair.community_code,
        DailyStatus.help_flag.is_(True),
    )}
    for (_, business_day), day in days.items():
        ref = _round_ref(day.request)
        if day.open and ref:
            items.append({
                'date': business_day.isoformat(), 'ref': ref, 'help_requested': True,
                'help_acknowledged': 'help_acknowledged' in day.present,
                'caregiver_verified': 'caregiver_verified' in day.present,
                'closed': False,
            })
            if not pair.community_code or business_day not in listed:
                items[-1]['community_review'] = True
    return items


def unverified_help_days(pair):
    """旧状态显示未结但没有对应求助事件。只能提示人工核对，不能用于确认和关单。"""
    if pair is None or not pair.is_active:
        return []
    registered = db.session.query(ActionEvent.id).filter(
        ActionEvent.pair_id == DailyStatus.pair_id,
        ActionEvent.local_date == DailyStatus.status_date,
        ActionEvent.stage == 'help_requested',
    ).exists()
    dates = db.session.query(DailyStatus.status_date).filter(
        DailyStatus.pair_id == pair.id, DailyStatus.status_date <= today_local(),
        DailyStatus.help_flag.is_(True), DailyStatus.closed_at.is_(None), ~registered,
    ).order_by(DailyStatus.status_date)
    return [row[0] for row in dates]


def _lock_pair(pair, stage):
    """同一照护关系先排队，再读取最新一轮，避免并发重放旧确认。"""
    connection = db.session.connection()
    if connection.dialect.name == 'sqlite':
        # SQLite 不支持行锁。仅在驱动尚未开启事务时，先取得写入权。
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql('BEGIN IMMEDIATE')
    found = db.session.query(Pair.id).filter_by(
        id=pair.id, caregiver_id=pair.caregiver_id, member_id=pair.member_id, status='active',
    ).with_for_update().first()
    if not found:
        raise InvalidTransition(None, stage)


def _business_day(pair, stage, today, help_ref, expected_day):
    """业务日只从有效请求反查。expected_day 只能验证，不能指定任意日期。"""
    business_day = today
    if expected_day is not None and type(expected_day) is not date:
        raise InvalidTransition(None, stage)
    if help_ref is not None:
        if stage not in _RESPONSES or type(help_ref) is not str:
            raise InvalidTransition(None, stage)
        if help_ref == '' and expected_day is not None:
            # 新界面明确表示当时没有求助。期间有新请求则必须重新查看。
            if _day(pair.id, today).request:
                raise InvalidTransition(None, stage)
        else:
            if len(help_ref) != 32 or not help_ref.isascii():
                raise InvalidTransition(None, stage)
            days = _timelines([pair.id], today, since=expected_day)
            for (_, business_day), state in days.items():
                ref = _round_ref(state.request)
                if ref and hmac.compare_digest(ref, help_ref):
                    break
            else:
                raise InvalidTransition(None, stage)
    if expected_day is not None and expected_day != business_day:
        raise InvalidTransition(None, stage)
    return business_day


def help_status_index(statuses):
    """批量核对旧日状态。只有旧日报而无求助事件时保留原标志，不生成可提交的引用。"""
    candidates = [s for s in statuses if s.help_flag]
    if not candidates:
        return {}
    return _timelines({s.pair_id for s in candidates}, max(s.status_date for s in candidates),
                      since=min(s.status_date for s in candidates))


def is_open_help(status, index):
    if not status.help_flag:
        return False
    day = index.get((status.pair_id, status.status_date))
    if day and day.request:
        return day.open
    return not getattr(status, 'closed_at', None)


def help_notification_hash(status, index):
    """通知去重单独使用一个标识，不向通知传递可用于确认的轮次引用。"""
    day = index.get((status.pair_id, status.status_date))
    return _round_ref(day.request, purpose='notification') if day and day.request else None


def _latest_stage(pair_id, local_date):
    event = ActionEvent.query.filter_by(
        pair_id=pair_id,
        local_date=local_date,
    ).order_by(ActionEvent.created_at.desc(), ActionEvent.id.desc()).first()
    return event.stage if event else None


def _get_or_create_daily_status(pair, local_date):
    status = DailyStatus.query.filter_by(pair_id=pair.id, status_date=local_date).first()
    if status:
        return status
    status = DailyStatus(
        pair_id=pair.id,
        status_date=local_date,
        community_code=pair.community_code,
        help_flag=False,
        actions_done_count=0,
        relay_stage='none',
    )
    db.session.add(status)
    return status


def _apply_daily_status(pair, status, stage, action_id, now):
    if stage == 'understood' and not status.understood_at:
        status.understood_at = now
    if stage == 'self_reported':
        if not status.confirmed_at:
            status.confirmed_at = now
        if action_id and action_id != 'undecided':
            done_ids = {
                row[0]
                for row in db.session.query(ActionEvent.action_id).filter(
                    ActionEvent.pair_id == pair.id,
                    ActionEvent.local_date == status.status_date,
                    ActionEvent.stage == 'self_reported',
                    ActionEvent.action_id.isnot(None),
                    ActionEvent.action_id != 'undecided',
                ).all()
            }
            done_ids.add(action_id)
            status.actions_done_count = len(done_ids)
    if stage == 'help_requested':
        previously_closed = bool(status.closed_at)
        status.help_flag = True
        status.help_acknowledged_at = status.verified_at = status.closed_at = None
        if previously_closed or not status.relay_stage or status.relay_stage == 'none':
            status.relay_stage = 'caregiver'
    if stage == 'help_acknowledged' and not status.help_acknowledged_at:
        status.help_acknowledged_at = now
    if stage == 'caregiver_verified' and not status.verified_at:
        status.verified_at = now
    if stage == 'closed' and not status.closed_at:
        status.closed_at = now


def _find_idempotent(pair_id, local_date, stage, actor_role, action_id, now):
    window_start = now - IDEMPOTENCY_WINDOW
    query = ActionEvent.query.filter(
        ActionEvent.pair_id == pair_id,
        ActionEvent.local_date == local_date,
        ActionEvent.stage == stage,
        ActionEvent.actor_role == actor_role,
        ActionEvent.created_at >= window_start,
        ActionEvent.created_at <= now,
    )
    if action_id:
        query = query.filter(ActionEvent.action_id == action_id)
    else:
        query = query.filter(ActionEvent.action_id.is_(None))
    return query.order_by(ActionEvent.created_at.desc(), ActionEvent.id.desc()).first()


def lock_checkin_pair(pair):
    """先等候同一绑定的写入，再读取最新地点与短码。仅用于网页行动确认。"""
    _lock_pair(pair, 'self_reported')
    db.session.refresh(pair)


def record_checkin_items(pair, channel, codes, day, now):
    """一次勾选使用同一业务日和提交。任意一项失败时，不留下半份确认。"""
    try:
        record_event(pair, 'seen', 'system', channel, now=now, expected_day=day, _checklist=True)
        for code in codes or [None]:
            record_event(pair, 'self_reported', 'elder', channel, action_id=code, now=now,
                         expected_day=day, _checklist=True)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise


def record_page_help(pair, channel, *, now=None):
    """入口校验绑定后调用。页面访问和求助共用行锁、业务时刻与一次提交。"""
    return record_event(pair, 'help_requested', 'elder', channel, now=now, _page_help=True)


def record_event(
    pair,
    stage,
    actor_role,
    channel,
    *,
    action_id=None,
    script_version=None,
    alert_id=None,
    delivery_id=None,
    meta=None,
    now=None,
    help_ref=None,
    expected_day=None,
    _page_help=False,
    _checklist=False,
):
    """写入一条行动事件。非法转移抛出 InvalidTransition，不落库。"""
    if pair is None:
        raise InvalidTransition(None, stage)
    stage = str(stage or '').strip()
    actor_role = str(actor_role or '').strip()
    channel = str(channel or '').strip()
    if stage not in ALLOWED_ACTORS:
        raise InvalidTransition(None, stage)
    if actor_role not in ALLOWED_ACTORS[stage]:
        raise InvalidTransition(_latest_stage(pair.id, _local_date_from(now)), stage)
    if channel not in ALLOWED_CHANNELS:
        raise InvalidTransition(_latest_stage(pair.id, _local_date_from(now)), stage)

    if action_id is not None and (
        type(action_id) is not str or action_id not in _ACTION_IDS
        or stage not in {'self_reported', 'action_selected'}
    ):
        raise InvalidTransition(None, stage)
    if script_version is not None and (
        type(script_version) is not str or script_version not in _SCRIPT_VERSIONS
    ):
        raise InvalidTransition(None, stage)
    if isinstance(meta, dict) and 'teachback_action_id' in meta and (
        stage != 'action_selected' or not action_id or meta['teachback_action_id'] != action_id
    ):
        raise InvalidTransition(None, stage)
    if _checklist and (stage not in {'self_reported', 'seen'} or channel not in {'web_token', 'web_shortcode'}):
        raise InvalidTransition(None, stage)
    if _page_help and (stage != 'help_requested' or channel not in {'elder_mode', 'web_shortcode', 'web_token'}):
        raise InvalidTransition(None, stage)
    if stage in _ROUND_STAGES:
        _lock_pair(pair, stage)
    now = ensure_utc_aware(now) or utcnow()
    local_date = _business_day(pair, stage, _local_date_from(now), help_ref, expected_day)

    day = _day(pair.id, local_date)
    present = day.present
    previous = day.latest.stage if day.latest else None
    if stage in _ROUND_STAGES and day.latest and ensure_utc_aware(day.latest.created_at) > now:
        raise InvalidTransition(previous, stage)
    if stage in _RESPONSES and day.attempts > 1 and not help_ref:
        # 旧端没有标识，只接受今天的首轮。防止旧标签页确认后来的求助。
        raise InvalidTransition(previous, stage)
    required = REQUIRED_PREDECESSORS[stage]
    if _page_help and 'seen' not in present:
        # 跨夜的已授权页面可能没有当天访问。这里只记入口访问，不补记理解、确认或照护结果。
        db.session.add(ActionEvent(pair_id=pair.id, stage='seen', actor_role='system',
                                   channel=channel, local_date=local_date, created_at=now))
        db.session.flush()
        present.add('seen')
    if stage == 'closed':
        if day.request:
            required = {'help_acknowledged'}
        elif db.session.query(DailyStatus.id).filter_by(
            pair_id=pair.id, status_date=local_date, help_flag=True, closed_at=None,
        ).first():
            # 旧记录没有可追溯的求助事件。普通核验不能把它当成本次求助直接关单。
            raise InvalidTransition(previous, stage)
    if required is not None and present.isdisjoint(required):
        raise InvalidTransition(previous, stage)

    existing = _find_idempotent(pair.id, local_date, stage, actor_role, action_id, now)
    if day.request and stage in _ROUND_STAGES:
        if stage == 'help_requested':
            # 快速连按只记一次。但已有回应时即便在一分钟内也接受新求助。
            if day.responses or (existing and existing.id != day.request.id):
                existing = None
        elif existing:
            previous_key = (ensure_utc_aware(existing.created_at), existing.id)
            request_key = (ensure_utc_aware(day.request.created_at), day.request.id)
            if stage not in day.responses or previous_key < request_key:
                existing = None
        if 'closed' in present and stage in _RESPONSES and (stage != 'closed' or not existing):
            raise InvalidTransition(previous, stage)
    if existing:
        existing.was_created = False
        if stage in _ROUND_STAGES:
            db.session.commit()
        return existing

    cleaned = _sanitize_meta(meta)
    if stage == 'caregiver_verified' and 'self_reported' not in present:
        cleaned['verified_without_self_report'] = True
    if stage in {'understood', 'self_reported'}:
        recent_help = ActionEvent.query.filter(
            ActionEvent.pair_id == pair.id,
            ActionEvent.local_date == local_date,
            ActionEvent.stage == 'help_requested',
            ActionEvent.created_at >= now - MISCLICK_WINDOW,
        ).first()
        if recent_help:
            cleaned['misclick_suspect'] = True
    if stage == 'action_selected' and action_id and 'teachback_action_id' not in cleaned:
        cleaned['teachback_action_id'] = action_id

    event = ActionEvent(
        pair_id=pair.id,
        local_date=local_date,
        stage=stage,
        actor_role=actor_role,
        channel=channel,
        script_version=script_version,
        action_id=action_id,
        alert_id=alert_id,
        delivery_id=delivery_id,
        meta_json=json.dumps(cleaned, ensure_ascii=False) if cleaned else None,
        created_at=now,
    )
    db.session.add(event)
    status = _get_or_create_daily_status(pair, local_date)
    if day.request and stage in _RESPONSES:
        # 仅在授权回复时同步本轮字段。早期版本留下的旧确认不得阻止本轮写入真实时刻。
        status.help_flag = True
        for response, field in (
            ('help_acknowledged', 'help_acknowledged_at'),
            ('caregiver_verified', 'verified_at'),
            ('closed', 'closed_at'),
        ):
            stamp = day.responses.get(response)
            setattr(status, field, stamp.created_at if stamp else None)
    _apply_daily_status(pair, status, stage, action_id, now)
    pair.last_active_at = now
    db.session.flush()
    if stage in _ROUND_STAGES:
        # 轮次事件只追加。分离本次回执，避免稍后的幂等重放覆盖先前回执上的 was_created。
        db.session.expunge(event)
    if not _checklist:
        db.session.commit()
    event.was_created = True
    return event


def _flags(present):
    state = {stage: stage in present for stage in STAGES}
    state['unknown'] = not bool(present)
    return state


def read_help_day(pair, day, *, event=None):
    """从同一次事件查询取得状态和轮次。首次回执只接受本次写入的那一轮。"""
    if pair is None or not pair.is_active:
        return None
    history = _day(pair.id, day)
    ref = _round_ref(history.request)
    if history.request is not None and not ref:
        return None
    if event is not None and (
        not ref or getattr(event, 'stage', None) != 'help_requested'
        or getattr(event, 'pair_id', None) != pair.id or getattr(event, 'local_date', None) != day
        or getattr(event, 'id', None) != history.request.id
    ):
        return None
    return _flags(history.present), ref


def today_state(pair, local_date=None):
    """普通动作按日统计。求助和核对、结案仅看最近一轮。"""
    return _flags(_day(pair.id, local_date or today_local()).present if pair is not None else set())


def is_test_pair(pair, caregiver=None):
    if pair is None:
        return False
    if getattr(pair, 'is_test', False):
        return True
    if any((getattr(pair, key, None) or '').strip().lower().startswith('qa_')
           for key in ('elder_code', 'community_code', 'location_query')):
        return True
    user = caregiver
    if user is None and getattr(pair, 'caregiver_id', None):
        user = db.session.get(User, pair.caregiver_id)
    username = (getattr(user, 'username', None) or '').strip().lower()
    return username.startswith('qa_')


def _active_pair_query(include_test=False):
    query = Pair.query.filter(Pair.status == 'active')
    if include_test:
        return query
    query = query.join(User, User.id == Pair.caregiver_id).filter(Pair.is_test.is_(False))
    for field in (Pair.elder_code, Pair.community_code, Pair.location_query, User.username):
        code = func.lower(func.trim(func.coalesce(field, '')))
        query = query.filter(~code.like('qa\\_%', escape='\\'))
    return query


def active_analysis_pair_ids(include_test=False, *, community_codes=None):
    query = _active_pair_query(include_test)
    if community_codes is not None:
        query = query.filter(Pair.community_code.in_(community_codes))
    return {row[0] for row in query.with_entities(Pair.id).all()}


def pair_hash(pair_id):
    secret = ''
    if has_app_context():
        secret = current_app.config.get('SECRET_KEY') or ''
    payload = f'{secret}{pair_id}'.encode('utf-8')
    return hashlib.sha256(payload).hexdigest()[:12]


def _minutes_between(start, end):
    start = ensure_utc_aware(start)
    end = ensure_utc_aware(end)
    if not start or not end or end < start:
        return None
    return (end - start).total_seconds() / 60.0


def _median(values):
    cleaned = [value for value in values if value is not None]
    if not cleaned:
        return None
    return round(statistics.median(cleaned), 2)


def _first_event_times(events, stage):
    times = {}
    for event in events:
        if event.stage != stage:
            continue
        created = ensure_utc_aware(event.created_at)
        current = times.get(event.pair_id)
        if current is None or (created and created < current):
            times[event.pair_id] = created
    return times


def funnel(date_from, date_to, include_test=False):
    """按阶段去重 pair 数。分母 = 当前 active pairs。"""
    pair_ids = active_analysis_pair_ids(include_test=include_test)
    denominator = len(pair_ids)
    events = []
    if pair_ids:
        events = ActionEvent.query.filter(
            ActionEvent.pair_id.in_(pair_ids),
            ActionEvent.local_date >= date_from,
            ActionEvent.local_date <= date_to,
        ).order_by(ActionEvent.created_at, ActionEvent.id).all()

    pairs_by_stage = defaultdict(set)
    misclick_count = 0
    verified_without_self_report_pairs = set()
    complete_events = 0
    for event in events:
        pairs_by_stage[event.stage].add(event.pair_id)
        payload = _event_meta(event)
        if payload.get('misclick_suspect'):
            misclick_count += 1
        if event.stage == 'caregiver_verified' and payload.get('verified_without_self_report'):
            verified_without_self_report_pairs.add(event.pair_id)
        channel_ok = bool((event.channel or '').strip())
        script_ok = True
        if event.stage in {'delivered', 'seen'}:
            script_ok = bool((event.script_version or '').strip())
        if channel_ok and script_ok:
            complete_events += 1

    touched = set()
    for stage_pairs in pairs_by_stage.values():
        touched |= set(stage_pairs)
    unknown_count = len(pair_ids - touched)

    # 跨日回复归入请求日。每户首次完整配对的耗时进中位数，不能跨轮拼接。
    days = defaultdict(_Day)
    help_to_ack = {}
    to_closed = {}
    for event in events:
        if event.stage not in _ROUND_STAGES:
            continue
        day = days[event.pair_id, event.local_date]
        day.add(event)
        if day.responses.get(event.stage) is not event:
            continue
        if event.stage == 'help_acknowledged':
            start = day.request.created_at
            help_to_ack.setdefault(event.pair_id, _minutes_between(start, event.created_at))
        elif event.stage == 'closed':
            start = day.responses['help_acknowledged' if day.request else 'caregiver_verified'].created_at
            to_closed.setdefault(event.pair_id, _minutes_between(start, event.created_at))
    open_help_count = len({pair_id for (pair_id, _), day in days.items() if day.open})

    seen_times = _first_event_times(events, 'seen')
    self_times = _first_event_times(events, 'self_reported')
    seen_to_self = [
        _minutes_between(seen_times[pair_id], self_times[pair_id])
        for pair_id in seen_times.keys() & self_times.keys()
    ]

    def _stage_row(stage):
        count = len(pairs_by_stage.get(stage, set()))
        rate = round(count / denominator, 4) if denominator else 0.0
        return {
            'stage': stage,
            'pairs': count,
            'denominator': denominator,
            'rate': rate,
        }

    event_total = len(events)
    completeness = round(complete_events / event_total, 4) if event_total else 0.0

    return {
        'date_from': date_from,
        'date_to': date_to,
        'denominator': denominator,
        'unknown_count': unknown_count,
        'stages': {stage: _stage_row(stage) for stage in STAGES},
        'primary': [_stage_row(stage) for stage in FUNNEL_PRIMARY_STAGES],
        'help': [_stage_row(stage) for stage in FUNNEL_HELP_STAGES],
        'median_seen_to_self_reported_minutes': _median(seen_to_self),
        'median_help_requested_to_ack_minutes': _median(help_to_ack.values()),
        'median_to_closed_minutes': _median(to_closed.values()),
        'open_help_count': open_help_count,
        'misclick_count': misclick_count,
        'verified_without_self_report_count': len(verified_without_self_report_pairs),
        'event_source_completeness': completeness,
        'event_count': event_total,
    }


def fill_community_daily_action_columns(record, active_pair_ids, status_date, statuses, *, help_index=None):
    """写入 CommunityDaily 新增行动链指标；confirm_rate = self_report_rate。"""
    total = len(active_pair_ids)
    understood = sum(1 for status in statuses if getattr(status, 'understood_at', None))
    self_report = sum(1 for status in statuses if status.confirmed_at)
    if help_index is None:
        help_index = help_status_index(statuses)
    verified = 0
    for status in statuses:
        day = help_index.get((status.pair_id, status_date))
        if day and day.request:
            verified += 'caregiver_verified' in day.present
        elif getattr(status, 'verified_at', None):
            verified += 1
    open_help = sum(1 for status in statuses if is_open_help(status, help_index))
    touched_ids = set()
    if active_pair_ids:
        touched_ids = {
            row[0]
            for row in db.session.query(ActionEvent.pair_id).filter(
                ActionEvent.pair_id.in_(active_pair_ids),
                ActionEvent.local_date == status_date,
            ).distinct()
        }
    unknown = max(total - len(touched_ids), 0)
    self_report_rate = round((self_report / total), 4) if total else 0.0
    record.understood_rate = round((understood / total), 4) if total else 0.0
    record.self_report_rate = self_report_rate
    record.verified_rate = round((verified / total), 4) if total else 0.0
    record.open_help_count = open_help
    record.unknown_count = unknown
    record.confirm_rate = self_report_rate
    return record


def record_seen(pair, channel, *, now=None):
    """页面渲染成功时写入 seen；失败不阻断页面。"""
    if pair is None:
        return None
    try:
        return record_event(pair, 'seen', 'system', channel, now=now)
    except InvalidTransition:
        return None
    except Exception:
        logger.debug('record seen failed', exc_info=True)
        db.session.rollback()
        return None
