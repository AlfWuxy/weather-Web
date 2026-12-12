# -*- coding: utf-8 -*-
"""Public-facing business logic extracted from blueprints."""
import json
import logging
import secrets
from datetime import timedelta
from urllib.parse import urlparse

from flask import current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_user, logout_user
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from core.constants import DEFAULT_CITY_LABEL, GUEST_ID_PREFIX
from core.heat_inputs import checked_weather, heat_notice, outdoor_notices
from core.extensions import db
from core.security import hash_identifier, hash_pair_token, hash_short_code, rate_limit_key, verify_pair_token
from core.time_utils import today_local, utcnow, ensure_utc_aware
from core.usage import log_usage_event
from core.weather import (
    verified_heat_window,
    get_weather_with_cache,
    normalize_location_name,
)
from core.guest import GuestUser, guest_experience_error_response, is_guest_user
from services.guest_experience import GuestExperienceError, delete_experience, get_experience
from core.db_models import (
    Community,
    CoolingResource,
    DailyStatus,
    Debrief,
    Pair,
    PairActionToken,
    PairLink,
    ShortCodeAttempt,
    User
)
from services.heat_action_service import HeatActionService
from services.heat_guidance import action_plan as _action_plan
from utils.parsers import parse_bool
from utils.audit_log import log_security_event
from utils.database import atomic_transaction
from utils.validators import (
    validate_username,
    validate_password,
    validate_email,
    validate_age,
    validate_gender,
    sanitize_input
)

logger = logging.getLogger(__name__)

HEAT_RISK_LABELS = {
    'low': '低风险',
    'medium': '中风险',
    'high': '高风险',
    'extreme': '极高'
}

PAIR_TOKEN_SESSION_KEY = 'pair_token'
IDENTITY_SCOPED_SESSION_KEYS = frozenset({
    'pair_session_id',
    'pair_session_code',
    PAIR_TOKEN_SESSION_KEY,
    'last_api_token_plain',
    'last_mini_link_code',
    'last_mini_link_expires_at',
    'pair_link_token',
    'pair_link_id',
    'created_pair_id',
    'demo_mode',
    'guest_profile',
    'guest_assessment',
    'guest_id',
})


def _public_heat(location, raw, day=None):
    """没有完整分数也保留独立高温信号，不输出虚构的低档。"""
    signal = heat_notice(raw)
    notices = outdoor_notices(raw)
    limited = {'heat_signal': signal, 'notices': notices} if signal or notices else None
    data = checked_weather(raw, day)
    if not data:
        return limited, None, None, []
    data['heat_signal'] = signal
    data['notices'] = notices
    service = HeatActionService()
    try:
        result = service.calculate_heat_risk(
            data, consecutive_hot_days=verified_heat_window(location, data, day)
        )
    except (TypeError, ValueError, OverflowError):
        return limited, None, None, []
    return data, result, HEAT_RISK_LABELS.get(result.get('risk_level')), service.build_risk_reasons(result)


def _store_pair_token(token):
    if token:
        session[PAIR_TOKEN_SESSION_KEY] = token


def _get_pair_token():
    return session.get(PAIR_TOKEN_SESSION_KEY)


def _clear_pair_token():
    session.pop(PAIR_TOKEN_SESSION_KEY, None)


def _clear_identity_scoped_session():
    """只清理绑定到旧身份的数据，保留 CSRF、flash 与其他匿名偏好。"""
    guest_id = session.get('guest_id') or session.get('_user_id')
    if isinstance(guest_id, str) and guest_id.startswith(GUEST_ID_PREFIX):
        try:
            delete_experience(guest_id)
        except GuestExperienceError:
            # 缓存不可用不能阻止退出；剩余临时数据仍受原定过期时间约束。
            logger.warning('游客临时数据暂未清除，将由到期机制清理')
    for key in IDENTITY_SCOPED_SESSION_KEYS:
        session.pop(key, None)
    # 未勾选“记住我”的新身份不能继承旧账号的长期登录 cookie。
    remember_cookie = current_app.config.get('REMEMBER_COOKIE_NAME', 'remember_token')
    if request.cookies.get(remember_cookie):
        session['_remember'] = 'clear'
    session.pop('_remember_seconds', None)


def _safe_next_url(next_url):
    if not next_url:
        return None
    if '\r' in next_url or '\n' in next_url:
        return None
    parsed = urlparse(next_url)
    if parsed.scheme or parsed.netloc:
        return None
    if not next_url.startswith('/'):
        return None
    if next_url.startswith(("//", "\\\\", "/\\")):
        return None
    return next_url


def _short_code_guard_config():
    max_failures = current_app.config.get('SHORT_CODE_FAIL_MAX', 5)
    window_minutes = current_app.config.get('SHORT_CODE_FAIL_WINDOW_MINUTES', 30)
    lock_minutes = current_app.config.get('SHORT_CODE_LOCK_MINUTES', 30)
    return max_failures, window_minutes, lock_minutes


def _normalize_login_identifier(username):
    normalized = (str(username or '')).strip().lower()
    return normalized


def _login_lockout_key(username):
    normalized = _normalize_login_identifier(username)
    if not normalized:
        return None
    return f'login_failures:{normalized}'


def _login_attempt_key_hash(username):
    """按用户名生成登录失败计数键（哈希后落库）。"""
    normalized = _normalize_login_identifier(username)
    if not normalized:
        return None
    return hash_identifier(f"login:{normalized}")


def _get_login_attempt_record(username):
    key_hash = _login_attempt_key_hash(username)
    if not key_hash:
        return None
    attempt = ShortCodeAttempt.query.filter_by(key_hash=key_hash).order_by(ShortCodeAttempt.id.desc()).first()
    if attempt is None:
        attempt = ShortCodeAttempt(key_hash=key_hash, failed_count=0)
        db.session.add(attempt)
    return attempt


def _get_login_lock_state_from_db(username, max_failures, lockout_seconds):
    """Redis 不可用时，使用数据库兜底登录锁定。"""
    attempt = _get_login_attempt_record(username)
    if attempt is None:
        return False, 0

    now = utcnow()
    last_failed_at = ensure_utc_aware(attempt.last_failed_at) if attempt.last_failed_at else None
    locked_until = ensure_utc_aware(attempt.locked_until) if attempt.locked_until else None

    if last_failed_at and (now - last_failed_at > timedelta(seconds=max(lockout_seconds, 1))):
        attempt.failed_count = 0
        attempt.first_failed_at = None
        attempt.last_failed_at = None
        attempt.locked_until = None
        db.session.commit()
        return False, 0

    if locked_until and locked_until > now:
        remaining = max(0, int((locked_until - now).total_seconds()))
        return True, remaining

    if locked_until and locked_until <= now and (attempt.failed_count or 0) >= max_failures:
        attempt.failed_count = 0
        attempt.first_failed_at = None
        attempt.last_failed_at = None
        attempt.locked_until = None
        db.session.commit()
    return False, 0


def _record_login_failure_db(username, max_failures, lockout_seconds):
    attempt = _get_login_attempt_record(username)
    if attempt is None:
        return

    now = utcnow()
    last_failed_at = ensure_utc_aware(attempt.last_failed_at) if attempt.last_failed_at else None
    if last_failed_at and (now - last_failed_at > timedelta(seconds=max(lockout_seconds, 1))):
        attempt.failed_count = 0
        attempt.first_failed_at = None
        attempt.locked_until = None

    attempt.failed_count = int(attempt.failed_count or 0) + 1
    if attempt.first_failed_at is None:
        attempt.first_failed_at = now
    attempt.last_failed_at = now
    if attempt.failed_count >= max_failures:
        attempt.locked_until = now + timedelta(seconds=lockout_seconds)
    db.session.commit()


def _clear_login_failures_db(username):
    attempt = _get_login_attempt_record(username)
    if attempt is None:
        return
    attempt.failed_count = 0
    attempt.first_failed_at = None
    attempt.last_failed_at = None
    attempt.locked_until = None
    db.session.commit()


def _short_code_attempt_key_hash():
    key = rate_limit_key()
    if not key:
        return None
    return hash_identifier(str(key))


def _get_short_code_attempt():
    key_hash = _short_code_attempt_key_hash()
    if not key_hash:
        return None, None
    attempt = ShortCodeAttempt.query.filter_by(key_hash=key_hash).first()
    return attempt, key_hash


def _refresh_short_code_attempt_window(attempt, now, window_minutes):
    if not attempt or not attempt.last_failed_at:
        return False
    # 确保从数据库读取的 datetime 是 UTC aware 的
    last_failed = ensure_utc_aware(attempt.last_failed_at)
    if now - last_failed > timedelta(minutes=window_minutes):
        with atomic_transaction():
            attempt.failed_count = 0
            attempt.first_failed_at = None
            attempt.last_failed_at = None
            attempt.locked_until = None
        return True
    return False


def _short_code_is_locked():
    attempt, _ = _get_short_code_attempt()
    if not attempt:
        return False
    now = utcnow()
    _, window_minutes, _ = _short_code_guard_config()
    _refresh_short_code_attempt_window(attempt, now, window_minutes)
    # 确保从数据库读取的 datetime 是 UTC aware 的
    if attempt.locked_until and ensure_utc_aware(attempt.locked_until) > now:
        return True
    return False


def _record_short_code_failure():
    attempt, key_hash = _get_short_code_attempt()
    if not key_hash:
        return False
    now = utcnow()
    max_failures, window_minutes, lock_minutes = _short_code_guard_config()
    locked = False
    with atomic_transaction():
        if not attempt:
            attempt = ShortCodeAttempt(key_hash=key_hash, failed_count=0, first_failed_at=now)
            db.session.add(attempt)
        # 确保从数据库读取的 datetime 是 UTC aware 的
        if attempt.last_failed_at and now - ensure_utc_aware(attempt.last_failed_at) > timedelta(minutes=window_minutes):
            attempt.failed_count = 0
            attempt.first_failed_at = now
            attempt.locked_until = None
        attempt.failed_count = (attempt.failed_count or 0) + 1
        attempt.last_failed_at = now
        if attempt.failed_count >= max_failures:
            attempt.locked_until = now + timedelta(minutes=lock_minutes)
            locked = True
    return locked


def _clear_short_code_failures():
    attempt, _ = _get_short_code_attempt()
    if attempt:
        with atomic_transaction():
            db.session.delete(attempt)


def _risk_level_value(label):
    return {
        '低风险': 1,
        '中风险': 2,
        '高风险': 3,
        '极高': 4
    }.get(label)


def _resolve_pair(short_code, token):
    short_code_hash = hash_short_code(short_code)
    pair = Pair.query.filter_by(short_code_hash=short_code_hash, status='active').first()
    if pair:
        action_token_valid = bool(token) and _validate_pair_action_token(pair, short_code, token)
        if not _pair_short_code_is_valid(pair) and not action_token_valid:
            return None, '短码已过期，请联系照护人重新生成'
        if token and not action_token_valid and not _validate_pair_token_binding(pair, short_code, token):
            return None, '绑定令牌不匹配'
        return pair, None

    link = PairLink.query.filter_by(short_code_hash=short_code_hash, status='active').first()
    if not link:
        return None, '短码无效或已失效'
    # 确保从数据库读取的 datetime 是 UTC aware 的
    if link.expires_at and ensure_utc_aware(link.expires_at) < utcnow():
        with atomic_transaction():
            link.status = 'expired'
        return None, '短码已过期，请联系照护人重新生成'
    # 防止重复赎回
    if link.redeemed_at:
        return None, '短码已被赎回，无法重复使用'
    if not token:
        return None, '需要绑定令牌'
    if not verify_pair_token(token, link.token_hash):
        return None, '绑定令牌不匹配'

    # 查找或创建 Pair 记录
    pair = None
    if hasattr(link, 'pair_id') and link.pair_id:
        pair = Pair.query.filter_by(id=link.pair_id).first()

    from core.resource_budget import ResourceLimitError
    from services.user._common import _create_pair_record
    try:
        with atomic_transaction():
            # 消费短码与创建受限绑定必须同事务；并发兑换不能重复消费。
            claimed = PairLink.query.filter_by(id=link.id, status='active', redeemed_at=None).update(
                {'status': 'redeeming'}, synchronize_session=False)
            if claimed != 1:
                raise ResourceLimitError('短码已被使用，请重新获取')
            if not pair:
                pair = _create_pair_record(link.caregiver_id, link.community_code, flush=True)
                pair.short_code = link.short_code
                pair.short_code_hash = link.short_code_hash or short_code_hash
                db.session.flush()
                link.pair_id = pair.id
            link.status = 'redeemed'
            link.redeemed_at = utcnow()
            log_security_event(
                action='short_code_redeemed',
                actor_id=getattr(current_user, 'id', None) if current_user.is_authenticated else None,
                actor_role=getattr(current_user, 'role', None) if current_user.is_authenticated else None,
                resource_type='pair_link',
                resource_id=str(link.id),
                extra_data={'pair_id': pair.id, 'short_code_hash': link.short_code_hash or short_code_hash},
            )
    except ResourceLimitError as exc:
        return None, str(exc)
    return pair, None


def _pair_short_code_is_valid(pair):
    if not pair:
        return False
    expires_at = getattr(pair, 'short_code_expires_at', None)
    if not expires_at:
        return True
    return ensure_utc_aware(expires_at) >= utcnow()


def _short_code_expires_at():
    try:
        days = int(current_app.config.get('SHORT_CODE_TTL_DAYS', 90))
    except (TypeError, ValueError):
        days = 90
    return utcnow() + timedelta(days=max(1, days))


def _validate_pair_action_token(pair, short_code, token):
    token = (token or '').strip()
    short_code = (short_code or '').replace(' ', '').strip()
    if not pair or not token or not short_code:
        return False
    if hash_short_code(short_code) != getattr(pair, 'short_code_hash', None):
        return False
    token_hash = hash_pair_token(token)
    record = PairActionToken.query.filter_by(token_hash=token_hash).order_by(PairActionToken.id.desc()).first()
    if not record:
        return False
    if record.pair_id != pair.id:
        return False
    if record.revoked_at:
        return False
    if ensure_utc_aware(record.expires_at) < utcnow():
        return False
    if not record.used_at:
        record.used_at = utcnow()
    return True


def _get_or_create_daily_status(pair, status_date, risk_label):
    status = DailyStatus.query.filter_by(pair_id=pair.id, status_date=status_date).first()
    if not status:
        status = DailyStatus(
            pair_id=pair.id,
            status_date=status_date,
            community_code=pair.community_code,
            risk_level=risk_label
        )
        db.session.add(status)
    elif risk_label and not status.risk_level:
        status.risk_level = risk_label
    return status


def _build_recent_series(pair_id, days=7):
    end_date = today_local()
    start_date = end_date - timedelta(days=days - 1)
    statuses = DailyStatus.query.filter(
        DailyStatus.pair_id == pair_id,
        DailyStatus.status_date >= start_date,
        DailyStatus.status_date <= end_date
    ).all()
    status_map = {item.status_date: item for item in statuses}
    series = []
    for offset in range(days):
        day = start_date + timedelta(days=offset)
        status = status_map.get(day)
        risk_label = status.risk_level if status else None
        series.append({
            'date': day.strftime('%m-%d'),
            'risk_label': risk_label,
            'risk_value': _risk_level_value(risk_label),
            'confirmed': 1 if status and status.confirmed_at else 0
        })
    return series


def _refresh_community_daily(community_code, status_date):
    from core.db_models import CommunityDaily

    total_people = Pair.query.filter_by(status='active', community_code=community_code).count()
    statuses = DailyStatus.query.join(
        Pair,
        Pair.id == DailyStatus.pair_id,
    ).filter(
        DailyStatus.community_code == community_code,
        DailyStatus.status_date == status_date,
        Pair.community_code == community_code,
        Pair.status == 'active',
    ).all()
    confirmed_count = min(sum(1 for s in statuses if s.confirmed_at), total_people)
    help_count = sum(1 for s in statuses if s.help_flag)
    escalation_count = min(
        sum(1 for s in statuses if s.relay_stage in ('backup', 'community', 'emergency')),
        total_people,
    )
    risk_dist = {'低风险': 0, '中风险': 0, '高风险': 0, '极高': 0}
    for status in statuses:
        if status.risk_level in risk_dist:
            risk_dist[status.risk_level] += 1
    if total_people <= 0:
        summary = '暂无可用行动数据。'
    else:
        pending = max(total_people - confirmed_count, 0)
        if escalation_count > 0:
            summary = f'已有{escalation_count}个家庭进入升级链，优先安排社区跟进。'
        elif help_count > 0:
            summary = f'已有{help_count}个家庭发出求助，请尽快联系。'
        elif pending > 0:
            summary = f'仍有{pending}个家庭未确认，建议分批提醒。'
        else:
            summary = '全部家庭已完成确认，继续关注高温变化。'

    confirm_rate = (confirmed_count / total_people) if total_people else 0
    escalation_rate = (escalation_count / total_people) if total_people else 0

    record = CommunityDaily.query.filter_by(
        community_code=community_code,
        date=status_date
    ).first()
    if not record:
        record = CommunityDaily(community_code=community_code, date=status_date)
        db.session.add(record)
    record.total_people = total_people
    record.confirm_rate = round(confirm_rate, 4)
    record.escalation_rate = round(escalation_rate, 4)
    record.risk_distribution = json.dumps(risk_dist, ensure_ascii=False)
    record.outreach_summary = summary
    db.session.commit()


def _build_action_context(pair, status_date):
    # 公共行动页只读取县级参考点。天气暂不可用时仍能求助或确认。
    location = DEFAULT_CITY_LABEL
    try:
        weather_data, _ = get_weather_with_cache(location)
    except Exception as exc:
        logger.warning('行动页天气暂不可用，异常类型=%s', type(exc).__name__)
        weather_data = None
    resources = CoolingResource.query.filter_by(
        community_code=pair.community_code,
        is_active=True
    ).all()
    weather_data, heat_result, risk_label, risk_reasons = _public_heat(location, weather_data, status_date)
    status = _get_or_create_daily_status(pair, status_date, risk_label)
    actions = _action_plan(risk_label, weather_data) if risk_label else []
    return status, actions, resources, weather_data, heat_result, risk_label, risk_reasons


def _render_action_page(
    pair,
    status,
    actions,
    resources,
    weather_data,
    heat_result,
    risk_label,
    risk_reasons=None,
    token=None,
    confirm_action=None,
    help_action=None,
    debrief_action=None,
    focus_debrief=False
):
    recent_series = _build_recent_series(pair.id) if pair else []
    return render_template(
        'action_checkin.html',
        stage='respond',
        pair=pair,
        status=status,
        actions=actions,
        resources=resources,
        weather=weather_data,
        heat_result=heat_result,
        risk_label=risk_label,
        risk_reasons=risk_reasons,
        recent_series=recent_series,
        token=token,
        confirm_action=confirm_action,
        help_action=help_action,
        debrief_action=debrief_action,
        focus_debrief=focus_debrief
    )


def _resolve_action_routes(token=None, confirm_action=None, help_action=None, debrief_action=None):
    routes = {}
    if token:
        routes['confirm_action'] = url_for('public.elder_token_checkin', token=token)
        routes['help_action'] = url_for('public.elder_token_help', token=token)
        routes['debrief_action'] = url_for('public.elder_token_debrief', token=token)
    if confirm_action:
        routes['confirm_action'] = confirm_action
    if help_action:
        routes['help_action'] = help_action
    if debrief_action:
        routes['debrief_action'] = debrief_action
    return routes


def _handle_action_lookup(token=None, entry_action=None, confirm_action=None, help_action=None, debrief_action=None):
    if token:
        _store_pair_token(token)

    if request.method == 'POST':
        if _short_code_is_locked():
            flash('尝试次数过多，请稍后再试。', 'error')
            return render_template(
                'action_checkin.html',
                stage='lookup',
                short_code=sanitize_input(request.form.get('short_code'), max_length=12) or '',
                entry_action=entry_action
            )

        short_code = sanitize_input(request.form.get('short_code'), max_length=12) or ''
        short_code = short_code.replace(' ', '').strip()
        token = sanitize_input(request.form.get('token'), max_length=200)
        if not token:
            token = _get_pair_token()

        if not short_code:
            flash('请输入短码', 'error')
            return render_template(
                'action_checkin.html',
                stage='lookup',
                short_code=short_code,
                entry_action=entry_action
            )

        pair, error = _resolve_pair(short_code, token)
        if error:
            locked = _record_short_code_failure()
            if locked:
                flash('尝试次数过多，请稍后再试。', 'error')
            else:
                if error in ('需要绑定令牌', '绑定令牌不匹配'):
                    flash('短码或令牌无效，请联系照护人确认。', 'error')
                else:
                    flash(error, 'error')
            return render_template(
                'action_checkin.html',
                stage='lookup',
                short_code=short_code,
                entry_action=entry_action
            )

        session['pair_session_id'] = pair.id
        session['pair_session_code'] = pair.short_code
        pair.last_active_at = utcnow()
        _clear_short_code_failures()
        _clear_pair_token()

        # 与进入行动页相同的限流、短码及首次绑定检查通过后，求助可跳过天气查询。
        if request.form.getlist('intent') == ['help']:
            return _handle_action_help(token=token)

        status_date = today_local()
        status, actions, resources, weather_data, heat_result, risk_label, risk_reasons = _build_action_context(
            pair, status_date
        )
        db.session.commit()
        action_routes = _resolve_action_routes(
            token=token,
            confirm_action=confirm_action,
            help_action=help_action,
            debrief_action=debrief_action
        )
        return _render_action_page(
            pair,
            status,
            actions,
            resources,
            weather_data,
            heat_result,
            risk_label,
            risk_reasons=risk_reasons,
            **action_routes
        )

    short_code = sanitize_input(request.args.get('short_code'), max_length=12)
    return render_template(
        'action_checkin.html',
        stage='lookup',
        short_code=short_code,
        entry_action=entry_action
    )


def _resolve_pair_from_session_or_code(short_code, token=None):
    pair = None
    short_code = (short_code or '').replace(' ', '').strip()
    if token is None:
        route_token = (request.view_args or {}).get('token')
        token = route_token or _get_pair_token()
    session_pair_id = session.get('pair_session_id')
    session_pair_code = session.get('pair_session_code')
    if session_pair_id:
        if not short_code:
            return None
        if session_pair_code and session_pair_code != short_code:
            return None
        pair = Pair.query.filter_by(id=session_pair_id, status='active').first()
        if (
            pair
            and not _pair_short_code_is_valid(pair)
            and not _validate_pair_action_token(pair, short_code, token)
        ):
            return None
    if not pair and short_code:
        short_code_hash = hash_short_code(short_code)
        pair = Pair.query.filter_by(short_code_hash=short_code_hash, status='active').first()
        if (
            pair
            and not _pair_short_code_is_valid(pair)
            and not _validate_pair_action_token(pair, short_code, token)
        ):
            return None
    return pair


def _validate_pair_token_binding(pair, short_code, token):
    """校验 /e/<token>/... 动作与绑定关系。"""
    token = (token or '').strip()
    short_code = (short_code or '').replace(' ', '').strip()
    if not token or not short_code:
        return False
    if _validate_pair_action_token(pair, short_code, token):
        return True
    short_code_hash = hash_short_code(short_code)
    link = PairLink.query.filter_by(short_code_hash=short_code_hash).order_by(PairLink.id.desc()).first()
    if not link:
        return False
    if link.expires_at and ensure_utc_aware(link.expires_at) < utcnow():
        return False
    if not verify_pair_token(token, link.token_hash):
        return False
    if pair and link.pair_id and link.pair_id != pair.id:
        return False
    return True


def _handle_action_confirm(token=None, confirm_action=None, debrief_action=None):
    short_code = sanitize_input(request.form.get('short_code'), max_length=12) or ''
    short_code = short_code.replace(' ', '').strip()
    token = sanitize_input(request.form.get('token') or token, max_length=200)
    pair = _resolve_pair_from_session_or_code(short_code, token=token)
    if not pair:
        flash('短码无效或已失效', 'error')
        return redirect(url_for('public.action_check'))

    if (token or request.path.startswith('/e/')) and not _validate_pair_token_binding(pair, short_code, token):
        flash('短码或令牌无效，请联系照护人确认。', 'error')
        return redirect(url_for('public.action_check'))
    status_date = today_local()
    status, actions, resources, weather_data, heat_result, risk_label, risk_reasons = _build_action_context(
        pair, status_date
    )
    choices = {item['id'] for item in actions}
    actions_done = choices.intersection(request.form.getlist('actions_done'))
    status.actions_done_count = len(actions_done)
    status.confirmed_at = utcnow()
    pair.last_active_at = utcnow()
    db.session.commit()
    log_usage_event(
        'checkin_confirmed',
        user_id=pair.caregiver_id,
        pair_id=pair.id,
        member_id=getattr(pair, 'member_id', None),
        source='web',
        meta={'actions_done_count': len(actions_done)},
    )
    _refresh_community_daily(pair.community_code, status_date)
    flash('已记录今日确认。', 'success')
    action_routes = _resolve_action_routes(token=token, confirm_action=confirm_action, debrief_action=debrief_action)
    return _render_action_page(
        pair,
        status,
        actions,
        resources,
        weather_data,
        heat_result,
        risk_label,
        risk_reasons=risk_reasons,
        **action_routes
    )


def _help_receipt(result, code):
    """即使数据库暂时不可用，回执也不再加载账户、天气、图表或行动链接。"""
    page = current_app.jinja_env.get_template('action_help_receipt.html')
    response = current_app.response_class(
        page.render(result=result, return_url=url_for('public.action_check')),
        status=code, mimetype='text/html',
    )
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


def _mark_help(pair, status_date):
    """同日抢先写入的确认或升级记录必须保留。"""
    # 先更新仍受权的配对，串行化该家庭的求助提交。SQLite 也由这一步开启写事务。
    updated = Pair.query.filter_by(
        id=pair.id, status='active', caregiver_id=pair.caregiver_id,
        member_id=pair.member_id, short_code_hash=pair.short_code_hash,
    ).update({'last_active_at': utcnow()}, synchronize_session=False)
    if updated != 1:
        raise ValueError('配对状态已变化')
    rows = DailyStatus.query.filter_by(
        pair_id=pair.id, status_date=status_date,
    ).populate_existing().with_for_update()
    status = rows.one_or_none()
    if status is None:
        try:
            with db.session.begin_nested():
                status = DailyStatus(
                    pair_id=pair.id, status_date=status_date, community_code=pair.community_code,
                    help_flag=True, relay_stage='caregiver',
                )
                db.session.add(status)
        except IntegrityError:
            # 只允许同一配对、同一天已存在的记录解决唯一键冲突。
            status = rows.one_or_none()
            if status is None:
                raise
    status.help_flag = True
    if not status.relay_stage or status.relay_stage == 'none':
        status.relay_stage = 'caregiver'
    return status


def _handle_action_help(token=None, confirm_action=None, debrief_action=None):
    """先保存求助，天气、确认清单和复盘均不参与这次操作。"""
    codes = request.form.getlist('short_code')
    tokens = request.form.getlist('token')
    if (len(codes) != 1 or len(tokens) > 1
            or (token and tokens and tokens[0] != token)):
        return _help_receipt('invalid', 403)
    short_code = codes[0].replace(' ', '').strip()
    token = token or (tokens[0] if tokens else None)
    if not short_code or len(short_code) > 12 or (token and len(token) > 200):
        return _help_receipt('invalid', 403)

    try:
        pair = _resolve_pair_from_session_or_code(short_code, token=token)
        if (not pair or pair.short_code_hash != hash_short_code(short_code)
                or ((token or request.path.startswith('/e/'))
                    and not _validate_pair_token_binding(pair, short_code, token))):
            return _help_receipt('invalid', 403)
        status_date = today_local()
        status = _mark_help(pair, status_date)
        # 提交后不再回读个人资料。既有确认时间、升级进度和天气记录均保留。
        user_id, pair_id, member_id = pair.caregiver_id, pair.id, pair.member_id
        community, stage = pair.community_code, status.relay_stage
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        logger.warning('求助保存未确认，异常类型=%s', type(exc).__name__)
        return _help_receipt('unknown', 503)

    # 任一辅助记录失败都不应改变已经提交的求助结果。
    try:
        log_usage_event(
            'help_flagged', user_id=user_id, pair_id=pair_id, member_id=member_id,
            source='web', meta={'relay_stage': stage},
        )
    except Exception as exc:
        db.session.rollback()
        logger.warning('求助事件暂未记录，异常类型=%s', type(exc).__name__)
    try:
        _refresh_community_daily(community, status_date)
    except Exception as exc:
        db.session.rollback()
        logger.warning('求助汇总暂未刷新，异常类型=%s', type(exc).__name__)
    return _help_receipt('saved', 200)


def _handle_action_debrief(token=None, confirm_action=None, debrief_action=None, focus_debrief=False):
    short_code = sanitize_input(request.form.get('short_code'), max_length=12) or ''
    short_code = short_code.replace(' ', '').strip()
    token = sanitize_input(request.form.get('token') or token, max_length=200)
    pair = _resolve_pair_from_session_or_code(short_code, token=token)
    if not pair:
        flash('短码无效或已失效', 'error')
        return redirect(url_for('public.action_check'))

    if (token or request.path.startswith('/e/')) and not _validate_pair_token_binding(pair, short_code, token):
        flash('短码或令牌无效，请联系照护人确认。', 'error')
        return redirect(url_for('public.action_check'))
    status_date = today_local()
    q1 = sanitize_input(request.form.get('question_1'), max_length=200)
    q2 = sanitize_input(request.form.get('question_2'), max_length=200)
    q3 = sanitize_input(request.form.get('question_3'), max_length=200)
    difficulty = sanitize_input(request.form.get('difficulty'), max_length=500)
    optin = request.form.get('debrief_optin') == '1'

    if optin:
        debrief = Debrief.query.filter_by(pair_id=pair.id, date=status_date).first()
    else:
        debrief = None

    if not debrief:
        debrief = Debrief(
            date=status_date,
            community_code=pair.community_code,
            pair_id=pair.id if optin else None
        )
        db.session.add(debrief)

    debrief.question_1 = q1
    debrief.question_2 = q2
    debrief.question_3 = q3
    debrief.difficulty = difficulty

    status = _get_or_create_daily_status(pair, status_date, None)
    status.debrief_optin = optin
    db.session.commit()
    log_usage_event(
        'feedback_submitted',
        user_id=pair.caregiver_id,
        pair_id=pair.id,
        member_id=getattr(pair, 'member_id', None),
        source='web',
        meta={'optin': bool(optin), 'difficulty_len': len(difficulty or '')},
    )
    _refresh_community_daily(pair.community_code, status_date)
    flash('复盘已提交，感谢反馈。', 'success')

    status, actions, resources, weather_data, heat_result, risk_label, risk_reasons = _build_action_context(
        pair, status_date
    )
    action_routes = _resolve_action_routes(token=token, confirm_action=confirm_action, debrief_action=debrief_action)
    return _render_action_page(
        pair,
        status,
        actions,
        resources,
        weather_data,
        heat_result,
        risk_label,
        risk_reasons=risk_reasons,
        focus_debrief=focus_debrief,
        **action_routes
    )


def render_role_entry():
    is_authenticated = current_user.is_authenticated
    is_guest = is_authenticated and is_guest_user(current_user)
    is_real_user = is_authenticated and not is_guest
    role = getattr(current_user, 'role', None) if is_authenticated else None
    # Pilot定位：老人不一定会用网页；主要入口是子女端（照护工作台）
    default_caregiver_next = url_for('user.pair_management')
    caregiver_next = (
        url_for('user.caregiver_dashboard')
        if role in ('caregiver', 'admin')
        else default_caregiver_next
    )
    community_next = url_for('user.community_dashboard')

    if is_guest:
        caregiver_target = url_for('guest_experience.page', view='overview')
        caregiver_action_label = '体验家庭照护'
        caregiver_requires_login = False
    elif is_real_user:
        caregiver_target = caregiver_next
        caregiver_action_label = '进入照护工作台'
        caregiver_requires_login = False
    else:
        caregiver_target = url_for('public.guest_login', next=url_for('guest_experience.page', view='overview'))
        caregiver_action_label = '体验家庭照护'
        caregiver_requires_login = False

    if is_real_user:
        if role in ('community', 'admin'):
            community_target = community_next
            community_action_label = '进入社区看板'
        else:
            community_target = url_for('public.cooling_resources')
            community_action_label = '查看避暑资源'
        community_requires_login = False
    elif is_guest:
        community_target = url_for('public.cooling_resources')
        community_action_label = '查看避暑资源'
        community_requires_login = False
    else:
        community_target = url_for('public.login', next=community_next)
        community_action_label = '进入社区看板'
        community_requires_login = True

    return render_template(
        'role_entry.html',
        elder_target=url_for('public.elder_entry'),
        caregiver_target=caregiver_target,
        community_target=community_target,
        caregiver_action_label=caregiver_action_label,
        community_action_label=community_action_label,
        caregiver_requires_login=caregiver_requires_login,
        community_requires_login=community_requires_login,
    )


def handle_login(next_url):
    if request.method == 'POST':
        # 输入验证
        username = request.form.get('username', '').strip()
        normalized_username = _normalize_login_identifier(username)
        password = request.form.get('password', '')
        remember_flag = request.form.get('remember') in ('1', 'on', 'true', 'yes')

        # 基本验证
        if not username or not password:
            flash('请输入用户名和密码', 'error')
            return render_template('login.html', next=next_url)

        # 限制长度防止攻击
        if len(username) > 50 or len(password) > 100:
            flash('输入内容过长', 'error')
            return render_template('login.html', next=next_url)

        user = User.query.filter_by(username=username).first()

        # 账户锁定检查（防暴力破解）
        lockout_key = _login_lockout_key(normalized_username)
        max_failures = current_app.config.get('LOGIN_MAX_FAILURES', 5)
        lockout_seconds = current_app.config.get('LOGIN_LOCKOUT_SECONDS', 300)
        redis_client = None
        try:
            from core.weather import _get_redis_client
            redis_client = _get_redis_client()
        except Exception:
            logger.warning("Redis 客户端初始化失败，登录锁定将回退数据库兜底", exc_info=True)

        if redis_client:
            try:
                fail_count = int(redis_client.get(lockout_key) or 0)
                if fail_count >= max_failures:
                    ttl = redis_client.ttl(lockout_key)
                    remaining = max(ttl, 0)
                    logger.warning("账户被锁定(redis): %s (剩余%ds)", username, remaining)
                    flash(f'登录失败次数过多，请 {remaining // 60 + 1} 分钟后再试', 'error')
                    return render_template('login.html', next=next_url)
            except Exception:
                logger.warning("Redis 锁定检查失败，回退数据库兜底", exc_info=True)
                redis_client = None

        if not redis_client:
            try:
                db_locked, db_remaining = _get_login_lock_state_from_db(normalized_username, max_failures, lockout_seconds)
                if db_locked:
                    logger.warning("账户被锁定(db): %s (剩余%ds)", username, db_remaining)
                    flash(f'登录失败次数过多，请 {db_remaining // 60 + 1} 分钟后再试', 'error')
                    return render_template('login.html', next=next_url)
            except Exception:
                logger.warning("数据库锁定检查失败", exc_info=True)

        if user and user.check_password(password):
            # 登录成功，清除失败计数
            if redis_client:
                try:
                    redis_client.delete(lockout_key)
                except Exception:
                    logger.warning("Redis 清除失败计数失败，回退数据库兜底", exc_info=True)
                    redis_client = None
            if not redis_client:
                try:
                    _clear_login_failures_db(normalized_username)
                except Exception:
                    logger.warning("数据库清除失败计数失败", exc_info=True)
            _clear_identity_scoped_session()
            login_user(
                user,
                remember=remember_flag,
                duration=timedelta(days=30) if remember_flag else None,
            )
            user.last_login = utcnow()
            db.session.commit()
            logger.info("用户登录成功: %s", username)

            safe_next = _safe_next_url(next_url)
            if safe_next:
                return redirect(safe_next)

            # 没有显式 next 时，让每种角色直达自己的主工作台。
            landing_endpoint = {
                'admin': 'admin.admin_dashboard',
                'caregiver': 'user.caregiver_dashboard',
                'community': 'user.community_dashboard',
            }.get(user.role, 'user.user_dashboard')
            return redirect(url_for(landing_endpoint))

        # 登录失败，递增失败计数
        if redis_client:
            try:
                pipe = redis_client.pipeline()
                pipe.incr(lockout_key)
                pipe.expire(lockout_key, lockout_seconds)
                pipe.execute()
            except Exception:
                logger.warning("Redis 递增失败计数失败，回退数据库兜底", exc_info=True)
                redis_client = None
        if not redis_client:
            try:
                _record_login_failure_db(normalized_username, max_failures, lockout_seconds)
            except Exception:
                logger.warning("数据库递增失败计数失败", exc_info=True)

        logger.warning("登录失败: %s", username)
        flash('用户名或密码错误', 'error')

    return render_template('login.html', next=next_url)


def handle_register():
    if request.method == 'POST':
        # 验证用户名
        valid, result = validate_username(request.form.get('username'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('public.register'))
        username = result

        # 验证密码
        valid, result = validate_password(request.form.get('password'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('public.register'))
        password = result

        # 验证邮箱
        valid, result = validate_email(request.form.get('email'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('public.register'))
        email = result

        # 验证年龄
        valid, result = validate_age(request.form.get('age'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('public.register'))
        age = result

        # 验证性别
        valid, result = validate_gender(request.form.get('gender'))
        if not valid:
            flash(result, 'error')
            return redirect(url_for('public.register'))
        gender = result

        # 社区信息
        community = sanitize_input(request.form.get('community'), max_length=100)

        # 检查用户名是否已存在
        if User.query.filter_by(username=username).first():
            flash('用户名已存在', 'error')
            return redirect(url_for('public.register'))

        # 检查邮箱是否已存在
        if email and User.query.filter_by(email=email).first():
            flash('邮箱已被注册', 'error')
            return redirect(url_for('public.register'))

        user = User(
            username=username,
            email=email,
            age=age,
            gender=gender,
            community=community
        )
        user.set_password(password)

        db.session.add(user)
        db.session.commit()

        _clear_identity_scoped_session()
        if is_guest_user(current_user):
            logout_user()
        logger.info("新用户注册: %s", username)
        flash('注册成功，请登录', 'success')
        return redirect(url_for('public.login'))

    communities = Community.query.all()
    return render_template('register.html', communities=communities)


def render_cooling_resources_page(community, resource_type, has_ac_raw, is_accessible_raw, open_only, cooling_candidates=None):
    open_only_flag = parse_bool(open_only, default=False)
    location_query = sanitize_input(request.args.get('location'), max_length=100)
    weather_location = normalize_location_name(community or location_query or None)
    cooling_weather = {}
    try:
        cooling_weather, _ = get_weather_with_cache(weather_location)
    except Exception as exc:
        logger.warning("避暑资源页天气读取失败，已隐藏室外温度计: %s", exc)
        cooling_weather = {}
    outdoor_temp = None
    if cooling_weather and not cooling_weather.get('is_mock'):
        outdoor_temp = cooling_weather.get('temperature')

    query = CoolingResource.query.filter_by(is_active=True)
    if community:
        query = query.filter(CoolingResource.community_code == community)
    if resource_type:
        query = query.filter(CoolingResource.resource_type == resource_type)
    if has_ac_raw not in (None, ''):
        has_ac_flag = parse_bool(has_ac_raw)
        if has_ac_flag:
            query = query.filter(CoolingResource.has_ac.is_(True))
        else:
            query = query.filter(or_(CoolingResource.has_ac.is_(False), CoolingResource.has_ac.is_(None)))
    if is_accessible_raw not in (None, ''):
        accessible_flag = parse_bool(is_accessible_raw)
        if accessible_flag:
            query = query.filter(CoolingResource.is_accessible.is_(True))
        else:
            query = query.filter(or_(CoolingResource.is_accessible.is_(False), CoolingResource.is_accessible.is_(None)))
    if open_only_flag:
        query = query.filter(
            CoolingResource.open_hours.isnot(None),
            CoolingResource.open_hours != ''
        )

    resources = query.order_by(
        CoolingResource.community_code,
        CoolingResource.name
    ).all()
    all_resources = CoolingResource.query.filter_by(is_active=True).all()
    communities = sorted({item.community_code for item in all_resources if item.community_code})
    resource_types = sorted({item.resource_type for item in all_resources if item.resource_type})
    grouped = {}
    map_points = []
    for item in resources:
        grouped.setdefault(item.community_code or '未标注社区', []).append(item)
        if item.latitude is not None and item.longitude is not None:
            map_points.append({
                'name': item.name,
                'community': item.community_code,
                'type': item.resource_type,
                'address': item.address_hint,
                'open_hours': item.open_hours,
                'has_ac': bool(item.has_ac),
                'is_accessible': bool(item.is_accessible),
                'lat': item.latitude,
                'lng': item.longitude
            })

    amap_key = current_app.config.get('AMAP_JS_API_KEY')
    amap_security_js_code = current_app.config.get('AMAP_SECURITY_JS_CODE')
    return render_template(
        'cooling.html',
        resources_by_community=grouped,
        cooling_candidates=list(cooling_candidates or []),
        total=len(resources),
        communities=communities,
        resource_types=resource_types,
        selected_community=community or '',
        selected_resource_type=resource_type or '',
        selected_has_ac=has_ac_raw if has_ac_raw is not None else '',
        selected_is_accessible=is_accessible_raw if is_accessible_raw is not None else '',
        open_only=open_only_flag,
        map_points=map_points,
        amap_key=amap_key,
        amap_security_js_code=amap_security_js_code,
        cooling_weather=cooling_weather,
        cooling_weather_location=weather_location,
        outdoor_temp=outdoor_temp
    )


def render_public_risk_page(location):
    location = normalize_location_name(location) if location else normalize_location_name(None)
    weather_data, _ = get_weather_with_cache(location)
    weather_data, heat_result, risk_label, risk_reasons = _public_heat(location, weather_data)
    actions = _action_plan(risk_label, weather_data) if risk_label else []
    return render_template(
        'risk.html',
        location=location,
        weather=weather_data,
        heat_result=heat_result,
        risk_label=risk_label,
        actions=actions,
        risk_reasons=risk_reasons
    )


def handle_guest_login(next_url=None):
    if current_user.is_authenticated and not is_guest_user(current_user):
        return redirect(url_for('user.user_dashboard'))

    guest_id = f"{GUEST_ID_PREFIX}{secrets.token_urlsafe(12)}"
    try:
        state = get_experience(guest_id)
    except GuestExperienceError as exc:
        return guest_experience_error_response(exc)

    _clear_identity_scoped_session()
    session['guest_id'] = guest_id
    guest_user = GuestUser(guest_id, state['profile'])
    guest_user.experience_version = state['version']
    login_user(guest_user)
    flash('已进入游客体验：示例资料和操作仅临时保留两小时，不会发送真实提醒。', 'success')
    safe_next = _safe_next_url(next_url)
    return redirect(safe_next or url_for('user.user_dashboard'))


def handle_logout():
    _clear_identity_scoped_session()
    logout_user()
    return redirect(url_for('public.index'))
