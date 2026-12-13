"""大字页仅对当前登录者已选的有效绑定记录行动。"""

import hmac
from datetime import date, timedelta

from flask import current_app, jsonify, request, session
from flask_login import current_user
from sqlalchemy import or_

from core.db_models import FamilyMember, Pair
from core.extensions import db
from core.guest import is_guest_user
from core.time_utils import today_local

SESSION_KEY = 'elder_action_ref'


def _choices():
    if (not getattr(current_user, 'is_authenticated', False) or is_guest_user(current_user)
            or not current_app.secret_key):
        return []
    key = current_app.secret_key
    if isinstance(key, str):
        key = key.encode()
    # 家人被解绑、换人或短码轮换，已打开页面的标记即失效。短码本身不传到大字页。
    rows = (db.session.query(Pair, FamilyMember)
            .outerjoin(FamilyMember, FamilyMember.id == Pair.member_id)
            .filter(Pair.status == 'active', Pair.caregiver_id == current_user.id,
                    or_(Pair.member_id.is_(None), FamilyMember.user_id == current_user.id))
            .order_by(Pair.id.asc()).all())
    options = []
    for pair, member in rows:
        binding = (f'elder-action-v1/{pair.caregiver_id}/{pair.id}/{pair.member_id}/'
                   f'{pair.created_at}/{pair.short_code}')
        ref = hmac.digest(key, binding.encode(), 'sha256').hex()[:32]
        # 只在自己的登录页显示现有称呼。没有家人档案时须能区分绑定。
        label = member.name if member else '未设称呼'
        if len(rows) > 1:
            label = f'{label}（短码尾号 {pair.short_code[-2:]}）'
        options.append((ref, label, pair))
    return options


def elder_page():
    rows = _choices()
    chosen = request.args.getlist('care')
    if len(chosen) == 1:
        selected = [row for row in rows if row[0] == chosen[0]]
    elif not chosen and len(rows) == 1:
        selected = rows
    else:
        selected = []
    session.pop(SESSION_KEY, None)
    selection = [(ref, label) for ref, label, _ in rows]
    if len(selected) != 1:
        return None, None, None, selection
    ref, label, pair = selected[0]
    session[SESSION_KEY] = ref
    return pair, ref, label, selection


def selected_pair(payload):
    """以当前选择、页面标记和数据库归属三方核对，过期浏览器标签页不得代另一户写入。"""
    stored = session.get(SESSION_KEY)
    if not stored:
        return None
    rows = _choices()
    submitted = request.form.getlist('care_ref') + request.args.getlist('care_ref')
    if 'care_ref' in payload:
        submitted.append(payload['care_ref'])
    # 兼容旧单户端，但须先亲自打开大字页建立会话，不能在候选者间猜测。
    if (not submitted and len(rows) != 1) or (submitted and submitted != [stored]):
        return None
    return next((pair for ref, _, pair in rows if ref == stored), None)


def help_snapshot(pair, day=None, *, event=None):
    from services.action_events import read_help_day
    day = day or today_local()
    current = read_help_day(pair, day, event=event)
    if current is None:
        return {'ok': False, 'error': 'refresh_required'}
    state, ref = current
    return {'ok': True, 'state': state, 'help_ref': ref, 'day': day.isoformat()}


def help_response(pair, *, event=None, message=None):
    target = getattr(event, 'local_date', None)
    expected = None
    if event is None and request.is_json:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({'ok': False, 'error': 'refresh_required'}), 400
        if 'help_ref' in payload or 'day' in payload:
            expected = payload.get('help_ref')
            try:
                target = date.fromisoformat(payload.get('day'))
            except (ValueError, TypeError):
                return jsonify({'ok': False, 'error': 'refresh_required'}), 400
            if (target not in (today_local(), today_local() - timedelta(days=1))
                    or not isinstance(expected, str) or len(expected) != 32):
                return jsonify({'ok': False, 'error': 'refresh_required'}), 400
    body = help_snapshot(pair, target, event=event)
    if expected and expected != body.get('help_ref'):
        body = {'ok': False, 'error': 'refresh_required'}
    if event is not None and body['ok'] and body['state'].get('help_requested') is not True:
        body = {'ok': False, 'error': 'refresh_required'}
    if body['ok'] and message:
        body['message'] = message
    response = jsonify(body)
    response.status_code = 200 if body['ok'] else 409
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response
