"""大字页仅对当前登录者已选的有效绑定记录行动。"""

import hmac
import json
import secrets
from datetime import date, timedelta

from flask import current_app, jsonify, request, session
from flask_login import current_user
from sqlalchemy import or_

from core.db_models import FamilyMember, Pair
from core.extensions import db
from core.guest import is_guest_user
from core.heat_inputs import LOCAL, parse_stamp
from core.time_utils import today_local
from services import warning_service
from services.forecast_batches import configured_point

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
            .populate_existing().order_by(Pair.id.asc()).all())
    options = []
    for pair, member in rows:
        # 只向页面传摘要。改换地点、撤回县点或变更参考坐标后，不沿用旧页的行动授权。
        county = warning_service.family_weather_location(pair)
        binding = json.dumps([
            'elder-action-v2', pair.caregiver_id, pair.id, pair.member_id, str(pair.created_at),
            pair.short_code, pair.community_code, pair.location_query, county,
            configured_point() if county else None,
        ])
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
    previous = session.pop(SESSION_KEY, None)
    selection = [(ref, label) for ref, label, _ in rows]
    if len(selected) != 1:
        if previous is not None or rows or chosen:
            session[SESSION_KEY] = {}
        return None, None, None, selection
    ref, label, pair = selected[0]
    # 无页面标记的旧端只能沿用本次登录中唯一且未变更的绑定。解绑换户后即使又只剩一户也不能猜。
    single = len(rows) == 1 and (
        previous is None or (isinstance(previous, dict) and previous.get('single_ref') == ref)
    )
    session[SESSION_KEY] = {'single_ref': ref if single else None}
    return pair, ref, label, selection


def bind_elder_page(ref, actions, issued, expires, *, legacy_report=False):
    """只保存本次展示的闭码和时限。页面换批后，旧表单不能借用新清单。"""
    view = secrets.token_hex(16)
    session[SESSION_KEY] = {
        'ref': ref, 'view': view, 'issued': issued.isoformat(), 'expires': expires,
        'single_ref': session[SESSION_KEY]['single_ref'],
        'actions': [item['id'] for item in actions], 'legacy_report': legacy_report,
    }
    return view


def _submitted_refs(payload):
    values = request.form.getlist('care_ref') + request.args.getlist('care_ref')
    if 'care_ref' in payload:
        values.append(payload['care_ref'])
    return values


def selected_pair(payload):
    """以当前选择、页面标记和数据库归属三方核对，过期浏览器标签页不得代另一户写入。"""
    plan = session.get(SESSION_KEY)
    stored = plan.get('ref') if isinstance(plan, dict) else None
    if not stored:
        return None
    rows = _choices()
    submitted = _submitted_refs(payload)
    # 兼容旧单户端，但须先亲自打开大字页建立会话，不能在候选者间猜测。
    if submitted:
        if submitted != [stored]:
            return None
    elif len(rows) != 1 or plan.get('single_ref') != stored or 'view' in request.args:
        return None
    return next((pair for ref, _, pair in rows if ref == stored), None)


def valid_elder_action(pair, payload, stage, codes, now):
    """独立于求助核验当天行动。无清单时允许明确自报，不把遗漏或非法项当成完成。"""
    plan = session[SESSION_KEY]
    issued, expires = parse_stamp(plan.get('issued')), parse_stamp(plan.get('expires'))
    views = request.args.getlist('view')
    if (not issued or not expires or not issued <= now < expires
            or issued.astimezone(LOCAL).date() != now.astimezone(LOCAL).date()
            or (views and views != [plan.get('view')])):
        return False
    allowed = plan['actions']
    if stage == 'understood' or (stage == 'action_selected' and codes == ['undecided']):
        return True
    if not codes:
        explicit = payload.get('actions_done') == [] or (
            not request.is_json and views and 'care_ref' in request.form
            and set(request.form) <= {'care_ref', 'csrf_token'} and set(request.args) == {'view'}
        )
        return stage == 'self_reported' and not allowed and bool(explicit)
    if allowed:
        return all(code in allowed for code in codes)
    # 旧版单户端在天气中断时可主动报告固定行动。新版页面、停用县点或未核对地点均不适用。
    return bool(stage == 'self_reported' and plan['legacy_report'] and not views
                and not _submitted_refs(payload) and warning_service.family_weather_location(pair))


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
