# -*- coding: utf-8 -*-
"""避暑地点的核实与反馈。"""
from __future__ import annotations

import hmac
import json
from datetime import timedelta
from types import SimpleNamespace

from flask import current_app
from sqlalchemy import func

from core.db_models import CoolingFeedback, CoolingResource, Pair, User
from core.extensions import db
from core.guest import is_guest_user
from core.security import hash_short_code
from core.time_utils import ensure_utc_aware, utc_to_local_date, utcnow
from services.user._common import CARE_ROLES

AMENITY_KEYS = ('ac', 'water', 'seats', 'toilet', 'step_free', 'shade')
FEEDBACK_LABELS = {
    'reachable': '能到达',
    'need_ride': '需要接送',
    'closed': '去时没开门',
    'not_found': '没找到这个地方',
}
FEEDBACK_CODES = frozenset(FEEDBACK_LABELS)
FEEDBACK_CHANNELS = frozenset({'web', 'web_caregiver', 'web_shortcode'})
VERIFY_METHODS = frozenset({'phone', 'onsite', 'official_doc'})
OPEN_DURING_ALERT_CODES = frozenset({'yes', 'no', 'unknown', 'conditional'})
ALERT_OPEN_NOTE_CODES = frozenset({
    'same_hours',
    'extended',
    'closed_on_alert',
    'staff_dependent',
})
TRANSPORT_CODES = frozenset({'walkable', 'bus', 'ride_needed', 'unknown'})
VERIFY_ROLES = frozenset({'student', 'community', 'admin'})
STATUS_ORDER = {
    'verified': 0,
    'stale': 1,
    'closed_reported': 2,
    'unverified': 3,
}
STALE_AFTER = timedelta(days=30)
VIABLE_OPEN_CODES = frozenset({'yes', 'conditional'})

METHOD_LABELS = {
    'phone': '电话',
    'onsite': '现场',
    'official_doc': '官方文件',
}
TRANSPORT_LABELS = {
    'walkable': '步行可达',
    'bus': '需公交',
    'ride_needed': '需接送',
    'unknown': '交通未知',
}
ALERT_OPEN_LABELS = {
    'yes': '高温预警日开放',
    'no': '高温预警日不开放',
    'unknown': '预警日开放情况未知',
    'conditional': '高温预警时看情况开放',
}
AMENITY_LABELS = {
    'ac': '空调',
    'water': '饮水',
    'seats': '座椅',
    'toilet': '厕所',
    'step_free': '无台阶',
    'shade': '遮阳',
}
AMENITY_ICONS = {
    'ac': 'bi-snow',
    'water': 'bi-droplet',
    'seats': 'bi-person-arms-up',
    'toilet': 'bi-badge-wc',
    'step_free': 'bi-universal-access',
    'shade': 'bi-tree',
}
STATUS_LABELS = {
    'verified': '近期已核实',
    'stale': '上次核实已超过 30 天',
    'unverified': '还没核实',
    'closed_reported': '有人反馈去时没开门，还需要核实。',
}


def parse_amenities(resource_or_payload):
    if isinstance(resource_or_payload, CoolingResource):
        raw = resource_or_payload.amenities_json
        payload = None
        if raw:
            try:
                payload = json.loads(raw)
            except (TypeError, ValueError):
                payload = None
    else:
        payload = resource_or_payload
    result = {key: None for key in AMENITY_KEYS}
    if not isinstance(payload, dict):
        return result
    for key in AMENITY_KEYS:
        if key not in payload:
            continue
        result[key] = _coerce_tri_bool(payload.get(key))
    return result


def amenities_to_json(amenities):
    return json.dumps(parse_amenities(amenities), ensure_ascii=False)


def _coerce_tri_bool(value):
    if value is True or value is False or value is None:
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ('yes', 'true', '1', 'on'):
            return True
        if normalized in ('no', 'false', '0', 'off'):
            return False
        return None
    return None


def _recent_closures(resources):
    """一批地点只查一次，每组照护关系仅检查最近一次“去时没开门”的时间。"""
    verified_at = {r.id: ensure_utc_aware(r.last_verified_at) for r in resources if r.id}
    closed = {resource_id: set() for resource_id in verified_at}
    if not verified_at:
        return closed
    query = db.session.query(
        CoolingFeedback.resource_id, CoolingFeedback.pair_id, func.max(CoolingFeedback.created_at),
    ).join(Pair, Pair.id == CoolingFeedback.pair_id).join(User, User.id == Pair.caregiver_id).filter(
        CoolingFeedback.code == 'closed',
        CoolingFeedback.resource_id.in_(verified_at.keys()),
        ~func.lower(Pair.elder_code).startswith('qa_', autoescape=True),
        ~func.lower(User.username).startswith('qa_', autoescape=True),
    )
    if hasattr(Pair, 'is_test'):
        query = query.filter(Pair.is_test.is_(False))
    for resource_id, pair_id, last_report in query.group_by(
        CoolingFeedback.resource_id, CoolingFeedback.pair_id,
    ):
        verified = verified_at[resource_id]
        if last_report and (not verified or ensure_utc_aware(last_report) > verified):
            closed[resource_id].add(pair_id)
    return closed


def _closed_pair_ids_after_verification(resource):
    return _recent_closures([resource]).get(resource.id, set())


def compute_verify_status(resource, now=None):
    """每次独立读取均重新核对关闭反馈。"""
    return _status_for(resource, ensure_utc_aware(now) or utcnow(),
                       _closed_pair_ids_after_verification(resource))


def _status_for(resource, now, closed_pair_ids):
    if len(closed_pair_ids) >= 2:
        return 'closed_reported'
    verified_at = ensure_utc_aware(resource.last_verified_at)
    if not verified_at:
        return 'unverified'
    if verified_at > now or resource.verify_method not in VERIFY_METHODS:
        return 'unverified'
    if now - verified_at > STALE_AFTER:
        return 'stale'
    return 'verified'


def record_verification(
    resource,
    method,
    open_during_alert,
    alert_note_code,
    amenities,
    transport_need,
    by_role,
    now=None,
):
    """写入核验字段并重算 verify_status。不存姓名。"""
    if resource is None:
        raise ValueError('resource is required')
    method = (method or '').strip()
    if method not in VERIFY_METHODS:
        raise ValueError('invalid verify method')
    open_code = (open_during_alert or '').strip() or None
    if open_code and open_code not in OPEN_DURING_ALERT_CODES:
        raise ValueError('invalid open_during_alert')
    note_code = (alert_note_code or '').strip() or None
    if note_code and note_code not in ALERT_OPEN_NOTE_CODES:
        raise ValueError('invalid alert_open_note_code')
    transport = (transport_need or '').strip() or None
    if transport and transport not in TRANSPORT_CODES:
        raise ValueError('invalid transport_need')
    role = (by_role or '').strip()
    if role not in VERIFY_ROLES:
        raise ValueError('invalid verified_by_role')

    now = ensure_utc_aware(now) or utcnow()
    resource.last_verified_at = now
    resource.verified_by_role = role
    resource.verify_method = method
    resource.open_during_alert = open_code
    resource.alert_open_note_code = note_code
    resource.amenities_json = amenities_to_json(amenities)
    resource.transport_need = transport
    resource.verify_status = compute_verify_status(resource, now)
    db.session.add(resource)
    db.session.commit()
    return resource


def record_feedback(resource, code, pair=None, channel='web'):
    """追加一条封闭码反馈。≥2 条不同 pair 的 closed（晚于核验）→ closed_reported。"""
    if resource is None:
        raise ValueError('resource is required')
    if not isinstance(code, str) or code not in FEEDBACK_CODES:
        raise ValueError('invalid feedback code')
    if not isinstance(channel, str) or channel not in FEEDBACK_CHANNELS:
        raise ValueError('invalid feedback channel')
    if not _eligible_pair(pair):
        raise ValueError('invalid feedback relationship')
    pair_id = pair.id
    feedback = CoolingFeedback(
        resource_id=resource.id,
        pair_id=pair_id,
        code=code,
        channel=channel,
        created_at=utcnow(),
    )
    db.session.add(feedback)
    db.session.flush()
    resource.verify_status = compute_verify_status(resource, utcnow())
    db.session.add(resource)
    db.session.commit()
    return feedback


def _eligible_pair(pair):
    return bool(
        pair and pair.id and pair.status == 'active'
        and not getattr(pair, 'is_test', False)
        and not (pair.elder_code or '').lower().startswith('qa_')
    )


def resolve_feedback_actor(current_user, session):
    """反馈只绑定到可明确识别的有效关系。旧短码失效时不能改记到其他家庭。"""
    denied = SimpleNamespace(ok=False, pair=None, channel=None, ambiguous=False)
    if current_app.config.get('WECHAT_FORMAL_RUNTIME') or is_guest_user(current_user) or session.get('guest_id'):
        return denied
    signed_in = current_user.is_authenticated
    if signed_in:
        if not current_user.is_active or current_user.role not in CARE_ROLES:
            return denied
        if session.get('_user_id') != current_user.get_id():
            return denied
    elif session.get('_user_id'):
        return denied

    pair_id = session.get('pair_session_id')
    code = session.get('pair_session_code')
    if pair_id is not None or code is not None:
        if type(pair_id) is not int or not isinstance(code, str) or not code:
            return denied
        pair = db.session.get(Pair, pair_id, populate_existing=True)
        if (not _eligible_pair(pair) or pair.short_code != code
                or pair.short_code_hash != hash_short_code(code)
                or not pair.short_code_expires_at
                or ensure_utc_aware(pair.short_code_expires_at) <= utcnow()
                or (signed_in and current_user.id != pair.caregiver_id)):
            return denied
        channel = 'web_shortcode'
    elif signed_in:
        pairs = Pair.query.filter_by(
            caregiver_id=current_user.id, status='active',
        ).populate_existing().limit(2).all()
        if len(pairs) != 1:
            denied.ambiguous = len(pairs) > 1
            return denied
        pair = pairs[0]
        if not _eligible_pair(pair):
            return denied
        channel = 'web_caregiver'
    else:
        return denied
    owner = db.session.get(User, pair.caregiver_id, populate_existing=True)
    if (not owner or not owner.is_active or owner.role not in CARE_ROLES
            or (owner.username or '').lower().startswith('qa_')):
        return denied
    return SimpleNamespace(ok=True, pair=pair, channel=channel, ambiguous=False)


def feedback_context(actor, resource, csrf_token):
    """把表单绑定到当前会话、照护关系和本次核实，不向页面暴露关系编号或短码。"""
    context = json.dumps([
        'cooling-feedback-v1', csrf_token, actor.channel, actor.pair.id,
        actor.pair.caregiver_id, actor.pair.short_code_hash, resource.id,
        ensure_utc_aware(resource.last_verified_at).isoformat(),
    ]).encode()
    key = current_app.secret_key
    return hmac.digest(key.encode() if isinstance(key, str) else key, context, 'sha256').hex()


def _last_verified_label(resource):
    local_date = utc_to_local_date(resource.last_verified_at)
    if local_date is None:
        return None
    method = METHOD_LABELS.get(resource.verify_method or '', '')
    date_label = f'{local_date.year}年{local_date.month}月{local_date.day}日'
    return f'上次核实：{date_label} · {method}' if method else f'上次核实：{date_label}'


def present_cooling_cards(resources, now=None):
    now = ensure_utc_aware(now) or utcnow()
    cards = []
    resources = list(resources)
    closures = _recent_closures(resources)
    for resource in resources:
        status = _status_for(resource, now, closures.get(resource.id, set()))
        amenities = parse_amenities(resource)
        cards.append(SimpleNamespace(
            resource=resource,
            id=resource.id,
            name=resource.name,
            resource_type=resource.resource_type,
            community_code=resource.community_code,
            address_hint=resource.address_hint,
            open_hours=resource.open_hours,
            has_ac=resource.has_ac,
            is_accessible=resource.is_accessible,
            contact_hint=resource.contact_hint,
            notes=resource.notes,
            latitude=resource.latitude,
            longitude=resource.longitude,
            verify_status=status,
            status_label=STATUS_LABELS[status],
            is_unverified=status == 'unverified',
            is_closed_reported=status == 'closed_reported',
            last_verified_label=_last_verified_label(resource),
            transport_need=resource.transport_need,
            transport_label=TRANSPORT_LABELS.get(resource.transport_need or ''),
            alert_open_label=ALERT_OPEN_LABELS.get(resource.open_during_alert or ''),
            amenities=amenities,
            amenity_items=[
                SimpleNamespace(
                    key=key,
                    label=AMENITY_LABELS[key],
                    icon=AMENITY_ICONS[key],
                    present=amenities.get(key) is True,
                )
                for key in AMENITY_KEYS
                if amenities.get(key) is True
            ],
        ))
    cards.sort(key=lambda card: (
        STATUS_ORDER.get(card.verify_status, 9),
        card.community_code or '',
        card.name or '',
        card.id or 0,
    ))
    return cards
