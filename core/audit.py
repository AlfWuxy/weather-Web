# -*- coding: utf-8 -*-
"""Audit helpers."""
import logging

from flask import current_app, g, request
from flask_login import current_user

from core.client_ip import client_ip_context
from core.client_ip import client_ip as _get_client_ip  # noqa: F401  历史导入入口
from core.extensions import db
from core.db_models import AuditLog
from core.guest import is_guest_user
from core.security import hash_identifier
from utils.parsers import json_or_none

logger = logging.getLogger(__name__)


def write_audit_entry(action, *, actor_id, actor_role, resource_type, resource_id,
                      metadata, encode_metadata, user_agent):
    """按请求来源补齐审计字段，在调用方事务的保存点内写入。"""
    origin = client_ip_context()
    payload = metadata.copy() if isinstance(metadata, dict) else {}
    payload.setdefault('ip_source', origin['ip_source'])
    payload.setdefault('via_trusted_proxy', origin['via_trusted_proxy'])
    if origin['ip_prefix']:
        payload.setdefault('ip_prefix', origin['ip_prefix'])
    entry = AuditLog(
        action=action, actor_id=actor_id, actor_role=actor_role,
        resource_type=resource_type, resource_id=resource_id,
        extra_data=encode_metadata(payload), ip_address=hash_identifier(origin['client_ip']),
        user_agent=user_agent, request_id=getattr(g, 'request_id', None),
    )
    with db.session.begin_nested():
        db.session.add(entry)
    return entry


def log_audit(action, resource_type=None, resource_id=None, metadata=None):
    """记录审计日志（受Feature Flag控制）"""
    if not current_app.config.get('FEATURE_AUDIT_LOGS'):
        return None
    try:
        actor_id = None
        actor_role = None
        if current_user.is_authenticated:
            actor_id = current_user.id if not is_guest_user(current_user) else None
            actor_role = getattr(current_user, 'role', None)
        return write_audit_entry(
            action, actor_id=actor_id, actor_role=actor_role, resource_type=resource_type,
            resource_id=str(resource_id) if resource_id is not None else None,
            metadata=metadata, encode_metadata=json_or_none,
            user_agent=request.headers.get('User-Agent', '')[:200],
        )
    except Exception as exc:
        logger.warning("审计日志写入失败: %s", type(exc).__name__)
        return None
