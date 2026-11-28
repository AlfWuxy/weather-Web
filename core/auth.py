# -*- coding: utf-8 -*-
"""Authentication hooks."""
from functools import wraps

from flask import flash, redirect, url_for
from flask_login import current_user, login_required

from core.constants import GUEST_ID_PREFIX
from core.guest import build_guest_user
from core.db_models import User


def register_user_loader(login_manager):
    """Register the login manager user loader."""
    @login_manager.user_loader
    def load_user(user_id):
        if not user_id:
            return None
        if isinstance(user_id, str) and user_id.startswith(GUEST_ID_PREFIX):
            return build_guest_user(user_id)
        try:
            # SQLAlchemy 2.x: 使用 session.get() 替代废弃的 query.get()
            from core.extensions import db
            return db.session.get(User, int(user_id))
        except (TypeError, ValueError):
            return None


def admin_page_required(view):
    """后台页面统一使用登录跳转、权限提示和普通用户首页。"""
    @login_required
    @wraps(view)
    def checked(*args, **kwargs):
        if getattr(current_user, 'role', None) != 'admin':
            flash('权限不足', 'error')
            return redirect(url_for('user.user_dashboard'))
        return view(*args, **kwargs)

    return checked
