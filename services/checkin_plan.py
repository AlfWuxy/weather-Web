"""把老人看到的封闭清单和当天、地点、绑定、有效期一同核验。签名不替代短码授权。"""
from hashlib import sha256
import json

from flask import current_app
from itsdangerous import BadData, URLSafeSerializer

from core.action_codes import ACTION_CODES
from core.heat_inputs import LOCAL


def plan_scope(pair):
    # 绑定细节只用于服务端的签名上下文，不放入表单、日志或可解码的载荷。
    context = [
        'family-plan-v1', pair.id, pair.member_id, pair.caregiver_id, pair.short_code,
        pair.community_code, pair.location_query, pair.status,
        current_app.config.get('QWEATHER_CANONICAL_LOCATION') or current_app.config.get('DEFAULT_LOCATION'),
    ]
    return sha256(json.dumps(context).encode()).digest()


def _signer(pair):
    salt = plan_scope(pair)
    return URLSafeSerializer(current_app.secret_key, salt=salt, signer_kwargs={'digest_method': sha256})


def action_ids(actions):
    return frozenset(
        a['id'] for a in actions
        if isinstance(a, dict) and type(a.get('id')) is str and a['id'] in ACTION_CODES
    )


def bind_plan(pair, actions, window):
    return _signer(pair).dumps([window['day'], window['now'], window['until'], sorted(action_ids(actions))])


def read_plan(pair, ref, now):
    """空清单和无法核验的清单分开。前者允许明确自报，后者须重查。"""
    if type(ref) is not str or not 1 <= len(ref) <= 1024 or not ref.isascii():
        return None
    try:
        day, issued, expires, codes = _signer(pair).loads(ref)
    except (BadData, TypeError, ValueError):
        return None
    if (day != now.astimezone(LOCAL).date().isoformat() or type(issued) is not int
            or type(expires) is not int or not issued <= now.timestamp() * 1000 < expires
            or type(codes) is not list or not all(type(k) is str and k in ACTION_CODES for k in codes)):
        return None
    return frozenset(codes)


def submitted_actions(form, payload):
    """旧版单选与多选不混收。字段出现但类型错误时，不能把它当成无项目自报。"""
    groups = [form.getlist(k) for k in ('actions_done', 'action_id') if k in form]
    groups += [payload[k] for k in ('actions_done', 'action_id') if k in payload]
    if not groups:
        return []
    if len(groups) != 1:
        return None
    raw = groups[0]
    if type(raw) is str:
        raw = [raw]
    if type(raw) is not list or any(type(k) is not str or not k.strip() for k in raw):
        return None
    return list(dict.fromkeys(k.strip() for k in raw))
