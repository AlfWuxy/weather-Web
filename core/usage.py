# -*- coding: utf-8 -*-
"""Pilot-loop helpers: API tokens + usage events.

These are product analytics (打开率/触发/反馈等) rather than security audit logs.
We store only minimal structured metadata; avoid PII.
"""

import json
import logging
import secrets
from datetime import timedelta
from flask import current_app
from core.constants import GUEST_ID_PREFIX

from core.db_models import ApiToken, FamilyMember, Pair, UsageEvent, User
from core.analytics_privacy import sanitize_analytics_meta
from core.extensions import db
from core.input_limits import validate_event_meta
from core.security import hash_identifier
from core.time_utils import utcnow
from utils.validators import sanitize_input

logger = logging.getLogger(__name__)

PILOT_EVENT_TYPES = frozenset({
    'pair_created',
    'elder_profile_created',
    'elder_profile_updated',
    'template_view',
    'template_copy',
    'push_sent',
    'push_failed',
    'push_click',
    'feedback_submitted',
    'help_flagged',
    'checkin_confirmed',
    'wxoa_land',
})


def create_api_token(user_id, name=None):
    """Create an API token for miniprogram binding.

    Returns the *plain token* (display once); only the hash is persisted.
    """
    if not user_id or db.session.get(User, user_id) is None:
        raise ValueError("existing user_id is required")

    plain = secrets.token_urlsafe(24)
    token_hash = hash_identifier(plain)
    record = ApiToken(
        user_id=user_id,
        name=name,
        token_hash=token_hash,
        created_at=utcnow(),
        expires_at=utcnow() + timedelta(days=api_token_ttl_days()),
    )
    db.session.add(record)
    db.session.commit()
    return plain


def verify_api_token(plain_token):
    """Verify a plain token and return ApiToken row if valid (not revoked)."""
    if not plain_token:
        return None
    token_hash = hash_identifier(plain_token)
    if not token_hash:
        return None
    return ApiToken.query.join(User, User.id == ApiToken.user_id).filter(
        ApiToken.token_hash == token_hash,
        ApiToken.revoked_at.is_(None),
        ApiToken.expires_at.isnot(None),
        ApiToken.expires_at > utcnow(),
        # 旧 SQLite 数据若已复用账号 ID，早于当前账号创建时间的凭证仍不可复活。
        ApiToken.created_at.isnot(None),
        User.created_at.isnot(None),
        ApiToken.created_at >= User.created_at,
    ).first()


def api_token_ttl_days():
    """配置无效时使用有限默认值，禁止配置成永久凭证。"""
    try:
        return max(1, min(int(current_app.config.get('API_TOKEN_TTL_DAYS', 30)), 90))
    except (TypeError, ValueError):
        return 30


# 保留账户服务已使用的函数入口，共享模型的撤销事务。
revoke_api_tokens = ApiToken.revoke_for_user


def _event_reference(model, value, **scope):
    """关联是可选字段，格式错误或越权时只记录事件，不关联该对象。"""
    try:
        identifier = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not identifier:
        return None
    return db.session.query(model.id).filter_by(id=identifier, **scope).scalar()


def record_client_event(payload, *, user_id, source, role=None):
    """按已认证的渠道和账号处理客户端事件。只返回输入错误码，写入沿用尽力记录语义。"""
    if not isinstance(payload, dict):
        return 'invalid_payload'
    event_type = sanitize_input(payload.get('event_type'), max_length=50)
    if event_type not in PILOT_EVENT_TYPES:
        return 'invalid_event_type'
    try:
        meta = validate_event_meta(payload.get('meta'))
    except ValueError as exc:
        return str(exc)

    # 仅网页管理员可关联他人的配对。成员始终限于本人，小程序令牌没有管理员特例。
    scope = {} if source == 'web' and role == 'admin' else {'caregiver_id': user_id}
    log_usage_event(
        event_type, user_id=user_id, source=source, meta=meta,
        pair_id=_event_reference(Pair, payload.get('pair_id'), **scope),
        member_id=_event_reference(FamilyMember, payload.get('member_id'), user_id=user_id),
    )
    return None


def pair_event_references(pair, *, user_id):
    """提交业务前记录本次操作者和配对引用，成员归属随事件 INSERT 核验。"""
    member_id = None
    if pair.member_id is not None:
        # 在事件写入时核验原关联。错配、解除或已更换的成员只留下配对事件。
        member_id = (
            db.select(FamilyMember.id)
            .select_from(Pair)
            .join(FamilyMember, FamilyMember.id == Pair.member_id)
            .where(Pair.id == pair.id, Pair.member_id == pair.member_id,
                   Pair.caregiver_id == pair.caregiver_id, FamilyMember.user_id == Pair.caregiver_id)
            .scalar_subquery()
        )
    return {'user_id': user_id, 'pair_id': pair.id, 'member_id': member_id}


def log_usage_event(event_type, user_id=None, pair_id=None, member_id=None, source='web', meta=None):
    """Best-effort usage event logging (fail open)."""
    if not event_type:
        return None
    # 游客只有会话标识，不是 users 表主键；保留匿名事件而不制造孤儿引用。
    if isinstance(user_id, str) and user_id.startswith(GUEST_ID_PREFIX):
        user_id = None
    try:
        payload = None
        safe_meta = sanitize_analytics_meta(event_type, meta)
        if safe_meta is not None:
            payload = json.dumps(safe_meta, ensure_ascii=False)
        event = UsageEvent(
            user_id=user_id,
            pair_id=pair_id,
            member_id=member_id,
            event_type=str(event_type)[:50],
            meta_json=payload,
            source=(str(source)[:20] if source else None),
            created_at=utcnow(),
        )
        db.session.add(event)
        db.session.commit()
        return event
    except Exception as exc:
        logger.debug("埋点写入失败，异常类型=%s", type(exc).__name__)
        db.session.rollback()
        return None
